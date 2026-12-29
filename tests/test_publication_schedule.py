import unittest
from datetime import date
from unittest.mock import Mock, patch

from src.agent import official_schedule_dates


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


if __name__ == "__main__":
    unittest.main()
