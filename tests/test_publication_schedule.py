import unittest
from datetime import date
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from src.agent import official_schedule_dates, music_event_exclusion_reason, theatrical_eligibility_reason, showout_link_matches_title


class OfficialScheduleTests(unittest.TestCase):
    def check(self, body, day=date(2026, 12, 27)):
        response = Mock()
        response.url = "https://example.org/show"
        response.text = '<main><h1>Black Nativity</h1>' + body + '</main>'
        response.raise_for_status.return_value = None
        with patch("src.agent.publication_link_ok", return_value=True), patch("src.agent.requests.get", return_value=response):
            return official_schedule_dates("https://example.org/show", {"title": "Black Nativity"}, day)

    def test_follows_same_host_schedule_link(self):
        response = Mock()
        response.url = "https://example.org/show"
        response.raise_for_status.return_value = None
        linked = Mock()
        linked.url = "https://example.org/dates"
        linked.raise_for_status.return_value = None
        response.text = '<main><h1>Black Nativity</h1>December 20–30, 2026<a href="/dates">Showtimes</a></main>'
        linked.text = '<main><h1>Black Nativity</h1>Sunday, December 27, 2026 at 2:00 PM</main>'
        with patch("src.agent.publication_link_ok", return_value=True), patch("src.agent.requests.get", side_effect=[response, linked]):
            dates, range_ok = official_schedule_dates(response.url, {"title": "Black Nativity"}, date(2026, 12, 27))
        self.assertTrue(range_ok)
        self.assertIn("2026-12-27", dates)

    def test_expired_range_is_not_a_performance(self):
        dates, range_ok = self.check("December 20–26, 2026")
        self.assertFalse(range_ok)
        self.assertNotIn("2026-12-27", dates)

    def test_exact_performance_date(self):
        dates, range_ok = self.check("December 20–30, 2026 Sunday, December 27, 2026 at 2:00 PM")
        self.assertTrue(range_ok)
        self.assertIn("2026-12-27", dates)

    def test_run_range_alone_does_not_prove_performance(self):
        dates, range_ok = self.check("December 20–30, 2026")
        self.assertTrue(range_ok)
        self.assertNotIn("2026-12-27", dates)

    def test_explicit_different_day_does_not_verify_today(self):
        dates, _ = self.check("Saturday, December 26, 2026 at 2:00 PM")
        self.assertEqual(dates, {"2026-12-26"})


class ShowoutLinkAssociationTests(unittest.TestCase):
    def test_unrelated_eventbrite_link_is_rejected(self):
        soup = BeautifulSoup('<div><h2>A Klingon Christmas Carol</h2><a href="https://www.eventbrite.com/e/seattle-theatresports-2026-tickets-123">Get tickets</a></div>', "html.parser")
        anchor = soup.find("a")
        self.assertFalse(showout_link_matches_title(anchor, anchor["href"], "A Klingon Christmas Carol"))

    def test_matching_event_link_is_accepted(self):
        soup = BeautifulSoup('<div><h2>Seattle Theatresports New Year\'s Eve Party</h2><a href="https://www.eventbrite.com/e/seattle-theatresports-new-years-eve-123">Get tickets</a></div>', "html.parser")
        anchor = soup.find("a")
        self.assertTrue(showout_link_matches_title(anchor, anchor["href"], "Seattle Theatresports New Year’s Eve Party"))

    def test_shared_generic_ticket_button_without_matching_context_is_rejected(self):
        soup = BeautifulSoup('<div><h2>A Klingon Christmas Carol</h2></div><footer><a href="https://www.eventbrite.com/e/seattle-theatresports-2026-123">Get tickets</a></footer>', "html.parser")
        anchor = soup.find("a")
        self.assertFalse(showout_link_matches_title(anchor, anchor["href"], "A Klingon Christmas Carol"))


if __name__ == "__main__":
    unittest.main()


class MusicClassificationTests(unittest.TestCase):
    @patch("src.agent.requests.get", side_effect=Exception("offline fixture"))
    def test_irish_music_monday_rejected(self, _get):
        item = {"title": "Irish Music Monday - Laura Ploudré + Paul Mooney + Friends", "description": "Laura Ploudré and Paul Mooney play traditional Irish music at Conor Byrne Pub, with an open session to follow."}
        self.assertTrue(music_event_exclusion_reason(item))

    @patch("src.agent.requests.get", side_effect=Exception("offline fixture"))
    def test_theatrical_play_about_music_not_rejected(self, _get):
        item = {"title": "Once", "description": "A musical play about an Irish musician who finds love."}
        self.assertFalse(music_event_exclusion_reason(item))


class TheatricalEligibilityTests(unittest.TestCase):
    def test_killer_concert_rejected(self):
        self.assertFalse(theatrical_eligibility_reason({"title":"Kenny G","description":"Kenny G live at Jazz Alley"}, "A world-renowned saxophonist performs his holiday show."))

    def test_unknown_and_non_theatre_formats_rejected(self):
        for title, description in [
            ("Aqualizer", "An evening of live entertainment"),
            ("Cathedral Yoga", "Join us for a relaxing session"),
            ("Dragula Viewing Party", "Watch the finale"),
            ("Adorn (release show)", "Three bands perform"),
            ("Irish Music Monday", "Traditional music"),
            ("Gingerbread Afternoon Tea", "A holiday experience"),
            ("Baby Sitters Club Party", "Community gathering"),
            ("Kareem Kandi World Orchestra", "Live music"),
            ("Cabaret Roulette", "Cabaret performers improvise dance, song, and vaudeville acts based on a wheel."),
            ("An Evening of Variety", "Cabaret performers improvise scenes and songs."),
        ]:
            with self.subTest(title=title):
                self.assertFalse(theatrical_eligibility_reason({"title":title,"description":description}))

    def test_staged_formats_accepted(self):
        for title, description in [
            ("Beauty and The Beast", "A musical theatre production"),
            ("DB37", "Sketch comedy"),
            ("Seattle Theatresports", "Long-form improv"),
            ("Fellow Passengers", "A staged play"),
            ("Once", "A musical about an Irish musician"),
            ("An Evening", "A staged reading"),
            ("The Mystery", "An immersive play"),
            ("ShotProv", "An improvised comedy show"),
            ("Seattle Theatresports", "Long-form improv"),
            ("Fa la la", "An improvised musical"),
        ]:
            with self.subTest(title=title):
                self.assertTrue(theatrical_eligibility_reason({"title":title,"description":description}))

    def test_official_evidence_can_establish_format(self):
        self.assertTrue(theatrical_eligibility_reason({"title":"A Mystery","description":""}, "A new theatrical production directed by Jane Doe"))
        self.assertFalse(theatrical_eligibility_reason({"title":"A Mystery","description":""}, "Live entertainment tonight"))

    def test_standup_showcases_rejected(self):
        cases = [
            ("New Year, Who Dis? Comedy Showcase", "A comedy showcase at Laughs Comedy Club, with comics roasting the past year and ringing in the new one a day early."),
            ("A Night with Nate Fundraiser Comedy Show", "An evening of comedy"),
            ("Friday Comedy Night", "Live comedy performance"),
            ("An Evening of Comedy", "A comedy show directed by Jane Doe"),
            ("The Big Laugh", "Stand-up comedians perform tonight"),
            ("Open Mic", "A comedy production featuring local comedians"),
        ]
        for title, description in cases:
            with self.subTest(title=title):
                self.assertFalse(theatrical_eligibility_reason({"title":title,"description":description}, "Comedy show and live performance directed by Jane Doe"))

    def test_generic_comedy_is_not_affirmative_evidence(self):
        for description in ["A comedy show", "A comedy performance", "A show directed by Jane Doe", "A comedy production"]:
            with self.subTest(description=description):
                self.assertFalse(theatrical_eligibility_reason({"title":"An Evening","description":description}))

    def test_generic_improvising_is_not_improv_theatre_evidence(self):
        self.assertFalse(theatrical_eligibility_reason({
            "title": "Cabaret Roulette",
            "description": "Cabaret performers improvise dance, song, and vaudeville acts."
        }))

    def test_theatrical_comedy_remains_eligible(self):
        for description in ["An original comedy play", "A sketch comedy show", "An improvised comedy show", "A theatrical comedy production", "A staged comedy play"]:
            with self.subTest(description=description):
                self.assertTrue(theatrical_eligibility_reason({"title":"An Evening","description":description}))
