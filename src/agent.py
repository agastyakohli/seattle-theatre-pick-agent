import argparse
import hashlib
import html
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config/sources.json").read_text())
DATA = ROOT / "data"
TZ = ZoneInfo(CFG.get("timezone", "America/Los_Angeles"))
HEADERS = {"User-Agent": "SeattleTheatrePickBot/1.0 (community theatre calendar)"}
MAX_DESCRIPTION_CHARS = 2000

def clean(value):
    # Avoid parsing plain URLs as HTML; this also prevents noisy BeautifulSoup warnings.
    text = str(value or "")
    if re.match(r"^https?://\S+$", text.strip(), re.IGNORECASE):
        return text.strip()
    for _ in range(2):
        text = BeautifulSoup(html.unescape(text), "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()
def parse_date(value):
    if not value:
        return None
    try:
        parsed = dateparser.parse(str(value), fuzzy=True)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TZ)
        return parsed.astimezone(TZ).date().isoformat()
    except Exception:
        return None


def ical_unescape(value):
    return (value or "").replace(r"\n", "\n").replace(r"\N", "\n").replace(r"\,", ",").replace(r"\;", ";").replace(r"\\", "\\")


def parse_ical_value(value, params=None):
    params = params or {}
    value = value.strip()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
            return datetime.strptime(value[:8], "%Y%m%d").replace(tzinfo=TZ)
        if re.fullmatch(r"\d{8}T\d{6}Z", value):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)
        if re.fullmatch(r"\d{8}T\d{6}", value):
            parsed = datetime.strptime(value, "%Y%m%dT%H%M%S")
            tzid = params.get("TZID")
            try:
                return parsed.replace(tzinfo=ZoneInfo(tzid)).astimezone(TZ) if tzid else parsed.replace(tzinfo=TZ)
            except Exception:
                return parsed.replace(tzinfo=TZ)
        parsed = dateparser.parse(value)
        if parsed and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TZ)
        return parsed.astimezone(TZ) if parsed else None
    except Exception:
        return None


def parse_ai1ec_ical(text, source):
    """Convert NWTheatre's All-in-One Event Calendar export into dated listings."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text or "")
    events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.S | re.I)
    today = datetime.now(TZ).date()
    horizon = today + timedelta(days=400)
    results = []

    for block in events:
        props = {}
        for line in block.splitlines():
            if not line or ":" not in line:
                continue
            left, value = line.split(":", 1)
            bits = left.split(";")
            key = bits[0].upper()
            params = {}
            for bit in bits[1:]:
                if "=" in bit:
                    k, v = bit.split("=", 1)
                    params[k.upper()] = v.strip('"')
            props.setdefault(key, []).append((value.strip(), params))

        def first(key):
            values = props.get(key, [])
            return values[0] if values else ("", {})

        title = clean(ical_unescape(first("SUMMARY")[0]))
        start_raw, start_params = first("DTSTART")
        start_dt = parse_ical_value(start_raw, start_params)
        if not title or not start_dt or first("STATUS")[0].upper() == "CANCELLED":
            continue

        dates = {start_dt.date()}
        rule_raw = first("RRULE")[0]
        if rule_raw:
            try:
                from dateutil.rrule import rrulestr
                rule = rrulestr(rule_raw, dtstart=start_dt)
                dates.update(dt.date() for dt in rule.between(
                    datetime.combine(today, datetime.min.time(), tzinfo=TZ),
                    datetime.combine(horizon, datetime.max.time(), tzinfo=TZ), inc=True))
            except Exception:
                pass
        for raw, params in props.get("RDATE", []):
            for value in raw.split(","):
                dt = parse_ical_value(value, params)
                if dt:
                    dates.add(dt.date())
        for raw, params in props.get("EXDATE", []):
            for value in raw.split(","):
                dt = parse_ical_value(value, params)
                if dt:
                    dates.discard(dt.date())

        future_dates = sorted(d.isoformat() for d in dates if today <= d <= horizon)
        if not future_dates:
            continue

        end_raw, end_params = first("DTEND")
        end_dt = parse_ical_value(end_raw, end_params) if end_raw else None
        url = ical_unescape(first("URL")[0]) or source["url"]
        location = clean(ical_unescape(first("LOCATION")[0]))
        description = clean(ical_unescape(first("DESCRIPTION")[0]))[:MAX_DESCRIPTION_CHARS]
        categories = clean(ical_unescape(first("CATEGORIES")[0]))
        results.append({
            "title": title, "start_date": future_dates[0],
            "end_date": future_dates[-1], "performance_dates": future_dates,
            "venue": location, "producer": "", "description": description,
            "categories": categories, "url": url, "event_url": url,
            "source": source["name"]
        })
    return results


def identity(title, producer_or_venue):
    # Prefer producer identity so the same production from multiple calendars
    # merges even when one source names the company and another names its venue.
    raw = clean(title).casefold() + "|" + clean(producer_or_venue).casefold()
    return hashlib.sha256(raw.encode()).hexdigest()[:16]

def title_tokens(value):
    ignored = {"the", "a", "an", "of", "and", "at", "in", "for", "by"}
    return {word for word in re.findall(r"[a-z0-9]+", clean(value).casefold()) if len(word) > 1 and word not in ignored}

def featured_title_key(value):
    """Normalize occurrence labels so one production cannot be featured twice."""
    title = clean(value).casefold()
    # Calendar feeds append venue, presenter, and occurrence labels to titles.
    title = re.split(r"\s+@\s+", title, maxsplit=1)[0]
    title = re.sub(r"\s+(?:presented|produced|performed|hosted)\s+by\s+.+$", "", title)
    title = re.sub(r"\([^)]*\)", " ", title)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", title)).strip()


def cross_source_venue_key(item):
    """Normalize venue labels, including a trailing producing-company annotation."""
    venue = clean(item.get("venue")).casefold()
    producer_words = set(re.findall(r"[a-z0-9]+", clean(item.get("producer")).casefold()))
    # Some calendars append the company after the venue, e.g. 'Studio — Company'.
    parts = re.split(r"\s+(?:[-–—|:])\s+", venue)
    if len(parts) > 1 and producer_words:
        suffix_words = set(re.findall(r"[a-z0-9]+", parts[-1]))
        meaningful = producer_words - {"the", "company", "theatre"}
        if meaningful and meaningful.issubset(suffix_words):
            venue = " ".join(parts[:-1])
    return re.sub(r"[^a-z0-9]+", " ", venue).strip()

def is_ticketing_host(host):
    host = (host or "").casefold().removeprefix("www.")
    return any(domain in host for domain in (
        "eventbrite.", "ticketmaster.", "showclix.", "brownpapertickets.",
        "ticketweb.", "tickettailor.com", "ticketleap.com", "tixr.", "universe.com",
        "etix.com", "seetickets.", "ludus.com", "evvnt.com", "ovationtix.com"
    ))


def discover_official_show_page(item):
    """Find and verify a production-specific page when a calendar exposes only tickets."""
    if not item:
        return ""
    title = clean(item.get("title"))
    venue = clean(item.get("venue"))
    producer = clean(item.get("producer"))
    title_words = {w for w in re.findall(r"[a-z0-9]+", title.casefold())
                   if len(w) > 2 and w not in {"the", "and", "for", "from"}}
    if len(title_words) < 2:
        return ""
    context = venue or producer
    query = '"' + title + '"' + ((' "' + context + '"') if context else "") + " official"
    try:
        from urllib.parse import quote_plus
        search = requests.get(
            "https://html.duckduckgo.com/html/?q=" + quote_plus(query),
            headers=HEADERS, timeout=10)
        search.raise_for_status()
        search_soup = BeautifulSoup(search.text, "html.parser")
    except Exception as exc:
        print("OFFICIAL SHOW SEARCH WARNING:", title, str(exc)[:160])
        return ""
    calendar_hosts = {
        urlparse(source.get("url", "")).netloc.casefold().removeprefix("www.")
        for source in CFG.get("sources", [])
    }
    context_words = {w for w in re.findall(r"[a-z0-9]+", context.casefold()) if len(w) > 2}
    candidates = []
    for anchor in search_soup.select("a.result__a, a[data-testid='result-title-a']"):
        href = anchor.get("href", "")
        parsed = urlparse(href)
        host = parsed.netloc.casefold().removeprefix("www.")
        if (parsed.scheme not in ("http", "https") or not host
                or host in calendar_hosts or is_ticketing_host(host)):
            continue
        candidates.append((href, clean(anchor.get_text(" ", strip=True))))
    for href, result_title in candidates[:8]:
        try:
            page = requests.get(href, headers=HEADERS, timeout=10)
            page.raise_for_status()
            final = page.url
            host = urlparse(final).netloc.casefold().removeprefix("www.")
            if host in calendar_hosts or is_ticketing_host(host):
                continue
            soup = BeautifulSoup(page.text, "html.parser")
            page_title = clean(soup.title.get_text(" ", strip=True) if soup.title else "")
            headings = " ".join(clean(node.get_text(" ", strip=True))
                                for node in soup.select("h1, h2")[:5])
            visible = clean((page_title + " " + headings + " " +
                             soup.get_text(" ", strip=True))[:30000]).casefold()
            page_words = set(re.findall(r"[a-z0-9]+", visible))
            title_overlap = len(title_words & page_words) / max(1, len(title_words))
            title_phrase = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
            title_in_heading = title_phrase in re.sub(r"[^a-z0-9]+", " ", (page_title + " " + headings).casefold())
            if title_overlap < 0.8 and not title_in_heading:
                continue
            if context_words:
                context_overlap = len(context_words & page_words) / max(1, min(3, len(context_words)))
                if context_overlap < 0.5:
                    continue
            print("OFFICIAL SHOW PAGE DISCOVERED:", title, "|", final,
                  "| title overlap:", round(title_overlap, 2))
            return final
        except Exception:
            continue
    print("OFFICIAL SHOW SEARCH: no verified production page found for", title)
    return ""


def publication_link_ok(url, item):
    """Fail closed on HTTP errors, generic destinations, and unrelated pages."""
    if not url or urlparse(url).scheme not in ("http", "https"):
        return False
    try:
        response = requests.get(url, headers=HEADERS, timeout=15)
        response.raise_for_status()
        final = urlparse(response.url)
        generic = {"", "/", "/events", "/shows", "/calendar", "/productions",
                   "/performances", "/current-season", "/season", "/whatson", "/search",
                   "/experiences", "/work", "/404", "/not-found"}
        if final.scheme not in ("http", "https") or not final.netloc or final.path.rstrip("/").casefold() in generic:
            return False
        soup = BeautifulSoup(response.text, "html.parser")
        headings = " ".join(clean(x.get_text(" ", strip=True)) for x in soup.select("title, h1, h2")[:12])
        heading_text = clean(headings).casefold()
        if re.search(r"\b(?:404|page not found|event not found|event unavailable)\b", heading_text):
            return False
        title = clean(item.get("title"))
        words = {w for w in re.findall(r"[a-z0-9]+", title.casefold()) if len(w) > 2 and w not in {"the", "and", "for", "from"}}
        page = re.sub(r"[^a-z0-9]+", " ", heading_text)
        phrase = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
        overlap = len(words & set(page.split())) / max(1, len(words))
        return bool(phrase and (phrase in page or overlap >= 0.65))
    except Exception as exc:
        print("PUBLICATION LINK REJECTED:", url, str(exc)[:180])
        return False


def official_schedule_dates(url, item, today, follow_schedule=True):
    """Return exact dates and an explicit range verdict from a show-specific page."""
    if not publication_link_ok(url, item):
        return set(), None
    try:
        response = requests.get(url, headers=HEADERS, timeout=12)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        root = soup.select_one("main, article, [role=main]") or soup
        visible = clean(root.get_text(" ", strip=True))
        month = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
        range_re = re.compile(
            rf"\b({month})\s+(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\s*[-–—]\s*({month})?\s*(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\b", re.I)
        default = datetime(today.year, 1, 1)
        spans, ranges = [], []
        for match in range_re.finditer(visible):
            m1, d1, y1, m2, d2, y2 = match.groups()
            try:
                end = dateparser.parse(f"{m2 or m1} {d2} {y2 or y1 or today.year}").date()
                start = dateparser.parse(f"{m1} {d1} {y1 or y2 or today.year}").date()
                if not y1 and not y2 and start > end:
                    end = end.replace(year=end.year + 1)
                elif start > end and not y1:
                    start = start.replace(year=start.year - 1)
                if start <= end:
                    ranges.append((start, end))
                    spans.append(match.span())
            except (ValueError, OverflowError):
                continue
        # Mask run ranges: a run does not prove performances every day.
        masked = list(visible)
        for a, b in spans:
            masked[a:b] = " " * (b - a)
        masked = "".join(masked)
        exact_re = re.compile(
            rf"\b({month})\s+(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\b", re.I)
        dates = set()
        for match in exact_re.finditer(masked):
            before = masked[max(0, match.start()-35):match.start()]
            after = masked[match.end():match.end()+35]
            has_weekday = bool(re.search(r"\b(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?),?\s*$", before, re.I))
            has_time = bool(re.match(r"\s*(?:at\s*)?\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)", after, re.I))
            has_label = bool(re.search(r"(?:performance|showtime|date|matinee|evening)\s*:?\s*$", before, re.I))
            if not (has_weekday or has_time or has_label):
                continue
            try:
                day = dateparser.parse(f"{match.group(1)} {match.group(2)} {match.group(3) or today.year}", default=default).date()
                dates.add(day.isoformat())
            except ValueError:
                continue
        for node in root.select("time[datetime]"):
            raw = node.get("datetime", "")
            context = clean((node.parent or node).get_text(" ", strip=True))
            if not re.search(r"\\b(?:performance|showtime|matinee|curtain|tickets|[1-9]\\d?:[0-5]\\d|[1-9]\\d?\\s*(?:a\\.?m\\.?|p\\.?m\\.?))\\b", context, re.I):
                continue
            try:
                dates.add(date.fromisoformat(raw[:10]).isoformat())
            except ValueError:
                pass
        if follow_schedule and not dates:
            base_url = response.url if isinstance(response.url, str) else url
            host = urlparse(base_url).netloc.casefold().removeprefix("www.")
            schedule_terms = re.compile(r"\b(?:performance dates|showtimes|schedule|calendar|view dates|select a date|tickets|book now)\b", re.I)
            for anchor in root.select("a[href]"):
                label = clean(anchor.get_text(" ", strip=True))
                href = urljoin(base_url, anchor.get("href", ""))
                target = urlparse(href)
                if target.netloc.casefold().removeprefix("www.") != host or not schedule_terms.search(label):
                    continue
                if href == base_url:
                    continue
                linked_dates, _ = official_schedule_dates(href, item, today, False)
                dates.update(linked_dates)
                if dates:
                    break
        range_ok = any(start <= today <= end for start, end in ranges) if ranges else None
        print("OFFICIAL SCHEDULE CHECK:", clean(item.get("title")), "|", url,
              "| exact dates:", ", ".join(sorted(dates)) or "(none)",
              "| range:", range_ok)
        return dates, range_ok
    except Exception as exc:
        print("OFFICIAL SCHEDULE CHECK WARNING:", url, str(exc)[:180])
        return set(), None


def event_links(event_url, fallback=None, item=None):
    """Enrich the selected calendar pick; prefer producer page, ticketing page, then calendar listing."""
    fallback = fallback or event_url
    producer_url = clean(item.get("producer_url")) if item is not None else ""
    if producer_url and not urlparse(producer_url).netloc:
        producer_url = ""
    # Preserve a production-specific ticket destination discovered by a parser.
    ticket_url = clean(item.get("ticket_url")) if item is not None else ""
    if ticket_url and not urlparse(ticket_url).netloc:
        ticket_url = ""
    # JSON-LD on aggregator pages sometimes labels the aggregator event URL
    # itself as an offer. That is not a ticket destination.
    if ticket_url and ticket_url.rstrip("/") == (event_url or "").rstrip("/"):
        ticket_url = ""
    try:
        response = requests.get(event_url, headers=HEADERS, timeout=15)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        page_description = ""
        event_host = urlparse(event_url).netloc.casefold()
        event_is_ticketing = is_ticketing_host(event_host)
        if item is not None and not event_is_ticketing:
            # The selected occurrence page is more authoritative than snippets
            # inherited from aggregator cards or older Eventbrite occurrences.
            meta = soup.select_one('meta[property="og:description"], meta[name="description"]')
            if meta:
                page_description = clean(meta.get("content"))
            if not item.get("venue"):
                venue = soup.select_one('[itemprop="location"], .event-venue, .venue')
                if venue:
                    item["venue"] = clean(venue)
            if not item.get("producer"):
                organizer = soup.select_one('[itemprop="organizer"], .organizer, .presented-by, .producer, [class*="organizer"]')
                if organizer:
                    item["producer"] = clean(organizer)
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                payload = json.loads(script.string or script.get_text())
            except Exception:
                continue
            stack = payload if isinstance(payload, list) else [payload]
            while stack:
                obj = stack.pop()
                if isinstance(obj, list):
                    stack.extend(obj)
                    continue
                if not isinstance(obj, dict):
                    continue
                stack.extend(obj.get("@graph", []) if isinstance(obj.get("@graph"), list) else [])
                org = obj.get("organizer") or obj.get("producer")
                if isinstance(org, list):
                    org = org[0] if org else {}
                if isinstance(org, dict):
                    if org.get("name") and item is not None and not item.get("producer"):
                        item["producer"] = clean(org.get("name"))
                    if org.get("url"):
                        organizer_url = urljoin(event_url, org["url"])
                        organizer_host = urlparse(organizer_url).netloc.casefold()
                        # Ticketing-platform organizer profiles are not producer websites.
                        organizer_path = urlparse(organizer_url).path.rstrip("/").casefold()
                        generic_paths = {
                            "", "/", "/current-season", "/performances", "/calendar",
                            "/shows", "/productions", "/events", "/season", "/whatson",
                        }
                        if (not is_ticketing_host(organizer_host)
                                and organizer_path not in generic_paths):
                            producer_url = organizer_url
                if item is not None and not event_is_ticketing and obj.get("description") and any("Event" in t for t in (obj.get("@type", []) if isinstance(obj.get("@type"), list) else [obj.get("@type", "")])):
                    page_description = clean(obj.get("description"))
                if item is not None and not item.get("venue"):
                    loc = obj.get("location")
                    if isinstance(loc, dict) and loc.get("name"):
                        item["venue"] = clean(loc.get("name"))
                offers = obj.get("offers") or []
                if isinstance(offers, dict):
                    offers = [offers]
                for offer in offers:
                    if isinstance(offer, dict) and offer.get("url") and not ticket_url:
                        offer_url = urljoin(event_url, offer["url"])
                        offer_host = urlparse(offer_url).netloc.casefold()
                        event_host = urlparse(event_url).netloc.casefold()
                        if offer_url.rstrip("/") != event_url.rstrip("/") and (
                                is_ticketing_host(offer_host) or offer_host != event_host):
                            ticket_url = offer_url
        page_host = urlparse(event_url).netloc.casefold()
        # TPS labels the producer link "Website:" separately from its anchor.
        # Find that labeled anchor even when the label and link are siblings.
        for label_node in soup.find_all(["h2", "h3", "h4", "strong", "b", "dt", "p", "div"]):
            label_text = clean(label_node.get_text(" ", strip=True)).casefold().strip()
            if label_text == "website" or label_text.startswith("website:"):
                # TPS may place the link inside the "Website:" heading itself.
                candidate = label_node.find("a", href=True) or label_node.find_next("a", href=True)
                if candidate:
                    href = urljoin(event_url, candidate.get("href", ""))
                    host = urlparse(href).netloc.casefold()
                    if href.startswith(("http://", "https://")) and host and host != page_host:
                        if is_ticketing_host(host):
                            if not ticket_url:
                                ticket_url = href
                        else:
                            producer_url = href
                        break
        # Restrict ticket detection to event content so global site/footer links
        # (such as TPS Gregory Awards tickets) cannot be mistaken for this show's tickets.
        main_content = soup.select_one("main, article, .tribe-events-single, .event-content, .event-details")
        scan_root = main_content or soup
        for anchor in scan_root.select("a[href]"):
            href = urljoin(event_url, anchor.get("href", ""))
            label = clean(anchor.get_text(" ", strip=True)).casefold()
            host = urlparse(href).netloc.casefold()
            if not href.startswith(("http://", "https://")) or not host:
                continue
            context = clean(anchor.parent.get_text(" ", strip=True)).casefold() if anchor.parent else ""
            if ((any(term in label for term in ("official website", "producer website", "company website", "show website", "visit website", "website"))
                    or context.startswith("website:") or context.startswith("website "))
                    and host != page_host and not is_ticketing_host(host)):
                producer_url = href
            if (not ticket_url and host != page_host
                    and (is_ticketing_host(host) or any(term in label for term in ("buy tickets", "get tickets", "tickets")))):
                ticket_url = href
        if item is not None and page_description:
            item["description"] = page_description[:MAX_DESCRIPTION_CHARS]
        # If this is a producer's own event URL (as configured), retain that
        # specific event link even when the site redirects to a ticketing host.
        original_host = urlparse(event_url).netloc.casefold()
        item_producer = clean(item.get("producer") if item else "").casefold()
        for configured_source in CFG.get("sources", []):
            configured_producer = clean(configured_source.get("producer", "")).casefold()
            configured_host = urlparse(configured_source.get("url", "")).netloc.casefold()
            original_path = urlparse(event_url).path.rstrip("/").casefold()
            generic_paths = {
                "", "/", "/current-season", "/performances", "/calendar",
                "/shows", "/productions", "/events", "/season", "/whatson",
            }
            if (item_producer and configured_producer == item_producer
                    and configured_host == original_host
                    and original_path not in generic_paths):
                producer_url = event_url
                break
    except Exception as exc:
        print("LINK LOOKUP WARNING:", str(exc))
    # A dated event page on a non-calendar, non-ticketing domain is itself
    # the producer's specific show page (e.g. Unexpected Productions).
    calendar_hosts = {
        urlparse(source.get("url", "")).netloc.casefold().removeprefix("www.")
        for source in CFG.get("sources", [])
    }
    event_host = urlparse(event_url).netloc.casefold().removeprefix("www.")
    if event_host and event_host not in calendar_hosts and not is_ticketing_host(event_host):
        producer_url = event_url
    # If the calendar only exposes the producer homepage, look for a
    # production-specific page on that site (including its experiences/shows index).
    if producer_url and producer_url != event_url and item is not None and item.get("title"):
        try:
            title_words = {
                w for w in re.findall(r"[a-z0-9]+", clean(item["title"]).casefold())
                if len(w) > 2 and w not in {"all", "the", "show", "play", "production", "experience"}
            }
            home = requests.get(producer_url, headers=HEADERS, timeout=10)
            home.raise_for_status()
            home_soup = BeautifulSoup(home.text, "html.parser")
            candidates = []
            for a in home_soup.select("a[href]"):
                label = clean(a.get_text(" ", strip=True)).casefold()
                href = urljoin(home.url, a.get("href", ""))
                if href.startswith(("http://", "https://")) and urlparse(href).netloc.casefold() == urlparse(home.url).netloc.casefold():
                    overlap = len(title_words & set(re.findall(r"[a-z0-9]+", label)))
                    if overlap:
                        candidates.append((overlap, href))
            candidates.sort(reverse=True)
            min_overlap = min(2, len(title_words)) if title_words else 999
            if candidates and candidates[0][0] >= min_overlap:
                producer_url = candidates[0][1]
            else:
                # Follow one likely portfolio/experiences index and match the show title there.
                index_links = []
                for a in home_soup.select("a[href]"):
                    label = clean(a.get_text(" ", strip=True)).casefold()
                    href = urljoin(home.url, a.get("href", ""))
                    if any(word in label for word in ("experience", "project", "production", "show", "work")):
                        if href.startswith(("http://", "https://")) and urlparse(href).netloc.casefold() == urlparse(home.url).netloc.casefold():
                            index_links.append(href)
                for index_url in list(dict.fromkeys(index_links))[:2]:
                    index = requests.get(index_url, headers=HEADERS, timeout=10)
                    index.raise_for_status()
                    index_soup = BeautifulSoup(index.text, "html.parser")
                    matches = []
                    for a in index_soup.select("a[href]"):
                        label = clean(a.get_text(" ", strip=True)).casefold()
                        href = urljoin(index.url, a.get("href", ""))
                        overlap = len(title_words & set(re.findall(r"[a-z0-9]+", label)))
                        if overlap and href.startswith(("http://", "https://")) and urlparse(href).netloc.casefold() == urlparse(index.url).netloc.casefold():
                            matches.append((overlap, href))
                    matches.sort(reverse=True)
                    if matches and matches[0][0] >= min_overlap:
                        producer_url = matches[0][1]
                        break
            # Do not publish a generic company homepage or portfolio index as
            # though it were the production page. The dated calendar listing
            # remains the safe fallback when no show-specific page is found.
            if producer_url and producer_url != event_url:
                final_path = urlparse(producer_url).path.rstrip("/")
                if not final_path or final_path.casefold() in ("/experiences", "/shows", "/productions", "/work"):
                    producer_url = ""
        except Exception as exc:
            print("PRODUCER PAGE LOOKUP WARNING:", str(exc))
    # A season landing page is not a show-specific producer destination.
    # Prefer a direct ticket link when no individual show page was found.
    if producer_url:
        producer_path = urlparse(producer_url).path.rstrip("/").casefold()
        generic_producer_paths = {
            "", "/", "/current-season", "/performances", "/calendar",
            "/shows", "/productions", "/events", "/season", "/whatson",
        }
        if producer_path in generic_producer_paths:
            producer_url = ""
    if item is not None:
        for override in CFG.get("production_overrides", []):
            if clean(item.get("title")).casefold() == clean(override.get("title")).casefold():
                producer_url = override.get("url") or producer_url
                if override.get("producer"):
                    item["producer"] = override["producer"]
                if override.get("venue"):
                    item["venue"] = override["venue"]
                break
    # If the calendar exposed only a ticketing or aggregator destination, search
    # for the production's own page and verify its title plus venue/producer context.
    if not producer_url and item is not None:
        discovered = discover_official_show_page(item)
        if discovered:
            producer_url = discovered
    # Read show-specific descriptive metadata from the official producer page,
    # but only after this dated calendar occurrence has already been selected.
    if producer_url and producer_url != event_url and item is not None:
        try:
            official_response = requests.get(producer_url, headers=HEADERS, timeout=10)
            official_response.raise_for_status()
            official_soup = BeautifulSoup(official_response.text, "html.parser")
            official_description = ""
            meta = official_soup.select_one(
                'meta[property="og:description"], meta[name="description"]')
            if meta:
                official_description = clean(meta.get("content"))
            if not official_description:
                for script in official_soup.select('script[type="application/ld+json"]'):
                    try:
                        payload = json.loads(script.string or script.get_text())
                    except Exception:
                        continue
                    stack = payload if isinstance(payload, list) else [payload]
                    while stack and not official_description:
                        obj = stack.pop()
                        if isinstance(obj, list):
                            stack.extend(obj)
                        elif isinstance(obj, dict):
                            stack.extend(obj.get("@graph", []) if isinstance(obj.get("@graph"), list) else [])
                            if obj.get("description"):
                                official_description = clean(obj["description"])
            if official_description:
                item["description"] = official_description[:MAX_DESCRIPTION_CHARS]
        except Exception as exc:
            print("OFFICIAL SHOW ENRICHMENT WARNING:", str(exc))
    return producer_url or ticket_url or event_url or fallback, producer_url, ticket_url


def parse_first_party_performance_dates(ticket_url, title):
    """Extract individually dated future performances from a linked ticket page."""
    if not ticket_url:
        return []
    try:
        response = requests.get(ticket_url, headers=HEADERS, timeout=15)
        response.raise_for_status()
        visible = BeautifulSoup(response.text, "html.parser").get_text("\n", strip=True)
        pattern = re.compile(
            r"\b(?P<weekday>Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day)?[,]?\s+"
            r"(?P<month>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
            r"\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?[,]?\s+(?P<year>20\d{2})\s+at\s+\d{1,2}:\d{2}\s*(?:am|pm)\b",
            re.IGNORECASE)
        dates = set()
        for match in pattern.finditer(visible):
            try:
                occurrence = datetime.strptime(
                    match.group("month")[:3] + " " + match.group("day") + " " + match.group("year"),
                    "%b %d %Y").date()
            except ValueError:
                continue
            if occurrence.strftime("%a").casefold() != match.group("weekday")[:3].casefold():
                continue
            if occurrence >= datetime.now(TZ).date():
                dates.add(occurrence.isoformat())
        return sorted(dates)
    except Exception as exc:
        print("FIRST-PARTY TICKETING FETCH WARNING:", clean(title), ticket_url, str(exc)[:160])
        return []



def latest_explicit_run_end(value):
    """Return the latest end date from explicit month/day run labels on a listing."""
    text_value = clean(value).replace("–", "-").replace("—", "-")
    months = r"(?:JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUN(?:E)?|JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
    pattern = re.compile(
        rf"\b(?P<month>{months})\s+(?P<day>\d{{1,2}})\s*-\s*"
        rf"(?:(?P<month2>{months})\s+)?(?P<day2>\d{{1,2}})(?:,\s*(?P<year>20\d{{2}}))?",
        re.IGNORECASE)
    values = []
    current_year = datetime.now(TZ).year
    for match in pattern.finditer(text_value):
        month = match.group("month2") or match.group("month")
        year = int(match.group("year")) if match.group("year") else current_year
        try:
            values.append(date(year, {
                "JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
                "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12
            }[month[:3].upper()], int(match.group("day2"))))
        except ValueError:
            continue
    return max(values).isoformat() if values else None

def parse_seattle_public_theater_page(soup, source):
    """Discover SPT productions by heading sections and Arts People performance calendars."""
    results, seen = [], set()
    title_headings = soup.select("h1, h2, h3")
    for heading in title_headings:
        title = clean(heading.get_text(" ", strip=True))
        if not title or title.casefold() in {
            "the flight", "current season", "looking for tickets",
            "support seattle public theater"
        }:
            continue
        section_text, ticket_urls = [], []
        for node in heading.find_all_next():
            if getattr(node, "name", None) in ("h1", "h2", "h3"):
                break
            if getattr(node, "name", None) == "a":
                href = urljoin(source["url"], node.get("href", ""))
                parsed = urlparse(href)
                if parsed.netloc.casefold() == "app.arts-people.com" and "show=" in parsed.query:
                    ticket_urls.append(href)
            if not getattr(node, "name", None):
                value = clean(str(node))
                if value:
                    section_text.append(value)
        card_text = clean(" ".join(section_text))
        # Movie-night screenings and unrelated SPT presentations are not theatre productions.
        if re.search(r"\bmovie night\b|\bfilm screening\b|\bfilmmaker\b|\bfilm\b", card_text, re.I):
            continue
        ticket_url = ticket_urls[0] if ticket_urls else ""
        if not ticket_url:
            print("SPT DISCOVERY WITHOUT TICKET LINK:", title, "|", card_text[:180])
            continue
        key = (title.casefold(), ticket_url)
        if key in seen:
            continue
        seen.add(key)
        dates = parse_first_party_performance_dates(ticket_url, title)
        run_start, run_end = parse_village_run_dates(card_text)
        run_end = latest_explicit_run_end(card_text) or run_end
        canonical_title = "The Flight Before Xmas" if title.casefold() == "before xmas" else title
        results.append({
            "title": canonical_title, "start_date": dates[0] if dates else None,
            "end_date": dates[-1] if dates else None, "performance_dates": dates,
            "run_start_date": run_start, "run_end_date": run_end,
            "venue": "Seattle Public Theater", "producer": "Seattle Public Theater",
            "description": card_text[:MAX_DESCRIPTION_CHARS],
            # The season index is not a show-specific producer page.
            "url": ticket_url, "event_url": source["url"], "producer_url": "",
            "ticket_url": ticket_url, "source": source["name"],
            "producer_type": "producer", "source_priority": source.get("priority", 1)})
        print("SPT FIRST-PARTY:", canonical_title, "| ticket dates:", ", ".join(dates) or "(not parsed)")
    return results


def parse_taproot_theatre_page(soup, source):
    """Use Taproot's OvationTix events API, with its public calendar API as fallback."""
    client_id = "37019"
    api_root = "https://api.ovationtix.com/public"
    api_headers = {**HEADERS, "clientId": client_id}
    today = datetime.now(TZ).date()
    performances = []
    api_errors = []

    events_url = f"{api_root}/events/client({client_id})"
    try:
        response = requests.get(events_url, headers=api_headers, timeout=20)
        if response.status_code == 200:
            payload = response.json()
            performances = payload.get("performances", []) if isinstance(payload, dict) else []
            api_errors = payload.get("errors", []) if isinstance(payload, dict) else []
        else:
            api_errors.append(f"events endpoint HTTP {response.status_code}")
            print("TAPROOT OVATION EVENTS ENDPOINT:", response.status_code)
    except Exception as exc:
        api_errors.append(str(exc)[:160])
        print("TAPROOT OVATION EVENTS WARNING:", str(exc)[:180])

    # The documented calendar endpoint returns performances grouped by date.
    # Query each month in the current 400-day inventory horizon as a fallback.
    calendar_months_checked = 0
    if not performances:
        calendar_url = f"{api_root}/calendar/client({client_id})"
        month_cursor = date(today.year, today.month, 1)
        for _ in range(14):
            try:
                calendar_response = requests.get(
                    calendar_url, params={"month": month_cursor.month, "year": month_cursor.year},
                    headers=api_headers, timeout=15)
                calendar_months_checked += 1
                if calendar_response.status_code == 200:
                    calendar_payload = calendar_response.json()
                    by_date = calendar_payload.get("performancesByDateDisplay", {})
                    if isinstance(by_date, dict):
                        for date_key, day_items in by_date.items():
                            if not isinstance(day_items, list):
                                continue
                            for performance in day_items:
                                if isinstance(performance, dict):
                                    performance = dict(performance)
                                    performance["_calendarDate"] = date_key
                                    performances.append(performance)
                    if calendar_payload.get("errors"):
                        api_errors.extend(calendar_payload.get("errors") or [])
                else:
                    print("TAPROOT OVATION CALENDAR ENDPOINT:", calendar_response.status_code,
                          "| month:", month_cursor.strftime("%Y-%m"))
                    if calendar_response.status_code in (401, 403, 404):
                        break
            except Exception as exc:
                print("TAPROOT OVATION CALENDAR WARNING:", month_cursor.strftime("%Y-%m"),
                      str(exc)[:150])
            month_cursor = date(
                month_cursor.year + (1 if month_cursor.month == 12 else 0),
                1 if month_cursor.month == 12 else month_cursor.month + 1, 1)

    # Last-resort first-party discovery: the current /performances/ page
    # renders production names as headings, not links. Discover each title
    # through the public WordPress search API, then query the production-scoped
    # OvationTix endpoint using the ID in that page's Buy Tickets link.
    if not performances:
        show_titles = []
        in_show_list = False
        for heading in soup.select("h1, h2, h3, h4"):
            label = clean(heading.get_text(" ", strip=True))
            if label.casefold() == "performances":
                in_show_list = True
                continue
            if in_show_list and label.casefold() in {"explore our theatres", "ways to attend"}:
                break
            if in_show_list and len(label) > 3:
                show_titles.append(label)
        print("TAPROOT SHOW TITLE DISCOVERY:", len(show_titles), "| titles:", " ; ".join(show_titles[:12]))
        show_pages = {}
        # Retain direct production links if Taproot adds them back to its page.
        for anchor in soup.select("a[href]"):
            href = urljoin(source["url"], anchor.get("href", ""))
            parsed = urlparse(href)
            label = clean(anchor.get_text(" ", strip=True))
            if (parsed.netloc.casefold().removeprefix("www.") == "taproottheatre.org"
                    and parsed.path.rstrip("/") not in {"", "/performances", "/current-season"}
                    and label and len(label) > 2):
                show_pages[href] = label
        # WordPress search supplies the individual show URLs when the calendar
        # page uses unlinked headings, as it currently does.
        for title in show_titles[:20]:
            try:
                search_response = requests.get(
                    urljoin(source["url"], "/wp-json/wp/v2/search"),
                    params={"search": title, "per_page": 10},
                    headers=HEADERS, timeout=12)
                search_response.raise_for_status()
                title_words = set(re.findall(r"[a-z0-9]+", title.casefold())) - {"the", "a", "of", "and"}
                search_results = search_response.json()
                print("TAPROOT WORDPRESS SEARCH:", title, "| results:", len(search_results),
                      "| sample:", " ; ".join(clean(x.get("title", "")) for x in search_results[:5]))
                for result in search_results:
                    candidate = result.get("url", "")
                    candidate_title = clean(result.get("title", ""))
                    candidate_words = set(re.findall(r"[a-z0-9]+", candidate_title.casefold())) - {"the", "a", "of", "and"}
                    candidate_path = urlparse(candidate).path.rstrip("/")
                    overlap = len(title_words & candidate_words)
                    if (urlparse(candidate).netloc.casefold().removeprefix("www.") == "taproottheatre.org"
                            and candidate_path not in {"", "/performances", "/current-season"}
                            and title_words and overlap >= min(2, len(title_words))):
                        show_pages[candidate] = title
                        break
            except Exception as exc:
                print("TAPROOT WORDPRESS DISCOVERY WARNING:", title, str(exc)[:140])
        print("TAPROOT SHOW PAGES DISCOVERED:", len(show_pages))
        for show_url, label in list(show_pages.items())[:20]:
            try:
                show_response = requests.get(show_url, headers=HEADERS, timeout=12)
                show_response.raise_for_status()
                show_soup = BeautifulSoup(show_response.text, "html.parser")
                production_ids = set()
                for anchor in show_soup.select("a[href]"):
                    href = urljoin(show_url, anchor.get("href", ""))
                    match = re.search(r"/production/(\d+)", href)
                    if match:
                        production_ids.add(match.group(1))
                if not production_ids:
                    print("TAPROOT SHOW PAGE HAS NO PRODUCTION ID:", label, show_url)
                for production_id in production_ids:
                    endpoint = f"{api_root}/events/client({client_id})/production({production_id})"
                    scoped = requests.get(endpoint, headers=api_headers, timeout=15)
                    if scoped.status_code != 200:
                        print("TAPROOT PRODUCTION API:", label, "| production:", production_id,
                              "| HTTP:", scoped.status_code)
                        continue
                    scoped_payload = scoped.json()
                    scoped_items = scoped_payload.get("performances", []) if isinstance(scoped_payload, dict) else []
                    for performance in scoped_items:
                        if isinstance(performance, dict):
                            performance = dict(performance)
                            performance.setdefault("productionName", label)
                            performances.append(performance)
            except Exception as exc:
                print("TAPROOT SHOW-PAGE FALLBACK WARNING:", label, str(exc)[:150])

    print("TAPROOT OVATION API:",
          "| client:", client_id,
          "| performances:", len(performances),
          "| calendar months checked:", calendar_months_checked,
          "| errors:", clean(api_errors)[:220] if api_errors else "none")
    if not performances:
        print("TAPROOT FIRST-PARTY: no individual performance dates returned by either public endpoint")
        return []

    grouped = {}
    for performance in performances:
        if not isinstance(performance, dict):
            continue
        if str(performance.get("displayCode", "T")).upper() in {"I", "C"}:
            continue
        raw_date = performance.get("performanceDate") or performance.get("_calendarDate") or ""
        try:
            show_date = datetime.strptime(raw_date, "%m/%d/%Y").date()
        except (TypeError, ValueError):
            try:
                show_date = date.fromisoformat(raw_date)
            except (TypeError, ValueError):
                try:
                    show_date = datetime.fromtimestamp(
                        int(performance.get("performanceStart")) / 1000, TZ).date()
                except (TypeError, ValueError, OSError):
                    continue
        if show_date < today:
            continue
        title = clean(performance.get("productionName", ""))
        if not title:
            continue
        item = grouped.setdefault(title, {
            "dates": set(), "times": [],
            "description": clean(performance.get("productionDescription", "")),
            "production_id": performance.get("productionId")})
        item["dates"].add(show_date.isoformat())
        show_time = clean(performance.get("performanceTime", ""))
        if show_time:
            item["times"].append(f"{show_date.isoformat()} {show_time}")

    results = []
    for title, item in sorted(grouped.items()):
        dates = sorted(item["dates"])
        page_url = source["url"]
        try:
            api = requests.get(
                urljoin(source["url"], "/wp-json/wp/v2/search"),
                params={"search": title, "per_page": 10},
                headers=HEADERS, timeout=12)
            api.raise_for_status()
            title_words = set(re.findall(r"[a-z0-9]+", title.casefold())) - {"the", "a", "of", "and"}
            for result in api.json():
                candidate = result.get("url", "")
                candidate_title = clean(result.get("title", ""))
                candidate_words = set(re.findall(r"[a-z0-9]+", candidate_title.casefold()))
                if (candidate.startswith("https://taproottheatre.org/")
                        and title_words
                        and len(title_words & candidate_words) >= min(2, len(title_words))):
                    page_url = candidate
                    break
        except Exception as exc:
            print("TAPROOT WORDPRESS SEARCH WARNING:", title, str(exc)[:140])
        results.append({
            "title": title, "start_date": dates[0], "end_date": dates[-1],
            "performance_dates": dates, "run_start_date": dates[0], "run_end_date": dates[-1],
            "venue": "Taproot Theatre", "producer": "Taproot Theatre",
            "description": item["description"][:MAX_DESCRIPTION_CHARS],
            "url": page_url, "event_url": page_url, "producer_url": page_url,
            "source": source["name"], "producer_type": "producer",
            "source_priority": source.get("priority", 1)})
        print("TAPROOT FIRST-PARTY:", title, "| dates:", ", ".join(dates))
    return results


def showout_link_matches_title(anchor, href, title):
    """Accept a detail-page destination only when its local card/context belongs to this event."""
    wanted = title_tokens(title)
    if len(wanted) < 2:
        return False
    url_words = title_tokens(urlparse(href).path.replace("-", " ").replace("_", " "))
    label_words = title_tokens(anchor.get_text(" ", strip=True))
    best = len(wanted & (url_words | label_words)) / len(wanted)
    # Do not use surrounding card text as evidence: calendars often place
    # unrelated global ticket links beside an event title. The destination or
    # the anchor label itself must identify the production.
    return best >= 0.5


def parse_showout_listing_page(soup, source):
    """Read exact-dated theatre/comedy events from Showout listing pages.

    Showout is a secondary discovery source. Each candidate is followed to its
    event detail page, where the exact occurrence date and ticket/producer links
    are extracted. A run range or undated listing is never promoted to a show date.
    """
    today = datetime.now(TZ).date()
    results = []
    current_day = None
    seen = set()
    category_labels = {
        "theater", "theatre", "comedy", "performing arts",
        "live music", "visual arts", "concert", "dance",
    }
    date_pattern = re.compile(
        r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
        r"(January|February|March|April|May|June|July|August|September|October|November|December)"
        r"\s+(\d{1,2})(?:,\s*(20\d{2}))?",
        re.I)
    time_pattern = re.compile(r"\b(?:\d{1,2}:\d{2}\s*(?:AM|PM)|\d{1,2}\s*(?:AM|PM))\b", re.I)

    for node in soup.select("h2, a[href*='/events/']"):
        if node.name == "h2":
            heading = clean(node.get_text(" ", strip=True))
            match = date_pattern.search(heading)
            if match:
                month_number = datetime.strptime(match.group(1), "%B").month
                year = int(match.group(3) or (today.year + (1 if month_number < today.month else 0)))
                try:
                    current_day = date(year, month_number, int(match.group(2)))
                except ValueError:
                    current_day = None
            continue

        title = clean(node.get_text(" ", strip=True))
        if not title or title.casefold() in category_labels or not current_day:
            continue
        event_url = urljoin(source["url"], node.get("href", ""))
        if event_url in seen:
            continue

        # Require the event card to identify theatre/comedy and an actual time.
        card_text = ""
        parent = node
        for _ in range(5):
            parent = parent.parent
            if not parent:
                break
            candidate_text = clean(parent.get_text(" ", strip=True))
            if (title.casefold() in candidate_text.casefold()
                    and re.search(r"\b(theater|theatre|comedy)\b", candidate_text, re.I)
                    and time_pattern.search(candidate_text)):
                card_text = candidate_text
                break
        if not card_text:
            continue
        seen.add(event_url)

        try:
            detail = requests.get(event_url, headers=HEADERS, timeout=12)
            detail.raise_for_status()
            detail_soup = BeautifulSoup(detail.text, "html.parser")
            detail_text = clean(detail_soup.get_text(" ", strip=True))
            h1 = detail_soup.find("h1")
            detail_title = clean(h1.get_text(" ", strip=True)) if h1 else title
            date_match = re.search(
                r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
                r"(January|February|March|April|May|June|July|August|September|October|November|December)"
                r"\s+(\d{1,2}),?\s+(20\d{2})",
                detail_text, re.I)
            if not date_match:
                print("SHOWOUT SKIP WITHOUT EXACT DATE:", detail_title, event_url)
                continue
            raw_date = " ".join(date_match.groups())
            try:
                occurrence_day = datetime.strptime(raw_date.title(), "%A %B %d %Y").date()
            except ValueError:
                continue
            if occurrence_day != current_day:
                print("SHOWOUT DATE MISMATCH:", detail_title, current_day, occurrence_day)
                continue

            venue = ""
            venue_heading = next((h for h in detail_soup.find_all(["h2", "h3"])
                                  if clean(h.get_text(" ", strip=True)).casefold() == "venue"), None)
            if venue_heading:
                venue_link = venue_heading.find_next("a", href=True)
                if venue_link:
                    venue = clean(venue_link.get_text(" ", strip=True))
            if not venue:
                venue_match = re.search(r"Venue\s+(.{3,120}?)\s+\d{1,5}\s+", detail_text, re.I)
                venue = clean(venue_match.group(1)) if venue_match else ""

            ticket_url = ""
            producer_url = ""
            for anchor in detail_soup.select("a[href]"):
                href = urljoin(detail.url, anchor.get("href", ""))
                label = clean(anchor.get_text(" ", strip=True)).casefold()
                host = urlparse(href).netloc.casefold().removeprefix("www.")
                if not href.startswith(("http://", "https://")):
                    continue
                # Detail pages can contain global recommendations and unrelated
                # event links. Only accept destinations whose URL, label, or
                # nearby card text identifies this exact production.
                if not showout_link_matches_title(anchor, href, detail_title):
                    continue
                if not ticket_url and ("get tickets" in label or "buy tickets" in label
                                       or is_ticketing_host(host)):
                    ticket_url = href
                if (not producer_url and host.endswith("taproottheatre.org")
                        and href != event_url):
                    producer_url = href

            # Showout's exact-date page is a fallback, not authority for a
            # different producer. Preserve Taproot's identity when identifiable.
            producer = "Taproot Theatre" if "taproot" in (venue + " " + detail_text[:700]).casefold() else ""
            description_node = detail_soup.select_one('meta[property="og:description"], meta[name="description"]')
            description = clean(description_node.get("content")) if description_node else ""
            results.append({
                "title": detail_title,
                "start_date": occurrence_day.isoformat(),
                "end_date": occurrence_day.isoformat(),
                "performance_dates": [occurrence_day.isoformat()],
                "venue": venue,
                "producer": producer,
                "description": description[:MAX_DESCRIPTION_CHARS],
                "url": producer_url or ticket_url or event_url,
                "event_url": event_url,
                "producer_url": producer_url,
                "ticket_url": ticket_url,
                "source": source["name"],
                "producer_type": "producer" if producer else "aggregator",
                "source_priority": source.get("priority", 2),
            })
            print("SHOWOUT VERIFIED OCCURRENCE:", detail_title, "|", occurrence_day.isoformat(),
                  "| venue:", venue or "(not parsed)", "| producer:", producer_url or "(none)",
                  "| ticket:", ticket_url or "(none)")
        except Exception as exc:
            print("SHOWOUT EVENT DETAIL WARNING:", title, event_url, str(exc)[:160])
    return results


def extract(source):
    source = dict(source)
    if "{today}" in source["url"]:
        source["url"] = source["url"].replace("{today}", datetime.now(TZ).date().isoformat())
    response = requests.get(source["url"], headers=HEADERS, timeout=15)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    # Capture lightweight response diagnostics so empty extraction can be
    # distinguished from blocked, redirected, or unexpectedly small pages.
    diagnostic = {
        "status": response.status_code,
        "final_url": response.url,
        "bytes": len(response.content),
        "page_title": clean(soup.title.get_text(" ", strip=True))[:140] if soup.title else "(no title)",
        "jsonld_scripts": len(soup.select('script[type="application/ld+json"]')),
        "event_nodes": len(soup.select('[itemtype*="Event"], article, .event, .tribe-events-calendar-list__event')),
        "time_nodes": len(soup.select('[itemprop="startDate"], time[datetime], time')),
        "links": len(soup.select("a[href]")),
        "scripts": [
            {"type": (node.get("type") or "text/javascript")[:60],
             "src": (urljoin(response.url, node.get("src")) if node.get("src") else "(inline)"),
             "bytes": len(node.get_text() or "")}
            for node in soup.select("script")
        ][:20],
        "iframes": [urljoin(response.url, node.get("src")) for node in soup.select("iframe[src]")][:10],
        "calendar_markers": {
            marker: response.text.casefold().count(marker)
            for marker in ("tribe-events", "fullcalendar", "fc-event", "event-list", "calendar", "startdate", "data-date", "event-date", "wp-json", "ai1ec")
        },
        "date_attributes": [
            {"tag": node.name, "attrs": {key: str(value)[:180] for key, value in node.attrs.items()
                                          if key in ("data-date", "data-start", "data-end", "data-event-id", "class", "href")},
             "text": clean(node.get_text(" ", strip=True))[:180]}
            for node in soup.select("[data-date], [data-start], [data-event-id]")
        ][:20],
        "jsonld_summaries": [
            {"types": obj.get("@type"), "name": clean(obj.get("name", ""))[:140],
             "startDate": obj.get("startDate"), "endDate": obj.get("endDate"),
             "url": obj.get("url")}
            for script in soup.select('script[type="application/ld+json"]')
            for obj in ([json.loads(script.string or script.get_text())] if (script.string or script.get_text()).strip() else [])
            if isinstance(obj, dict)
        ][:10],
        "calendar_inline_scripts": [
            re.sub(r"\s+", " ", node.get_text() or "")[:900]
            for node in soup.select("script:not([src])")
            if re.search(r"ai1ec|calendar|ajax|event|wp-json", node.get_text() or "", re.I)
        ][:8],
    }
    results = []
    if source.get("parser") == "village_theatre":
        results = parse_village_theatre_discovery_page(soup, source)
        diagnostic["village_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "seattle_public_theater":
        results = parse_seattle_public_theater_page(soup, source)
        diagnostic["spt_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "taproot_theatre":
        results = parse_taproot_theatre_page(soup, source)
        diagnostic["taproot_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "showout":
        results = parse_showout_listing_page(soup, source)
        diagnostic["showout_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "community_theater":
        results = parse_community_theater_directory(soup, source)
        diagnostic["community_theatre_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "teentix_venue":
        results = parse_teentix_venue_page(soup, source)
        diagnostic["teentix_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source.get("parser") == "intiman_home":
        results = parse_intiman_home(soup, source)
        diagnostic["intiman_discoveries"] = len(results)
        return {"productions": results, "diagnostic": diagnostic}
    if source["name"] == "NWTheatre Calendar":
        feed_url = "https://www.nwtheatre.org/"
        feed_response = requests.get(
            feed_url,
            params={"plugin": "all-in-one-event-calendar",
                    "controller": "ai1ec_exporter_controller",
                    "action": "export_events", "no_html": "true"},
            headers={**HEADERS, "Accept": "text/calendar"},
            timeout=30)
        feed_response.raise_for_status()
        feed_text = feed_response.text or ""
        ai1ec_results = parse_ai1ec_ical(feed_text, source)
        diagnostic["ai1ec_export"] = {
            "status": feed_response.status_code,
            "content_type": feed_response.headers.get("Content-Type", ""),
            "bytes": len(feed_response.content),
            "vevents": feed_text.count("BEGIN:VEVENT"),
            "parsed_events": len(ai1ec_results),
            "dated_performances": sum(len(x.get("performance_dates", [])) for x in ai1ec_results)
        }
        results.extend(ai1ec_results)
    # JSON-LD is generally more reliable than guessing from arbitrary page markup.
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            payload = json.loads(script.string or script.get_text())
        except Exception:
            continue
        stack = payload if isinstance(payload, list) else [payload]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(obj)
            elif isinstance(obj, dict):
                stack.extend(obj.get("@graph", []) if isinstance(obj.get("@graph"), list) else [])
                types = obj.get("@type", [])
                if isinstance(types, str):
                    types = [types]
                if any("Event" in t for t in types):
                    location = obj.get("location") or {}
                    venue = location.get("name", "") if isinstance(location, dict) else clean(location)
                    start = parse_date(obj.get("startDate"))
                    end = parse_date(obj.get("endDate")) or start
                    link = urljoin(source["url"], obj.get("url") or source["url"])
                    if obj.get("name") and start:
                        organizer = obj.get("organizer") or obj.get("producer") or {}
                        if isinstance(organizer, list):
                            organizer = organizer[0] if organizer else {}
                        producer = organizer.get("name", "") if isinstance(organizer, dict) else clean(organizer)
                        # Aggregator start/end dates describe a production's run,
                        # not individual showtimes. Keep BroadwayWorld records as
                        # discovery leads until an independent source provides
                        # explicit performance dates.
                        discovery_only = bool(source.get("discovery_only"))
                        event_item = {"title":clean(obj["name"]),                          "start_date":None if discovery_only else start,
                          "end_date":None if discovery_only else end,                          "performance_dates":[] if discovery_only else [start],
                          "venue":clean(venue), "producer":clean(producer),
                          "description":clean(obj.get("description"))[:MAX_DESCRIPTION_CHARS],
                          "url":link, "event_url":link, "source":source["name"]}
                        if end and start and end > start:
                            event_item["run_start_date"] = start
                            event_item["run_end_date"] = end
                        results.append(event_item)
    # Generic event cards: deliberately low-confidence fallback.
    for node in soup.select('[itemtype*="Event"], article, .event, .tribe-events-calendar-list__event'):
        heading = node.select_one('[itemprop="name"], h1, h2, h3, h4, .event-title')
        time_node = node.select_one('[itemprop="startDate"], time[datetime], time')
        if not heading or not time_node:
            continue
        title = clean(heading)
        raw_date = time_node.get("content") or time_node.get("datetime") or clean(time_node)
        start = parse_date(raw_date)
        if not title or not start:
            continue
        # Use the link attached to the event title, not the first link anywhere
        # in a broad parent container (which can point to an unrelated event).
        anchor = heading.select_one("a[href]") or heading.find_parent("a", href=True)
        if not anchor:
            anchor = node.select_one('[itemprop="url"][href], a.event-title[href], a.tribe-events-calendar-list__event-title-link[href]')
        venue_node = node.select_one('[itemprop="location"], .venue, .event-venue')
        desc_node = node.select_one('[itemprop="description"], .event-description')
        producer_node = node.select_one("[itemprop=organizer], .organizer, .presented-by, .producer")
        discovery_only = bool(source.get("discovery_only"))
        results.append({"title":title,
          "start_date":None if discovery_only else start,
          "end_date":None if discovery_only else start,
          "performance_dates":[] if discovery_only else [start],
          "venue":clean(venue_node) if venue_node else "",
          "producer":clean(producer_node) if producer_node else "",
          "description":clean(desc_node)[:MAX_DESCRIPTION_CHARS] if desc_node else "",
          "url":urljoin(source["url"], anchor["href"]) if anchor and anchor.get("href") else source["url"],
          "source":source["name"]})
    # Feed entries are discovery leads; published dates are not performance dates,
    # so they are not eligible until an event date is independently extracted.
    if source.get("type") in ("rss", "atom"):
        feed = feedparser.parse(source["url"])
        for entry in feed.entries:
            summary = clean(entry.get("summary", ""))
            results.append({"title":clean(entry.get("title")), "start_date":None, "end_date":None,
              "performance_dates":[], "venue":"", "producer":"", "description":summary[:MAX_DESCRIPTION_CHARS], "url":entry.get("link", source["url"]),
              "source":source["name"]})
    for item in results:
        # Aggregator organization names are not the producing company.
        if source.get("producer_type") == "aggregator":
            # Aggregator calendar names/brands are not the producing company.
            # Some event pages expose the calendar operator as organizer.
            discovered_producer = clean(item.get("producer")).casefold()
            source_name = clean(source.get("name")).casefold()
            source_brand = re.sub(
                r"\b(?:community events calendar|calendar|events calendar)\b", "",
                source_name).strip()
            if (discovered_producer
                    and (discovered_producer == source_name
                         or discovered_producer in source_name
                         or (source_brand and discovered_producer in source_brand))):
                item["producer"] = ""
        event_url = item.get("event_url") or item.get("url") or source["url"]
        item["source_priority"] = source.get("priority", 3)
        if source.get("producer") and not item.get("producer"):
            item["producer"] = source["producer"]
        if source.get("producer_type"):
            item["producer_type"] = source["producer_type"]
        item["event_url"] = event_url
        item.setdefault("producer_url", "")
        item.setdefault("ticket_url", "")
        # Keep the discovered event link for now. Enrich only the selected pick.
        item["url"] = event_url
    return {"productions": results, "diagnostic": diagnostic}




def village_title_key(value):
    """Normalize Village Theatre calendar labels without conflating special events."""
    text = clean(value).casefold().replace("™", "").replace("®", "")
    text = re.sub(r"^(?:village\s+theatre\s+presents|vt\s+presents)\s*[-:–]?\s*", "", text)
    text = re.sub(r"^dragapella\s*:\s*", "", text)
    text = re.sub(r"\s*-\s*kidstage\s+(?:issaquah|everett)\s*$", "", text)
    text = re.sub(r"\s*-\s*(?:issaquah|everett)\s*$", "", text)
    text = re.sub(r"\s*:\s*the\s+musical\s*$", "", text)
    text = re.sub(r"\s+the\s+musical\s*$", "", text)
    return frozenset(title_tokens(text))


def parse_village_run_dates(value):
    """Read a dated run range from Village Theatre's show-listing cards."""
    text = clean(value).upper().replace("–", "-").replace("—", "-")
    months = r"(?:JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUN(?:E)?|JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
    pattern = re.compile(
        rf"\b(?P<m1>{months})\s+(?P<d1>\d{{1,2}})"
        rf"(?:,\s*(?P<y1>20\d{{2}}))?"
        rf"(?:\s*-\s*(?:(?P<m2>{months})\s+)?(?P<d2>\d{{1,2}})"
        rf"(?:,\s*(?P<y2>20\d{{2}}))?)?\b",
        re.IGNORECASE)
    match = pattern.search(text)
    if not match:
        return None, None
    month_names = {
        "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
        "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
    m1 = month_names[match.group("m1")[:3].upper()]
    d1 = int(match.group("d1"))
    m2 = month_names[(match.group("m2") or match.group("m1"))[:3].upper()]
    d2 = int(match.group("d2") or d1)
    y2 = int(match.group("y2")) if match.group("y2") else None
    y1 = int(match.group("y1")) if match.group("y1") else (y2 or datetime.now(TZ).year)
    if not match.group("y1") and y2 and m1 > m2:
        y1 -= 1
    end_year = y2 or y1
    try:
        start = date(y1, m1, d1)
        end = date(end_year, m2, d2)
    except ValueError:
        return None, None
    if end < start:
        return None, None
    return start.isoformat(), end.isoformat()


def village_official_show_url(title, soup, card, source_url):
    """Find a production-specific Village Theatre page, never a generic index."""
    host = urlparse(source_url).netloc.casefold().removeprefix("www.")
    target = village_title_key(title)
    for anchor in card.select("a[href]") if card else []:
        label = clean(anchor.get_text(" ", strip=True)).casefold()
        href = urljoin(source_url, anchor.get("href", ""))
        if ("learn more" in label or "show details" in label) and urlparse(href).netloc.casefold().removeprefix("www.") == host:
            return href
    for anchor in soup.select("a[href]"):
        href = urljoin(source_url, anchor.get("href", ""))
        if urlparse(href).netloc.casefold().removeprefix("www.") != host:
            continue
        path = urlparse(href).path.rstrip("/").casefold()
        if not path or path in ("/see-a-show", "/shows", "/mainstage", "/vtpresents"):
            continue
        if village_title_key(anchor.get_text(" ", strip=True)) == target and target:
            return href
    return ""


def explicit_occurrences_from_text(value, require_time=False):
    """Parse explicitly dated calendar entries; never convert a run range into performances."""
    text_value = clean(value).replace("\u00a0", " ")
    month_names = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    pattern = re.compile(
        rf"\b(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day)?[,]?\s+)?"
        rf"(?P<month>{month_names})\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?"
        rf"(?:,?\s*(?P<year>20\d{{2}}))?"
        rf"(?:[,]?\s+(?P<time>\d{{1,2}}(?::\d{{2}})?\s*(?:am|pm)))?",
        re.IGNORECASE)
    today = datetime.now(TZ).date()
    results = []
    for match in pattern.finditer(text_value):
        weekday = (match.group(1) or "").lower()[:3]
        time_value = clean(match.group("time"))
        if require_time and not time_value:
            continue
        month = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,"jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}[match.group("month")[:3].lower()]
        day = int(match.group("day"))
        explicit_year = int(match.group("year")) if match.group("year") else None
        years = [explicit_year] if explicit_year else [today.year, today.year + 1]
        chosen = None
        for year in years:
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if weekday and candidate.strftime("%a").lower() != weekday:
                continue
            if candidate >= today:
                chosen = candidate
                break
        if chosen:
            results.append({"date": chosen.isoformat(), "time": time_value})
    unique = {}
    for occurrence in results:
        unique[(occurrence["date"], occurrence["time"])] = occurrence
    return list(unique.values())


def parse_community_theater_directory(soup, source):
    """Parse exact dated listings from the Seattle community-theatre directory."""
    results, seen = [], set()
    for heading in soup.select("h2, h3, h4"):
        title = clean(heading.get_text(" ", strip=True))
        if not title or title.casefold() in {"now playing in seattle", "coming soon"}:
            continue
        card = None
        for ancestor in heading.parents:
            if getattr(ancestor, "name", "") in ("body", "html"):
                break
            card_text = clean(ancestor.get_text(" ", strip=True))
            if 100 <= len(card_text) <= 3500 and "Dates" in card_text and "Where" in card_text:
                card = ancestor
                break
        if not card:
            continue
        card_text = clean(card.get_text(" ", strip=True))
        occurrences = explicit_occurrences_from_text(card_text, require_time=True)
        if not occurrences:
            continue
        anchors = card.select("a[href]")
        about_url = ""
        ticket_url = ""
        producer = ""
        for anchor in anchors:
            label = clean(anchor.get_text(" ", strip=True))
            href = urljoin(source["url"], anchor.get("href", ""))
            folded = label.casefold()
            if "about the show" in folded:
                about_url = href
            elif "get tickets" in folded or folded == "tickets":
                ticket_url = href
            elif label and not producer and len(label) < 90:
                producer = label
        if not about_url and not ticket_url:
            continue
        venue = ""
        if "Where" in card_text:
            venue = clean(card_text.split("Where", 1)[1].split("Tickets", 1)[0])
        description = ""
        if title in card_text:
            description = card_text.split(title, 1)[1].split("Dates", 1)[0]
        key = (title.casefold(), tuple(x["date"] for x in occurrences))
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "title": title, "start_date": min(x["date"] for x in occurrences),
            "end_date": max(x["date"] for x in occurrences),
            "performance_dates": sorted({x["date"] for x in occurrences}),
            "performance_occurrences": occurrences, "venue": venue,
            "producer": producer, "description": description[:MAX_DESCRIPTION_CHARS],
            "url": source["url"], "event_url": source["url"],
            "producer_url": about_url, "ticket_url": ticket_url,
            "source": source["name"]})
    print("COMMUNITY THEATRE DIRECTORY:", len(results), "productions with explicit dated performances")
    return results


def parse_teentix_venue_page(soup, source):
    """Parse venue-specific TeenTix listings that publish weekday/date schedules."""
    results, seen = [], set()
    for heading in soup.select("h2, h3, h4"):
        title = clean(heading.get_text(" ", strip=True))
        if not title or title.casefold() in {"upcoming events", "partners"}:
            continue
        card = None
        for ancestor in heading.parents:
            if getattr(ancestor, "name", "") in ("body", "html"):
                break
            card_text = clean(ancestor.get_text(" ", strip=True))
            if 35 <= len(card_text) <= 1600 and re.search(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+", card_text, re.I):
                card = ancestor
                break
        if not card:
            continue
        card_text = clean(card.get_text(" ", strip=True))
        occurrences = explicit_occurrences_from_text(card_text, require_time=False)
        if not occurrences:
            continue
        title_anchor = heading.find("a", href=True) or heading.find_parent("a", href=True)
        event_url = urljoin(source["url"], title_anchor.get("href", "")) if title_anchor else source["url"]
        key = (title.casefold(), tuple(x["date"] for x in occurrences))
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "title": title, "start_date": min(x["date"] for x in occurrences),
            "end_date": max(x["date"] for x in occurrences),
            "performance_dates": sorted({x["date"] for x in occurrences}),
            "performance_occurrences": occurrences,
            "venue": "Seattle Rep", "producer": source.get("producer", "Seattle Rep"),
            "description": card_text[:MAX_DESCRIPTION_CHARS],
            "url": event_url, "event_url": event_url, "source": source["name"]})
    print("TEENTIX VENUE SCHEDULE:", len(results), "productions with explicit dates")
    return results


def parse_intiman_home(soup, source):
    """Discover Intiman show pages; their run ranges are leads, not performance dates."""
    results, seen = [], set()
    for heading in soup.select("h2, h3, h4"):
        title = clean(heading.get_text(" ", strip=True))
        if not title or title.casefold() in {"theatre", "everyone", "2026-27 season", "get tickets now"}:
            continue
        card = None
        for ancestor in heading.parents:
            if getattr(ancestor, "name", "") in ("body", "html"):
                break
            card_text = clean(ancestor.get_text(" ", strip=True))
            start, end = parse_village_run_dates(card_text)
            if 70 <= len(card_text) <= 2600 and start and end:
                card = ancestor
                break
        if not card:
            continue
        card_text = clean(card.get_text(" ", strip=True))
        start, end = parse_village_run_dates(card_text)
        if not start or not end or date.fromisoformat(end) < datetime.now(TZ).date():
            continue
        show_anchor = None
        ticket_anchor = None
        for anchor in card.select("a[href]"):
            label = clean(anchor.get_text(" ", strip=True)).casefold()
            href = urljoin(source["url"], anchor.get("href", ""))
            if title.casefold() in label:
                show_anchor = href
            elif "buy tickets" in label:
                ticket_anchor = href
        show_url = show_anchor or source["url"]
        key = (title.casefold(), show_url)
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "title": title, "start_date": None, "end_date": None,
            "performance_dates": [], "run_start_date": start, "run_end_date": end,
            "venue": "", "producer": "Intiman Theatre",
            "description": card_text[:MAX_DESCRIPTION_CHARS],
            "url": show_url, "event_url": show_url, "producer_url": show_url,
            "ticket_url": ticket_anchor or "", "source": source["name"]})
    print("INTIMAN OFFICIAL DISCOVERIES:", len(results))
    return results


def parse_village_theatre_discovery_page(soup, source):
    """Discover current Village Theatre productions; run ranges are not performance dates."""
    allowed_sections = {
        "mainstage theater", "village theatre presents", "student-performed productions"}
    section = ""
    results = []
    seen = set()
    today = datetime.now(TZ).date()
    for heading in soup.select("h1, h2, h3, h4, h5, h6"):
        title = clean(heading.get_text(" ", strip=True))
        # Village's page includes decorative headings whose text is just "_".
        # They are not production names and must never become discovery leads.
        if (not title or title.strip("_-–—| ") == "" or not title_tokens(title)):
            continue
        folded = title.casefold()
        if folded in ("mainstage theater", "village theatre presents",
                      "student-performed productions", "community events"):
            section = folded
            continue
        if section not in allowed_sections or not title:
            continue
        card = None
        card_text = ""
        for ancestor in heading.parents:
            if getattr(ancestor, "name", "") in ("body", "html"):
                break
            candidate_text = clean(ancestor.get_text(" ", strip=True))
            if len(candidate_text) > 1200:
                continue
            start, end = parse_village_run_dates(candidate_text)
            if start and end:
                card, card_text = ancestor, candidate_text
                break
        if not card:
            continue
        start, end = parse_village_run_dates(card_text)
        if not start or not end or date.fromisoformat(end) < today:
            continue
        official_url = village_official_show_url(title, soup, card, source["url"])
        if not official_url:
            print("VILLAGE DISCOVERY SKIP: no production-specific official page for", title)
            continue
        dedupe_key = (village_title_key(title), start, end, official_url.rstrip("/").casefold())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        results.append({
            "title": title, "start_date": None, "end_date": None,
            "performance_dates": [], "run_start_date": start, "run_end_date": end,
            "venue": "", "producer": "Village Theatre", "description": "",
            "url": official_url, "event_url": official_url, "producer_url": official_url,
            "source": source["name"], "source_priority": source.get("priority", 1),
            "producer_type": "producer"})
        print("VILLAGE DISCOVERY:", title, "| run:", start, "to", end, "| page:", official_url)
    return results


def verify_village_theatre_schedule(item, producer_page=""):
    """Verify individual show dates against Village Theatre's Spektrix month calendar."""
    today = datetime.now(TZ).date()
    try:
        run_start = date.fromisoformat(item.get("run_start_date") or today.isoformat())
    except ValueError:
        run_start = today
    try:
        run_end = date.fromisoformat(item.get("run_end_date") or (today + timedelta(days=180)).isoformat())
    except ValueError:
        run_end = today + timedelta(days=180)
    if run_end < today:
        return []
    search_start = max(today, run_start)
    month_cursor = date(search_start.year, search_start.month, 1)
    final_month = date(run_end.year, run_end.month, 1)
    target = village_title_key(item.get("title", ""))
    verified = {}
    checked = 0
    while month_cursor <= final_month and checked < 13:
        month_url = (
            "https://ticketing.villagetheatre.org/villagetheatre/website/"
            f"EventList.aspx?MonthSelect={month_cursor.year}{month_cursor.month:02d}&SortBy=Name")
        checked += 1
        try:
            response = requests.get(month_url, headers=HEADERS, timeout=12)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            visible = clean(soup.get_text(" ", strip=True))
            month_match = re.search(
                r"Displaying events between\s+([A-Za-z]+)\s+\d{1,2},\s+(20\d{2})",
                visible, re.IGNORECASE)
            if month_match:
                calendar_month = datetime.strptime(month_match.group(1)[:3].title(), "%b").month
                calendar_year = int(month_match.group(2))
            else:
                calendar_month, calendar_year = month_cursor.month, month_cursor.year
            for anchor in soup.select("a[href]"):
                if village_title_key(anchor.get_text(" ", strip=True)) != target or not target:
                    continue
                card = None
                card_text = ""
                for ancestor in [anchor, *list(anchor.parents)[:8]]:
                    text_value = clean(ancestor.get_text(" ", strip=True))
                    if re.search(r"\bDates\s*:", text_value, re.IGNORECASE):
                        card, card_text = ancestor, text_value
                        break
                if not card:
                    continue
                date_match = re.search(
                    r"\bDates\s*:\s*(.*?)(?:Booking and More Information|$)",
                    card_text, re.IGNORECASE)
                if not date_match:
                    continue
                for weekday, day_number in re.findall(
                        r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+(\d{1,2})\b",
                        date_match.group(1), re.IGNORECASE):
                    try:
                        occurrence = date(calendar_year, calendar_month, int(day_number))
                    except ValueError:
                        continue
                    if occurrence.strftime("%a").casefold() != weekday[:3].casefold():
                        continue
                    if search_start <= occurrence <= run_end:
                        verified[occurrence.isoformat()] = month_url
        except Exception as exc:
            print("VILLAGE CALENDAR FETCH WARNING:", month_url, str(exc)[:180])
        month_cursor = date(
            month_cursor.year + (1 if month_cursor.month == 12 else 0),
            1 if month_cursor.month == 12 else month_cursor.month + 1, 1)
    official_url = producer_page or item.get("producer_url") or item.get("event_url") or item.get("url")
    # Some VT Presents shows publish exact dates on their official show page,
    # while not appearing in the Spektrix month calendar. Accept only explicit
    # month/day/year date labels (never a season/run range) from that page.
    if not verified and official_url and "villagetheatre.org" in urlparse(official_url).netloc.casefold():
        try:
            page_response = requests.get(official_url, headers=HEADERS, timeout=12)
            page_response.raise_for_status()
            page_soup = BeautifulSoup(page_response.text, "html.parser")
            page_text = page_soup.get_text("\n", strip=True)
            month_names = {
                "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
                "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
            explicit_date = re.compile(
                r"\b(?P<month>JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUN(?:E)?|JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
                r"\s+(?P<day>\d{1,2}),?\s+(?P<year>20\d{2})\s*:",
                re.IGNORECASE)
            for match in explicit_date.finditer(page_text):
                month = month_names[match.group("month")[:3].upper()]
                try:
                    occurrence = date(int(match.group("year")), month, int(match.group("day")))
                except ValueError:
                    continue
                if occurrence >= search_start:
                    verified[occurrence.isoformat()] = official_url
            if verified:
                item["run_end_date"] = max(
                    item.get("run_end_date") or "", max(verified))
                print("VILLAGE OFFICIAL PAGE SCHEDULE VERIFY: VERIFIED",
                      clean(item.get("title")), "| dates:", ", ".join(sorted(verified)),
                      "| page:", official_url)
        except Exception as exc:
            print("VILLAGE OFFICIAL PAGE SCHEDULE WARNING:", official_url, str(exc)[:180])
    if not verified:
        print("VILLAGE SCHEDULE VERIFY: no matching individual dates for",
              clean(item.get("title")), "| calendar months checked:", checked)
        return []
    item["producer_url"] = official_url
    item["ticket_url"] = ""
    item["verified_schedule_url"] = next(iter(verified.values()))
    print("VILLAGE SCHEDULE VERIFY: VERIFIED", clean(item.get("title")),
          "| dates:", ", ".join(sorted(verified)),
          "| producer:", official_url, "| calendar:", item["verified_schedule_url"])
    return [{"date": day, "event_url": official_url} for day in sorted(verified)]


def verify_discovery_schedule(item):
    """Follow an aggregator lead only through genuine producer/ticketing links."""
    event_url = item.get("event_url") or item.get("url")
    if not event_url:
        return []
    event_host = urlparse(event_url).netloc.casefold()
    if "villagetheatre.org" in event_host:
        return verify_village_theatre_schedule(item, event_url)
    today = datetime.now(TZ).date()
    session = requests.Session()
    session.headers.update(HEADERS)
    blocked_hosts = (
        "facebook.com", "instagram.com", "twitter.com", "x.com",
        "youtube.com", "data.broadwayworld.com",
    )

    def useful_destination(url):
        parsed = urlparse(url)
        host = parsed.netloc.casefold().removeprefix("www.")
        if not host or any(domain in host for domain in blocked_hosts):
            return False
        # BroadwayWorld tracking links can resolve to generic Ticketmaster
        # campaign pages (e.g. /holiday), not to the production being checked.
        if host.endswith("ticketmaster.com"):
            path = parsed.path.strip("/").casefold()
            if path in ("", "holiday", "events", "browse"):
                return False
        # EVVNT organization pages are generic producer calendars, not
        # show-specific schedules; dates from unrelated productions must not
        # verify the BroadwayWorld lead being checked.
        if host.endswith("evvnt.com") and re.search(r"/(?:organizations|organizers)/", parsed.path, re.I):
            return False
        return True

    def fetch(url):
        try:
            response = session.get(url, timeout=8)
            response.raise_for_status()
            if not useful_destination(response.url):
                print("SCHEDULE VERIFY SKIP REDIRECT:", clean(item.get("title")), response.url)
                return None
            return response
        except Exception as exc:
            print("SCHEDULE VERIFY FETCH WARNING:", clean(item.get("title")), url, str(exc)[:180])
            return None

    def links_from(soup, base_url):
        found = []
        for anchor in soup.select("a[href]"):
            href = urljoin(base_url, anchor.get("href", ""))
            label = clean(anchor.get_text(" ", strip=True)).casefold()
            context = clean(anchor.parent.get_text(" ", strip=True)).casefold() if anchor.parent else ""
            searchable_label = (label + " " + context).strip()
            if href.startswith(("http://", "https://")) and useful_destination(href):
                found.append((searchable_label, href))
        return found

    aggregator = fetch(event_url)
    if not aggregator:
        return []
    aggregator_soup = BeautifulSoup(aggregator.text, "html.parser")
    aggregator_host = urlparse(aggregator.url).netloc.casefold()
    # A directory/index URL can be shared by many unrelated listings. Never
    # harvest its links for a production unless the fetched page itself names
    # this production; otherwise every card can inherit the same first ticket
    # or producer URL (the Latitude/Eventbrite cross-association seen in logs).
    title_words = {w for w in re.findall(r"[a-z0-9]+", clean(item.get("title")).casefold())
                   if len(w) > 2 and w not in {"the", "and", "for", "from"}}
    aggregator_title = clean(aggregator_soup.title.get_text(" ", strip=True) if aggregator_soup.title else "")
    aggregator_headings = " ".join(clean(x.get_text(" ", strip=True))
                                   for x in aggregator_soup.select("h1, h2, h3")[:8])
    aggregator_visible = clean(aggregator_title + " " + aggregator_headings).casefold()
    aggregator_words = set(re.findall(r"[a-z0-9]+", aggregator_visible))
    title_match = len(title_words & aggregator_words) / max(1, len(title_words))
    title_phrase = re.sub(r"[^a-z0-9]+", " ", clean(item.get("title")).casefold()).strip()
    heading_phrase = re.sub(r"[^a-z0-9]+", " ", aggregator_visible)
    if not title_words or (title_match < 0.6 and title_phrase not in heading_phrase):
        print("SCHEDULE VERIFY SKIP: listing page is not production-specific for",
              clean(item.get("title")), "| page:", aggregator.url)
        return []
    # Restrict discovery to production content, not global navigation/footer
    # links such as BroadwayWorld's "Chat" link to forum.broadwayworld.com.
    content_root = aggregator_soup.select_one("main, article, #content, .content")
    content_soup = content_root if content_root else aggregator_soup
    relevant_link_terms = (
        "buy tickets", "get tickets", "tickets", "official website",
        "producer website", "company website", "show website", "visit website", "website",
    )
    external = [
        (label, href) for label, href in links_from(content_soup, aggregator.url)
        if urlparse(href).netloc.casefold() != aggregator_host
        and any(term in label for term in relevant_link_terms)
    ]
    # eSe Teatro's BWW page labels its direct company link "Buy Tickets";
    # prioritize this production-specific link over generic site navigation.
    external.sort(key=lambda pair: (
        0 if any(term in pair[0] for term in ("official website", "producer website", "company website", "show website", "visit website", "website")) else 1,
        0 if "buy tickets" in pair[0] or "get tickets" in pair[0] else 1,
        0 if not is_ticketing_host(urlparse(pair[1]).netloc) else 1))
    producer_response = None
    ticket_response = None
    for label, href in external[:12]:
        response = fetch(href)
        if not response:
            continue
        host = urlparse(response.url).netloc.casefold()
        if is_ticketing_host(host):
            if not ticket_response:
                ticket_response = response
        elif not producer_response:
            producer_response = response
            if any(term in label for term in ("official website", "producer website", "company website", "visit website", "website")):
                break

    # Prefer the producer's site; use a real, show-specific ticket page only
    # when the aggregator exposes no producer website.
    primary_response = producer_response or ticket_response
    if not primary_response:
        print("SCHEDULE VERIFY: no valid producer/ticket destination for", clean(item.get("title")))
        return []
    official_url = producer_response.url if producer_response else ""
    if producer_response and "villagetheatre.org" in urlparse(producer_response.url).netloc.casefold():
        return verify_village_theatre_schedule(item, producer_response.url)
    primary_soup = BeautifulSoup(primary_response.text, "html.parser")
    # A link labelled "tickets" is not enough: the destination must identify
    # the same production before its dates can be used as independent evidence.
    primary_title = clean(primary_soup.title.get_text(" ", strip=True) if primary_soup.title else "")
    primary_headings = " ".join(clean(x.get_text(" ", strip=True))
                                for x in primary_soup.select("h1, h2, h3")[:8])
    primary_words = set(re.findall(r"[a-z0-9]+", clean(primary_title + " " + primary_headings).casefold()))
    title_words = {w for w in re.findall(r"[a-z0-9]+", clean(item.get("title")).casefold())
                   if len(w) > 2 and w not in {"the", "and", "for", "from"}}
    primary_overlap = len(title_words & primary_words) / max(1, len(title_words))
    title_phrase = re.sub(r"[^a-z0-9]+", " ", clean(item.get("title")).casefold()).strip()
    primary_phrase = re.sub(r"[^a-z0-9]+", " ", clean(primary_title + " " + primary_headings).casefold())
    if not title_words or (primary_overlap < 0.6 and title_phrase not in primary_phrase):
        print("SCHEDULE VERIFY SKIP: destination does not identify", clean(item.get("title")),
              "| page:", primary_response.url)
        return []
    schedule_terms = ("performance dates", "full list", "calendar", "view dates", "select a date", "get tickets", "buy tickets")
    schedule_links = [(label, href) for label, href in links_from(primary_soup, primary_response.url)
                      if any(term in label for term in schedule_terms)]
    schedule_links.sort(key=lambda pair: (
        0 if "performance dates" in pair[0] or "full list" in pair[0] else 1,
        0 if is_ticketing_host(urlparse(pair[1]).netloc) else 1))
    pages = [(primary_response.url, primary_response.text)]
    visited = {primary_response.url}
    for label, href in schedule_links[:8]:
        if href in visited:
            continue
        visited.add(href)
        response = fetch(href)
        if response:
            pages.append((response.url, response.text))
    # Also inspect the aggregator's own linked news/show page only as a
    # discovery lead; it cannot contribute run-range dates.
    occurrence_pattern = re.compile(
        r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+"
        r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+"
        r"(\d{1,2}),?\s+(20\d{2})\s+(?:at\s+)?"
        r"(\d{1,2}:\d{2}\s*(?:AM|PM))\b", re.IGNORECASE)
    dates = {}
    for page_url, page_html in pages:
        page_soup = BeautifulSoup(page_html, "html.parser")
        visible = clean(page_soup.get_text(" ", strip=True))
        for match in occurrence_pattern.finditer(visible):
            raw = " ".join(match.groups()[:4])
            try:
                occurrence_day = datetime.strptime(raw.title(), "%A %B %d %Y").date()
            except ValueError:
                continue
            if occurrence_day.strftime("%A").casefold() != match.group(1).casefold():
                continue
            if occurrence_day < today:
                continue
            dates.setdefault(occurrence_day.isoformat(), page_url)

    if not dates:
        print("SCHEDULE VERIFY: no explicit dated showtimes found for", clean(item.get("title")),
              "| producer page:", official_url or "(not found)",
              "| ticket page:", ticket_response.url if ticket_response else "(not found)")
        return []

    producer_page = official_url
    ticket_page = ticket_response.url if ticket_response else ""
    item["producer_url"] = producer_page
    item["ticket_url"] = ticket_page
    item["verified_schedule_url"] = next(iter(dates.values()))
    occurrence_url = producer_page or item["verified_schedule_url"]
    print("SCHEDULE VERIFY: VERIFIED", clean(item.get("title")), "| dates:", ", ".join(sorted(dates)),
          "| producer:", producer_page or "(not found)", "| schedule:", item["verified_schedule_url"])
    return [{"date": day, "event_url": occurrence_url} for day in sorted(dates)]

def is_excluded_event(item):
    """Reject listings outside the page's editorial scope."""
    title = clean(item.get("title", "")).casefold()
    description = clean(item.get("description", "")).casefold()
    # Directory cards sometimes include producer and venue labels inside the
    # extracted description. Do not mistake words in an organization's name
    # (for example, "Strawberry Theatre Workshop") for the event format.
    # Remove exact metadata phrases before applying activity/format heuristics;
    # keep the original description for cancellation checks and diagnostics.
    classification_description = description
    for metadata_value in (item.get("producer", ""), item.get("venue", ""), item.get("source", "")):
        metadata_value = clean(metadata_value).casefold()
        if len(metadata_value) >= 5:
            classification_description = re.sub(
                re.escape(metadata_value), " ", classification_description,
                flags=re.IGNORECASE)
    combined = title + " " + classification_description

    # Cancellation/postponement status overrides every other eligibility
    # signal. Calendar pages may retain a dated listing after the event is off.
    cancellation_patterns = [
        r"\b(?:canceled|cancelled|postponed)\b",
        r"\btickets?\s+(?:will be|are being)\s+(?:automatically\s+)?refunded\b",
        r"\b(?:event|performance|show|concert)\s+(?:is|was|has been)\s+(?:canceled|cancelled|postponed)\b",
    ]
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in cancellation_patterns[:1]):
        return True
    if any(re.search(pattern, description, re.IGNORECASE) for pattern in cancellation_patterns[1:]):
        return True
    # STG's canceled-event pages use a standalone status word after the
    # presenter/title and explicitly promise automatic ticket refunds.
    if re.search(r"\b(?:canceled|cancelled|postponed)\b", description, re.IGNORECASE) and re.search(r"\brefund(?:ed|s)?\b", description, re.IGNORECASE):
        return True

    # Governance and administrative meetings are calendar events, not productions.
    # Keep this title-scoped so a play mentioning a meeting is not rejected.
    governance_meeting_patterns = [
        r"\bboard\s+(?:of\s+directors\s+)?meeting\b",
        r"\b(?:committee|task force|membership|members)\s+meeting\b",
        r"\bannual\s+(?:general\s+)?meeting\b",
        r"\b(?:general|special)\s+membership\s+meeting\b",
        r"\bpublic\s+meeting\b",
        r"\b(?:town hall|listening session|public hearing)\b",
        r"\b(?:executive|finance|governance)\s+committee\b",
    ]
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in governance_meeting_patterns):
        return True

    # Informal play-reading clubs are community gatherings, not productions.
    # The wording targets recurring script-evaluation meetups, not staged readings.
    nonproduction_reading_patterns = [
        r"\bcold reads?\s*/\s*cold brews?\b",
        r"\bmonthly gathering\b.{0,180}\bread(?:ing)? plays\b.{0,180}\bpublic house\b",
    ]
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in nonproduction_reading_patterns):
        return True

    # Exclude instructional/participatory listings rather than public performances.
    instructional_patterns = [
        r"(?<![\w-])class(?:es)?(?![\w-])",
        r"\bworkshops?\b",
        r"\bmaster\s*class(?:es)?\b",
        r"\blessons?\b",
        r"\bcourses?\b",
        r"\btraining\b",
        r"\bcamps?\b",
        r"\bauditions?\b",
    ]
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in instructional_patterns):
        return True

    # Reject educational, outreach, and participation programs even when
    # their titles contain the name of a musical or play (e.g. "Broadway
    # Inclusion Program - Beauty and the Beast"). These are not performances.
    program_title_patterns = [
        r"\bprogram(?:me)?\b",
        r"\bprogramming\b",
    ]
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in program_title_patterns):
        return True

    activity_program_patterns = [
        r"\btheatre arts programming\b",
        r"\btheater arts programming\b",
        r"\bparticipants?\s+(?:meet|gather|participate|explore|engage)\b",
        r"\b(?:weekly|once a week)\s+(?:sessions?|meetings?|activities|classes)\b",
        r"\b(?:register here|registration required|sign up to participate)\b",
        r"\b(?:final|end[- ]of[- ](?:quarter|term|session))\s+(?:share|showcase|presentation)\b",
        r"\bmovement[- ]based activities\b",
    ]
    if any(re.search(pattern, description, re.IGNORECASE) for pattern in activity_program_patterns):
        return True

    # Social/community gatherings are not productions merely because an
    # event aggregator lists them alongside theatre and live entertainment.
    # Match the stated purpose as well as the gathering format so that a play
    # with a post-show discussion or a social scene in its description survives.
    nonproduction_gathering_patterns = [
        r"\b(?:networking|social|community)\s+(?:mixer|gathering|meetup)\b",
        r"\b(?:a|an|the)\s+(?:community\s+)?gathering\b.{0,250}\b(?:celebrate|reflect on|share|connect|network)\b",
        r"\b(?:mixer|meetup)\b.{0,180}\b(?:network|connect|celebrate|reflect on)\b",
    ]
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in nonproduction_gathering_patterns):
        return True

    # Seasonal attractions and civic/community event formats are not staged
    # theatre productions. Keep this contextual so theatre festivals and
    # immersive plays are not excluded merely for mentioning a holiday or venue.
    non_theatre_format_patterns = [
        r"\b(?:holiday|christmas|winter|summer)\s+(?:light displays?|lights? tours?|light trails?)\b",
        r"\b(?:drive[- ]through|walk[- ]through)\s+(?:light displays?|holiday lights?|christmas lights?)\b",
        r"\b(?:tree lighting|tree[- ]lighting ceremony|menorah lighting|lighting ceremony)\b",
        r"\b(?:parades?|fireworks displays?|fireworks shows?|fireworks celebrations?)\b",
        r"\b(?:farmers?|craft|street|food|holiday|christmas|winter|summer|makers?)\s+markets?\b",
        r"\b(?:craft|street|food|community) fairs?\b",
        r"\b(?:food|beer|wine) festivals?\b",
        r"\b(?:guided|walking|boat|bus|historical|ghost) tours?\b",
        r"\b(?:haunted houses?|corn mazes?|pumpkin patches?|ice skating|carousel rides?)\b",
        r"\b(?:fun runs?|road races?|marathons?|sporting events?|athletic competitions?)\b",
    ]
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in non_theatre_format_patterns):
        return True

    venue_context = clean(item.get("venue", "")).casefold()
    # Outdoor light displays are commonly listed under short branded names
    # ("Clam Lights", for example). Require both a lights title and a
    # non-theatre outdoor-attraction venue to avoid matching a play title alone.
    if (re.search(r"\blights?\b", title, re.IGNORECASE)
            and re.search(r"\b(?:park|beach|waterfront|garden|zoo|arboretum)\b", venue_context)):
        return True

    # Explicit source taxonomy can identify non-performing activities even
    # when a listing title is vague. Avoid broad "arts and entertainment" tags.
    taxonomy = " ".join((
        clean(item.get("categories", "")),
        clean(item.get("genres", "")),
        clean(item.get("event_type", "")),
    )).casefold()
    if re.search(r"\b(?:fair|market|tourism|recreation|sports?|outdoors?|holiday attraction)\b", taxonomy):
        return True

    # Generic archive/index pages are not individual productions, even if
    # their publisher attaches a date to the page. Do not reject productions
    # merely because their title contains words such as "archive" in a story title.
    if re.search(r"\b(?:calendar|event archive|events archive|archive of events)\b|\barchive\s*$", title, re.IGNORECASE):
        return True

    # Exclude ballet and opera, plus explicitly identified stand-up comedy.
    # Keep sketch comedy, improv, plays and musicals eligible.
    out_of_scope_patterns = [
        r"\bballet\b",
        r"\bopera\b",
        r"\bstand[ -]?up\b",
        r"\bstandup\b",
    ]
    if any(re.search(pattern, combined, re.IGNORECASE) for pattern in out_of_scope_patterns):
        return True

    # Exclude speakeasy/casino-format events regardless of whether they
    # describe themselves as immersive. Immersive plays remain eligible.
    speakeasy_patterns = [
        r"\bspeakeas(?:y|ies)\b",
        r"\bcasino\b",
        r"\bgambling\b",
    ]
    # A casino/gambling reference in the title is a clear event-format signal;
    # in descriptions, require a format phrase to avoid excluding a play just
    # because its story happens to mention a casino.
    if re.search(speakeasy_patterns[0], combined, re.IGNORECASE):
        return True
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in speakeasy_patterns[1:]):
        return True
    if re.search(r"\bcasino\s+(?:night|format|style|themed|experience|event|party|games?)\b|\bgambling\s+(?:night|format|event|experience|party)\b", description, re.IGNORECASE):
        return True

    # Apply broad title-only exclusions such as tours and concerts.
    return any(term.casefold() in title for term in CFG.get("exclude_title_terms", []))


def obvious_non_theatre(item):
    """Cheap title-only rejection before any candidate-specific network work."""
    title = clean(item.get("title", ""))
    return bool(re.search(
        r"\b(?:rave|club night|countdown club night|dance party|listening party|"
        r"viewing party|screening|movie|cinema|film screening|yoga|auction|"
        r"soirée|soiree|new year'?s eve party|nye party|midnight kiss|"
        r"stand[ -]?up|open[ -]?mic|comedy (?:showcase|club|lineup|night|roast)|"
        r"concert|jazz|orchestra|chorale|choir|symphony|album release|release show)\b",
        title, re.I))


def theatrical_eligibility_reason(item, official_text=""):
    """Fail closed unless affirmative evidence identifies an eligible staged format."""
    title = clean(item.get("title", ""))
    description = clean(item.get("description", ""))
    text = title + " " + description + " " + clean(official_text)
    if is_excluded_event(item):
        return ""
    # Stand-up and comedy lineups are not theatre, even when advertised as
    # a comedy show or hosted by a venue with a stage.
    # Cabaret/variety nights are not within the page's theatre-pick remit.
    # Crucially, "performers improvise" is not evidence of an improv production.
    non_theatre = r"\b(?:cabaret|variety night|concert|jazz|orchestra|chorale|choir|symphony|music session|music monday|music night|release show|album release|viewing party|screening|movie|yoga|afternoon tea|dance night|square dance|fundraiser comedy show|stand[ -]?up|open[ -]?mic|comedy (?:showcase|club|lineup|night|open mic|roast|fundraiser)|comics? roasting|featuring (?:comics|comedians)|stand[ -]?up comedians?|comedy roast)\b"
    if re.search(non_theatre, text, re.I):
        return ""
    patterns = [
        r"\b(?:stage|staged|theatrical|theatre|theater)\s+(?:production|play|adaptation|performance|reading|premiere|version)\b",
        r"\b(?:a|an|the|original|new|full[- ]length|one[- ]act|two[- ]act|one[- ]person|solo|immersive)\s+(?:musical|play|drama|farce|monologue)\b",
        r"\b(?:musical theatre|musical theater|stage play|straight play|staged reading|dramatic reading|sketch comedy|long[- ]form improv|short[- ]form improv|improv(?:ised|isational|isational|ization)? (?:comedy )?(?:show|production|performance|troupe)|improvised musical|improvisational comedy|theatresports|theater sports)\b",
        r"\b(?:a|an|the|original|new|full[- ]length|one[- ]act|two[- ]act|one[- ]person)\s+comedy\s+play\b",
        r"\b(?:theatrical|theatre|theater|stage|staged)\s+comedy\s+(?:play|production|performance)\b",
        r"\b(?:cast of|cast includes|onstage|on stage)\b",
        r"\b(?:performs?|presents?|starring)\s+.{1,100}\b(?:musical|play|drama|farce|adaptation|monologue)\b",
        r"\b(?:drama|musical|theatre|theater|play|sketch)\s+(?:production|show|performance|troupe)\b",
    ]
    for pattern in patterns:
        if re.search(pattern, text, re.I):
            return "eligible staged format"
    return ""


def music_event_exclusion_reason(item):
    """Identify concerts using event taxonomy and event-page evidence, not performer names."""
    title = clean(item.get("title", ""))
    description = clean(item.get("description", ""))
    categories = clean(item.get("categories", ""))
    genres = clean(item.get("genres", ""))
    taxonomy = " ".join((categories, genres)).casefold()

    # Explicit source taxonomy is the strongest signal. A musical's plot or
    # description may mention music, but an event classified as the Music
    # genre is a concert/music event rather than a theatre production.
    if re.search(r"(?<![a-z])music(?![a-z])", taxonomy):
        return "source category/genre is Music"

    # Strong descriptive signals that identify a live music event. Avoid
    # generic words such as "music", "song", or "band" by themselves because
    # legitimate theatre productions can contain original/live music.
    if re.search(r"\bconcerts?\b", title, re.IGNORECASE):
        return "event title identifies a concert"

    # Instrumental ensembles and brass bands are concert presenters, not theatre
    # productions. Use ensemble type as a signal rather than excluding every
    # event whose title or description merely mentions a band or music.
    if re.search(r"\b(?:brass|wind|marching|concert) bands?\b", title + " " + description, re.IGNORECASE):
        return "event title/description identifies a band concert"

    # Recurring genre/music sessions and musician-led pub events are concerts,
    # not staged theatre. Keep these signals title-scoped or require an
    # explicit description of musicians playing, to protect theatrical plays.
    if re.search(r"\b(?:irish|jazz|folk|country|rock|blues|bluegrass|traditional|classical) music (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|night|session|jam)\b|\b(?:music|jazz|folk|bluegrass) (?:jam|session|open mic)\b", title, re.I):
        return "event title identifies a music session"
    if re.search(r"\b(?:plays?|perform(?:s|ing)?|present(?:s|ing)?)\s+(?:live\s+)?(?:traditional\s+|irish\s+|jazz\s+|folk\s+|country\s+|rock\s+|blues\s+|classical\s+){0,2}(?:music|tunes)\b|\bopen (?:music )?(?:jam|session)\b", description, re.I):
        return "event description identifies musicians performing music or a jam session"

    music_description_patterns = [
        r"\bsinger[- ]songwriter\b",
        r"\blive music(?: performance| event| show)?\b",
        r"\b(?:music|concert) tour\b",
        r"\b(?:headlined|headline|headlining) tours?\b",
        r"\b(?:album|ep|single) (?:release|launch) (?:show|party|event)\b",
        r"\b(?:rock|pop|jazz|country|folk|indie|hip[- ]hop|reggae|metal) (?:music )?(?:artist|band|group)\b",
        r"\b(?:orchestra|symphony orchestra) (?:performs?|concert)\b",
        r"\bdj set\b",
    ]
    combined = (title + " " + description).casefold()
    for pattern in music_description_patterns:
        if re.search(pattern, combined, re.IGNORECASE):
            return "event description identifies a live music/concert performance"

    # Calendar cards often omit genre and a performer's name alone is not
    # enough to classify an event. Inspect the dated event page before
    # selection; STG exposes an explicit 'Genres: Music' field on show pages.
    event_url = item.get("event_url") or item.get("url")
    if event_url:
        try:
            response = requests.get(event_url, headers=HEADERS, timeout=12)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            page_text = clean(soup.get_text(" ", strip=True))

            # Read explicit genre labels in the rendered page text. This is
            # deliberately label-bound, not a loose search for the word music.
            if re.search(r"\bGenres\s+Music\b", page_text, re.IGNORECASE):
                return "event page explicitly lists Genres: Music"

            # Also inspect structured event metadata where publishers expose
            # genre/category/keywords rather than a visible genre label.
            scripts = soup.select('script[type="application/ld+json"]')
            stack = []
            for script in scripts:
                try:
                    stack.append(json.loads(script.string or script.get_text()))
                except Exception:
                    continue
            while stack:
                obj = stack.pop()
                if isinstance(obj, list):
                    stack.extend(obj)
                elif isinstance(obj, dict):
                    graph = obj.get("@graph")
                    if isinstance(graph, list):
                        stack.extend(graph)
                    for key in ("genre", "category", "keywords"):
                        value = obj.get(key)
                        if isinstance(value, list):
                            value = " ".join(clean(x.get("name") if isinstance(x, dict) else x) for x in value)
                        elif isinstance(value, dict):
                            value = clean(value.get("name", ""))
                        if re.fullmatch(r"\s*music\s*", clean(value), re.IGNORECASE):
                            return "event structured metadata classifies it as Music"
        except Exception as exc:
            print("EVENT CLASSIFICATION LOOKUP WARNING:", title, str(exc))
    return ""

def parse_nwtheatre_run_end_dates(html_text, productions):
    """Attach independent directory closing dates to already-discovered shows only.

    This directory is validation metadata, never a source of candidate shows
    or performance dates. A title must match exactly before one date range.
    """
    soup = BeautifulSoup(html_text or "", "html.parser")
    page_text = clean(soup.get_text(" ", strip=True))
    date_pattern = r"\((\d{1,2})/(\d{1,2})\s*[-–]\s*(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\)"

    for production in productions:
        title = clean(production.get("title", ""))
        if not title:
            continue
        pattern = re.compile(re.escape(title) + r"\s*" + date_pattern, re.IGNORECASE)
        matches = list(pattern.finditer(page_text))
        parsed_dates = []
        for match in matches:
            month, day, end_month, end_day, end_year = match.groups()
            year = int(end_year or "2026")
            try:
                date(year, int(month), int(day))
                finish_year = year + (1 if int(end_month) < int(month) else 0)
                finish = date(finish_year, int(end_month), int(end_day))
            except ValueError:
                continue
            parsed_dates.append(finish.isoformat())
        unique_dates = sorted(set(parsed_dates))
        if len(unique_dates) == 1:
            production["run_end_date"] = unique_dates[0]
            production["run_end_source"] = "NWTheatre 2026 Shows directory"
    return productions

def producer_is_presenter(item):
    if item.get("producer_type") == "presenter":
        return True
    text = clean(item.get("producer") or "").casefold()
    venue = clean(item.get("venue") or "").casefold()
    names = ("seattle theatre group", "broadway across america")
    venues = ("paramount theatre", "moore theatre", "neptune theatre")
    return any(name in text for name in names) or (not text and any(v in venue for v in venues))


def producer_key(item):
    # Never use a calendar/source name as a producing company. Venue is only a
    # last-resort diversity key when no producer identity is known.
    value = clean(item.get("producer") or item.get("venue") or "")
    return re.sub(r"\s+", " ", value).casefold()


def merge(existing, incoming):
    records = {}
    # Re-key legacy records using producer identity where available, coalescing
    # duplicates that were previously split by inconsistent venue labels.
    for prior in existing:
        if not prior.get("title"):
            continue
        pid = identity(prior["title"], prior.get("producer") or prior.get("venue", ""))
        prior["id"] = pid
        if pid not in records:
            records[pid] = prior
        else:
            kept = records[pid]
            kept["performance_dates"] = sorted(set(kept.get("performance_dates", [])) | set(prior.get("performance_dates", [])))
            occurrences = kept.setdefault("performance_occurrences", [])
            seen = {(x.get("date"), x.get("event_url")) for x in occurrences}
            for occurrence in prior.get("performance_occurrences", []):
                key = (occurrence.get("date"), occurrence.get("event_url"))
                if key not in seen:
                    occurrences.append(occurrence)
                    seen.add(key)
            kept["sources"] = list(dict.fromkeys((kept.get("sources") or []) + (prior.get("sources") or [])))
    for item in incoming:
        if not item.get("title") or not item.get("url"):
            continue
        pid = identity(item["title"], item.get("producer") or item.get("venue", ""))
        item["id"] = pid
        item_dates = set(item.get("performance_dates") or [])
        if item.get("start_date"):
            item_dates.add(item["start_date"])
        # Keep each explicitly listed performance date paired with the event URL
        # that supplied it. This prevents a merged production from retaining an
        # unrelated/older occurrence URL.
        incoming_occurrences = [
            {"date": day, "event_url": item.get("event_url") or item.get("url")}
            for day in sorted(item_dates)
            if item.get("event_url") or item.get("url")
        ]
        prior = records.get(pid)
        if not prior:
            # Cross-source identity must be corroborated; title-only matching
            # merges unrelated works (for example, a play and a music act with
            # the same title). Require an explicit overlapping performance date
            # plus either the same known producer or the same known venue.
            title_key = featured_title_key(item.get("title"))
            incoming_producer = re.sub(r"[^a-z0-9]+", " ", clean(item.get("producer")).casefold()).strip()
            incoming_venue = cross_source_venue_key(item)
            incoming_dates = set(item_dates)
            for existing_id, existing in records.items():
                if featured_title_key(existing.get("title")) != title_key:
                    continue
                existing_dates = set(existing.get("performance_dates") or [])
                if existing.get("start_date"):
                    existing_dates.add(existing["start_date"])
                if not incoming_dates.intersection(existing_dates):
                    continue
                existing_producer = re.sub(r"[^a-z0-9]+", " ", clean(existing.get("producer")).casefold()).strip()
                existing_venue = cross_source_venue_key(existing)
                same_producer = bool(incoming_producer and existing_producer
                                     and incoming_producer == existing_producer)
                same_venue = bool(incoming_venue and existing_venue
                                  and incoming_venue == existing_venue)
                if same_producer or same_venue:
                    prior = existing
                    pid = existing_id
                    item["id"] = pid
                    print("MERGED CROSS-SOURCE PRODUCTION:", clean(item.get("title")),
                          "| corroboration:", "producer" if same_producer else "venue",
                          "| producer:", clean(item.get("producer") or existing.get("producer")) or "(unconfirmed)")
                    break
        if prior:
            # Preserve exact listed dates; never infer that a production runs daily.
            known = set(prior.get("performance_dates") or [])
            if prior.get("start_date"):
                known.add(prior["start_date"])
            prior["performance_dates"] = sorted(known | item_dates)
            occurrences = prior.get("performance_occurrences") or []
            occurrence_keys = {(x.get("date"), x.get("event_url")) for x in occurrences}
            for occurrence in incoming_occurrences:
                key = (occurrence["date"], occurrence["event_url"])
                if key not in occurrence_keys:
                    occurrences.append(occurrence)
                    occurrence_keys.add(key)
            prior["performance_occurrences"] = occurrences
            if prior["performance_dates"]:
                prior["start_date"] = prior["performance_dates"][0]
                prior["end_date"] = prior["performance_dates"][-1]
            if item.get("run_end_date") and (not prior.get("run_end_date") or item["run_end_date"] > prior["run_end_date"]):
                prior["run_end_date"] = item["run_end_date"]
            for key in ("venue", "producer", "description", "categories", "genres", "event_url", "producer_url", "ticket_url", "source_priority", "producer_type"):
                if item.get(key) and (not prior.get(key) or key in ("producer_url", "ticket_url", "source_priority", "producer_type")):
                    prior[key] = item[key]
            # Replace an older calendar URL with the best destination discovered now.
            # Refresh stale event URLs from the current calendar extraction.
            # Preserve a previously validated producer/ticket destination when present.
            if item.get("event_url"):
                prior["event_url"] = item["event_url"]
                if not prior.get("producer_url") and not prior.get("ticket_url"):
                    prior["url"] = item["event_url"]
            # Keep a verified show-specific producer destination discovered
            # from another source, even when today's occurrence came from an
            # aggregator's dated event page.
            if item.get("producer_url"):
                prior["producer_url"] = item["producer_url"]
                prior["url"] = item["producer_url"]
            if item.get("ticket_url") and not prior.get("producer_url"):
                prior["ticket_url"] = item["ticket_url"]
                prior["url"] = item["ticket_url"]
            if item.get("url") and (item.get("producer_url") or item.get("ticket_url")):
                prior["url"] = item["url"]
            prior.setdefault("sources", [])
            if item["source"] not in prior["sources"]:
                prior["sources"].append(item["source"])
        else:
            item["performance_dates"] = sorted(item_dates)
            item["performance_occurrences"] = incoming_occurrences
            item["sources"] = [item.pop("source")]
            item["featured"] = False
            records[pid] = item
    return list(records.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--test-facebook", action="store_true")
    args = parser.parse_args()
    if args.test_facebook:
        import os
        page_id = os.environ.get("FB_PAGE_ID")
        token = os.environ.get("FB_PAGE_ACCESS_TOKEN")
        if not page_id or not token:
            raise RuntimeError("Missing FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN secrets")
        version = os.environ.get("META_GRAPH_VERSION", "v27.0")
        response = requests.get("https://graph.facebook.com/" + version + "/" + page_id,
            params={"fields": "id,name", "access_token": token}, timeout=30)
        response.raise_for_status()
        page = response.json()
        if str(page.get("id")) != str(page_id):
            raise RuntimeError("Facebook returned a Page ID that does not match FB_PAGE_ID")
        print("FACEBOOK CONNECTION OK:", page.get("name"), "(", page.get("id"), ")")
        return
    productions_path = DATA / "productions.json"
    featured_path = DATA / "featured.json"
    productions = json.loads(productions_path.read_text()) if productions_path.exists() else []
    featured = json.loads(featured_path.read_text()) if featured_path.exists() else []
    found = []
    today = datetime.now(TZ).date().isoformat()
    enabled_sources = [source for source in CFG["sources"] if source.get("enabled")]
    # Fetch calendars sequentially to reduce bursts that may trigger source-side throttling.
    for source in enabled_sources:
        try:
            extracted = extract(source)
            listings = extracted["productions"]
            found.extend(listings)
            dated = sum(1 for item in listings if item.get("performance_dates") or item.get("start_date"))
            today_items = []
            for item in listings:
                dates = set(item.get("performance_dates") or [])
                if not dates and item.get("start_date"):
                    dates.add(item["start_date"])
                if today in dates:
                    today_items.append(item)
            passed = []
            rejected = []
            for item in today_items:
                reason = ""
                if is_excluded_event(item):
                    reason = "non-production / out-of-scope classification"
                else:
                    music_reason = music_event_exclusion_reason(item)
                    if music_reason:
                        reason = "music event: " + music_reason
                if reason:
                    rejected.append((clean(item.get("title", "(untitled)")), reason))
                else:
                    passed.append(clean(item.get("title", "(untitled)")))
            print("SOURCE TODAY CHECK:", source["name"],
                  "| dated listings:", len(today_items),
                  "| pass production filters:", len(passed),
                  "| rejected:", len(rejected))
            for title in passed:
                print("  TODAY CANDIDATE:", title)
            for title, reason in rejected:
                print("  TODAY REJECTED:", title, "-", reason)
            print("Fetched:", source["name"])
            diag = extracted.get("diagnostic", {})
            print("SOURCE RESPONSE:", source["name"],
                  "| HTTP:", diag.get("status"),
                  "| bytes:", diag.get("bytes"),
                  "| final URL:", diag.get("final_url"),
                  "| title:", diag.get("page_title"))
            print("SOURCE MARKUP:", source["name"],
                  "| JSON-LD:", diag.get("jsonld_scripts"),
                  "| event-like nodes:", diag.get("event_nodes"),
                  "| time nodes:", diag.get("time_nodes"),
                  "| links:", diag.get("links"))
            if source["name"] == "NWTheatre Calendar":
                print("NWTHEATRE SCRIPTS:", json.dumps(diag.get("scripts", []), ensure_ascii=False))
                print("NWTHEATRE IFRAMES:", json.dumps(diag.get("iframes", []), ensure_ascii=False))
                print("NWTHEATRE CALENDAR MARKERS:", json.dumps(diag.get("calendar_markers", {}), ensure_ascii=False))
                print("NWTHEATRE DATE ELEMENTS:", json.dumps(diag.get("date_attributes", []), ensure_ascii=False))
                print("NWTHEATRE JSONLD:", json.dumps(diag.get("jsonld_summaries", []), ensure_ascii=False))
                print("NWTHEATRE INLINE CALENDAR DATA:", json.dumps(diag.get("calendar_inline_scripts", []), ensure_ascii=False))
                print("NWTHEATRE AI1EC EXPORT:", json.dumps(diag.get("ai1ec_export", {}), ensure_ascii=False))
            print("CALENDAR INVENTORY:", source["name"], "-", len(listings), "dated listings")
            if source.get("discovery_only"):
                print("DISCOVERY LEADS:", source["name"], "-", len(listings), "productions; aggregator dates are not treated as performances")
                for item in listings[:10]:
                    run_range = (item.get("run_start_date") or "?") + " to " + (item.get("run_end_date") or "?")
                    print("  DISCOVERY:", clean(item.get("title", "(untitled)")), "| run range:", run_range, "| page:", item.get("event_url") or item.get("url"))
            else:
                for item in listings[:3]:
                    print("  LISTING:", clean(item.get("title", "(untitled)")), "| dates:", ", ".join(item.get("performance_dates") or ([item.get("start_date")] if item.get("start_date") else [])) or "(none)")
        except Exception as exc:
            print("SOURCE ERROR", source["name"], str(exc), file=sys.stderr)
    # Resolve aggregator leads against official show/ticket calendars before selection.
    discovery_sources = {"BroadwayWorld Seattle Regional Shows", "Village Theatre See a Show", "ArtsWest All Events", "Seattle Rep on TeenTix", "Intiman Theatre Official Productions", "Seattle Small Theatre Companies Directory"}
    discovery_leads = [item for item in found if item.get("source") in discovery_sources]
    verified_leads = 0
    discovery_leads.sort(key=lambda item: (
        0 if item.get("source") == "Village Theatre See a Show" else 1,
        item.get("source_priority", 3),
        item.get("run_end_date") or "9999-12-31",
        item.get("run_start_date") or "9999-12-31",
        clean(item.get("title")).casefold()))
    verified_discovery_ids = set()
    # Keep discovery bounded, but prioritize first-party/high-quality sources
    # before broad aggregators so noisy directory leads cannot crowd them out.
    for lead in discovery_leads[:50]:
        occurrences = verify_discovery_schedule(lead)
        if occurrences:
            lead["performance_dates"] = sorted({x["date"] for x in occurrences})
            lead["start_date"] = lead["performance_dates"][0]
            lead["end_date"] = lead["performance_dates"][-1]
            lead["performance_occurrences"] = occurrences
            lead["event_url"] = lead.get("producer_url") or lead.get("verified_schedule_url") or lead.get("event_url")
            lead["url"] = lead["event_url"]
            verified_discovery_ids.add(identity(lead["title"], lead.get("producer") or lead.get("venue", "")))
            verified_leads += 1
        else:
            # A generic card date/run range is not an actual performance date.
            lead["performance_dates"] = []
            lead["start_date"] = None
            lead["end_date"] = None
            lead["performance_occurrences"] = []
    print("DISCOVERY SCHEDULE SUMMARY:", min(50, len(discovery_leads)), "of", len(discovery_leads), "leads checked;",
          verified_leads, "productions with explicit dates verified")
    # Repair legacy records where TPS was incorrectly treated as the producer.
    for prior in productions:
        if (clean(prior.get("producer")).casefold() == "theatre puget sound"
                and "Theatre Puget Sound Community Events Calendar" in (prior.get("sources") or [])):
            prior["producer"] = ""
            prior["producer_type"] = "aggregator"
    productions = merge(productions, found)
    # Unverified discovery-only records must not retain dates previously
    # harvested from generic listing cards or stale saved inventory.
    for production in productions:
        sources = set(production.get("sources") or [])
        if (sources and sources.issubset(discovery_sources)
                and production.get("id") not in verified_discovery_ids):
            production["performance_dates"] = []
            production["start_date"] = None
            production["end_date"] = None
            production["performance_occurrences"] = []
    # Apply verified metadata corrections before producer-diversity selection.
    for production in productions:
        for override in CFG.get("production_overrides", []):
            if clean(production.get("title")).casefold() == clean(override.get("title")).casefold():
                for key in ("producer", "venue"):
                    if override.get(key):
                        production[key] = override[key]
                break

    # Independent run-end cross-check: metadata only. This source cannot add
    # productions or performance dates; it can only validate a closing date
    # for a title already present in the calendar-derived inventory.
    try:
        directory_url = "https://www.nwtheatre.org/shows2026/"
        directory_response = requests.get(directory_url, headers=HEADERS, timeout=15)
        directory_response.raise_for_status()
        before_count = len(productions)
        productions = parse_nwtheatre_run_end_dates(directory_response.text, productions)
        validated = [p for p in productions if p.get("run_end_source") == "NWTheatre 2026 Shows directory"]
        print("RUN-END CROSS-CHECK:", len(validated), "existing productions matched; inventory unchanged:", len(productions) == before_count)
    except Exception as exc:
        print("RUN-END CROSS-CHECK WARNING:", str(exc))

    already = {x.get("production_id") for x in featured}
    # Match production titles independently of calendar-added venue and
    # occurrence labels (e.g. "(matinee)" vs "(pay-what-you-choose)").
    already_titles = {featured_title_key(x.get("title")) for x in featured if x.get("title")}
    candidates = []
    # One pick per producer within a rolling seven-day window.
    recent_cutoff = datetime.now(TZ).date().toordinal() - 7
    recent_producers = set()
    for entry in featured:
        published = entry.get("published_at")
        if not published:
            continue
        try:
            published_date = dateparser.parse(published).date()
        except Exception:
            continue
        if published_date.toordinal() >= recent_cutoff:
            key = producer_key(entry)
            # Union Arts Center is a venue, not a single producing company.
            # Do not let its recent appearance suppress another UAC production.
            if key and "union arts center" not in key:
                recent_producers.add(key)

    for p in productions:
        title_key = featured_title_key(p.get("title"))
        if p.get("id") in already or (title_key and title_key in already_titles) or p.get("featured"):
            print("SKIPPED ALREADY FEATURED PRODUCTION:", p.get("title", "(untitled)"))
            continue
        # A pick must have a performance explicitly listed for today.
        performance_dates = set(p.get("performance_dates") or [])
        if not performance_dates and p.get("start_date"):
            performance_dates.add(p["start_date"])
        if today not in performance_dates:
            continue
        # Suppress specifically identified bad calendar occurrences when a
        # third-party listing conflicts with its linked ticket page or producer schedule.
        excluded_occurrence = any(
            clean(rule.get("title")).casefold() == clean(p.get("title")).casefold()
            and rule.get("date") == today
            for rule in CFG.get("exclude_occurrences", [])
        )
        if excluded_occurrence:
            print("SKIPPED INVALIDATED CALENDAR OCCURRENCE:", p.get("title"), "-", today)
            continue
        # Reject stale calendar occurrences only when an independent directory
        # explicitly confirms that the production closed before today.
        if p.get("run_end_source") == "NWTheatre 2026 Shows directory" and p.get("run_end_date") and p["run_end_date"] < today:
            print("SKIPPED CLOSED PRODUCTION:", p.get("title"), "- run ended", p["run_end_date"])
            continue
        if is_excluded_event(p):
            print("SKIPPED NON-PRODUCTION EVENT:", p.get("title", "(untitled)"),
                  "| format/category/description indicates this is not a staged theatre production")
            continue
        music_reason = music_event_exclusion_reason(p)
        if music_reason:
            print("SKIPPED MUSIC CONCERT:", p.get("title", "(untitled)"), "-", music_reason)
            continue
        key = producer_key(p)
        is_uac_venue = "union arts center" in key
        if key and key in recent_producers and not is_uac_venue:
            print("SKIPPED FOR PRODUCER VARIETY:", p.get("title", "(untitled)"), "-", p.get("producer") or p.get("venue"))
            continue
        candidates.append(p)
    # A verified earlier closing date wins; unknown closing dates sort after known dates.
    # Existing presenter/source priorities break ties between equally urgent shows.
    candidates.sort(key=lambda p:(p.get("run_end_date") or "9999-12-31",
      1 if producer_is_presenter(p) else 0, p.get("source_priority", 3),
      p["title"].casefold(), p.get("venue","").casefold()))
    if not candidates:
        print("No validated future production found. No post will be published.")
    if candidates:
        # Prefer locally affirmative leads without excluding sparse theatre listings.
        candidates.sort(key=lambda p: (not bool(theatrical_eligibility_reason(p)),
            p.get("run_end_date") or "9999-12-31",
            p.get("source_priority", 3),
            1 if producer_is_presenter(p) else 0,
            p["title"].casefold(), p.get("venue", "").casefold()))
        selected_verified = False
        checked = 0
        # Do not let low-confidence NYE/community-event leads exhaust the
        # final independent verification budget before theatre-source leads.
        max_candidate_checks = 60
        for pick in candidates:
            if obvious_non_theatre(pick):
                print("EARLY THEATRE GUARD: rejected obvious non-theatre:", pick.get("title"))
                continue
            if checked >= max_candidate_checks:
                print("FINAL PUBLICATION GUARD: candidate verification budget exhausted:", checked)
                break
            checked += 1
            # Last-chance publication guard: selection and publishing must share
            # the same theatre-scope rules, even if a future code path adds a
            # candidate without passing through the normal inventory filter.
            if is_excluded_event(pick):
                print("FINAL PUBLICATION GUARD: rejected non-theatre event:", pick.get("title", "(untitled)"))
                continue
            # Report and use the exact occurrence URL associated with today's listed date.
            todays_occurrences = [
                occurrence for occurrence in (pick.get("performance_occurrences") or [])
                if occurrence.get("date") == today and occurrence.get("event_url")
            ]
            # Prefer the producing company's own domain for the matching date;
            # use a ticketing/calendar URL only when no producer event page exists.
            preferred_hosts = {
                urlparse(source.get("url", "")).netloc.casefold().removeprefix("www.")
                for source in CFG.get("sources", [])
                if source.get("producer") and clean(source.get("producer")).casefold() == clean(pick.get("producer")).casefold()
            }
            calendar_hosts = {
                urlparse(source.get("url", "")).netloc.casefold().removeprefix("www.")
                for source in CFG.get("sources", [])
            }
            def occurrence_rank(occurrence):
                host = urlparse(occurrence.get("event_url", "")).netloc.casefold().removeprefix("www.")
                is_calendar = host in calendar_hosts
                is_ticket = is_ticketing_host(host)
                is_known_producer = host in preferred_hosts
                # Prefer a producer's dated event page over a ticketing URL or aggregator listing.
                return (0 if is_known_producer or (not is_calendar and not is_ticket) else 1,
                        1 if is_ticket else 0, occurrence.get("event_url", ""))
            ranked_occurrences = sorted(todays_occurrences, key=occurrence_rank)
            event_url = (ranked_occurrences[0].get("event_url") if ranked_occurrences
                         else pick.get("event_url") or pick.get("url"))
            print("CONFIRMED PERFORMANCE DATE:", today)
            print("MATCHING EVENT LISTING:", event_url)
            resolved = []
            for occurrence in ranked_occurrences or [{"event_url": event_url}]:
                occurrence_url = occurrence.get("event_url")
                if not occurrence_url:
                    continue
                preferred, producer_url, ticket_url = event_links(occurrence_url, pick.get("url"), pick)
                for destination in (producer_url, ticket_url, occurrence_url):
                    if destination and destination not in resolved:
                        resolved.append(destination)
            # Existing official links are checked first. Avoid an external search
            # when a producer-specific destination is already available.
            known_hosts = {"showout.ai", "theatrepugetsound.org", "nwtheatre.org",
                           "broadwayworld.com", "teentix.org", "eventbrite.com"}
            has_official = any(urlparse(u).netloc.casefold().removeprefix("www.") not in known_hosts | calendar_hosts
                               and not is_ticketing_host(urlparse(u).netloc) for u in resolved)
            discovered = "" if has_official else discover_official_show_page(pick)
            if discovered and discovered not in resolved:
                resolved.insert(0, discovered)
            # An aggregator occurrence is only a lead.  A production-specific
            # producer page must independently confirm today's exact performance.
            aggregator_hosts = calendar_hosts | {
                "showout.ai", "theatrepugetsound.org", "nwtheatre.org",
                "broadwayworld.com", "teentix.org", "eventbrite.com",
            }
            def official_host(url):
                host = urlparse(url).netloc.casefold().removeprefix("www.")
                return bool(host and host not in aggregator_hosts and
                            not is_ticketing_host(host))
            official_urls = [url for url in resolved if official_host(url)]
            schedule_ok = False
            schedule_url = ""
            official_evidence = []
            for official in official_urls:
                if "villagetheatre.org" in urlparse(official).netloc.casefold():
                    checked = dict(pick, event_url=official, producer_url=official)
                    dates = {entry["date"] for entry in verify_village_theatre_schedule(checked, official)}
                    range_ok = None
                else:
                    dates, range_ok = official_schedule_dates(official, pick, datetime.now(TZ).date())
                official_evidence.append((official, dates, range_ok))
                if range_ok is False:
                    print("FINAL SCHEDULE GUARD: official run excludes today:", pick.get("title"), official)
            # A contradictory production-specific schedule vetoes stale aggregator
            # occurrences even if another page appears to confirm the date.
            conflict = any(range_ok is False for _, _, range_ok in official_evidence)
            confirmations = [url for url, dates, range_ok in official_evidence
                             if today in dates and range_ok is not False]
            if confirmations and not conflict:
                schedule_ok = True
                schedule_url = confirmations[0]
            if conflict:
                print("FINAL SCHEDULE GUARD: contradictory official evidence:", pick.get("title"))
            if not schedule_ok:
                print("FINAL SCHEDULE GUARD: no independent exact performance for", pick.get("title"), today)
                continue
            # Prefer the schedule-confirming official page, then other official
            # pages, then ticketing/calendar pages only if the official schedule
            # independently confirmed the same performance date.
            ordered = [schedule_url] + [url for url in resolved if official_host(url)] + [url for url in resolved if not official_host(url)]
            pick["url"] = next((url for url in dict.fromkeys(ordered) if publication_link_ok(url, pick)), "")
            if not pick["url"]:
                print("FINAL PUBLICATION GUARD: no verified destination:", pick.get("title"))
                continue
            # A working URL and date do not establish theatre eligibility.
            try:
                format_response = requests.get(schedule_url, headers=HEADERS, timeout=12)
                format_response.raise_for_status()
                format_soup = BeautifulSoup(format_response.text, "html.parser")
                format_root = format_soup.select_one("main, article, [role=main]") or format_soup
                format_text = clean(format_root.get_text(" ", strip=True))
            except Exception as exc:
                print("FINAL THEATRE GUARD: official format lookup failed:", pick.get("title"), str(exc)[:180])
                continue
            format_reason = theatrical_eligibility_reason(pick, format_text)
            if not format_reason:
                print("FINAL THEATRE GUARD: no affirmative eligible theatre format:", pick.get("title"))
                continue
            print("FINAL THEATRE GUARD: confirmed", pick.get("title"), format_reason)
            pick["producer_url"] = schedule_url
            pick["ticket_url"] = pick["url"] if is_ticketing_host(urlparse(pick["url"]).netloc) else ""
            print("LINK RESOLUTION: verified destination=", pick["url"])
            selected_verified = True
            break
        else:
            print("No candidate has a verified publication link within the candidate loop. No post will be published.")
            productions_path.write_text(json.dumps(productions, indent=2, ensure_ascii=False) + "\n")
            return
        if not selected_verified:
            print("FINAL PUBLICATION GUARD: no fully verified candidate. No post will be published.")
            return
        description = clean(pick.get("description")) or ("A live theatre production from " + clean(pick.get("producer") or "a local theatre company") + ".")
        # Eventbrite-generated snippets can describe an unrelated dated occurrence.
        # Never publish that ticketing-platform boilerplate as the show's description.
        if re.match(r"^Eventbrite\s*[-–]", description, re.IGNORECASE):
            print("REJECTED STALE TICKETING DESCRIPTION:", description[:180])
            description = ("A live performance from " + clean(pick.get("producer") or "a local theatre company") + ".")
        message = ("🎭 Seattle Theatre Pick of the Day: " + clean(pick["title"]) + "\n\n" +
          description + "\n\n" +
          "📍 " + (pick.get("venue") or "Puget Sound") + "\n🎟️ Details & tickets: " + pick["url"])
        print("PROPOSED PICK:", pick["title"])
        print(message)
        if args.publish and not args.dry_run:
            page_id = __import__("os").environ.get("FB_PAGE_ID")
            token = __import__("os").environ.get("FB_PAGE_ACCESS_TOKEN")
            if not page_id or not token:
                raise RuntimeError("Missing FB_PAGE_ID or FB_PAGE_ACCESS_TOKEN secrets")
            version = __import__("os").environ.get("META_GRAPH_VERSION", "v27.0")
            if not publication_link_ok(pick["url"], pick):
                print("FINAL PUBLICATION GUARD: link failed recheck; no post published.")
                return
            response = requests.post("https://graph.facebook.com/" + version + "/" + page_id + "/feed",
              data={"message":message, "link":pick["url"], "access_token":token}, timeout=30)
            response.raise_for_status()
            featured.append({"production_id":pick["id"], "title":pick["title"],
              "producer":pick.get("producer") or "", "venue":pick.get("venue") or "",
              "published_at":datetime.now(TZ).isoformat(), "url":pick["url"]})
            pick["featured"] = True
            featured_path.write_text(json.dumps(featured, indent=2) + "\n")
            print("Facebook post created:", response.json().get("id"))
    productions_path.write_text(json.dumps(productions, indent=2, ensure_ascii=False) + "\n")

if __name__ == "__main__":
    main()