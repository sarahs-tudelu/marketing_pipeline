"""Read show editions from official calendars. Dates are inclusive venue-local dates."""

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..security import public_url

AGENT = "TudeluEventFinder/1.0"
CONSTRUCTION = "Construction"
DESIGN = "Interior design"


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    url: str
    parser: str
    sector: str = ""


SOURCES = (
    Source(
        "ibs", "NAHB Builders’ Show", "https://www.buildersshow.com/future-show-dates", "nahb", CONSTRUCTION
    ),
    Source(
        "agc",
        "Associated General Contractors of America",
        "https://www.agc.org/future-agc-meetings",
        "agc",
        CONSTRUCTION,
    ),
    Source("woc", "World of Concrete", "https://www.worldofconcrete.com/", "structured", CONSTRUCTION),
    Source(
        "tise", "The International Surface Event", "https://www.intlsurfaceevent.com/", "structured", DESIGN
    ),
    Source("hd", "HD Expo", "https://hdexpo.hospitalitydesign.com/", "banner", DESIGN),
    Source("icff", "ICFF", "https://icff.com/", "banner", DESIGN),
    Source(
        "csc",
        "Construction Super Conference",
        "https://constructionsuperconference.com/hotel/hotel-accommodations/",
        "conference_venue",
        CONSTRUCTION,
    ),
    Source(
        "ihfra",
        "International Home Furnishings Representatives Association",
        "https://ihfra.org/markets/",
        "markets",
        DESIGN,
    ),
    Source(
        "emerald",
        "Emerald Design & Construction",
        "https://www.emeraldx.com/market/design-renovation-construction/",
        "directory",
    ),
)


@dataclass(frozen=True)
class Listing:
    name: str
    sector: str
    starts: date
    ends: date
    city: str
    venue: str = ""
    withdrawn: bool = False

    def record(self, source):
        # Emerald lists some of the same annual shows as their own organizers.
        series = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")
        return asdict(self) | {
            "id": f"{series}-{self.starts.year}",
            "starts": self.starts.isoformat(),
            "ends": self.ends.isoformat(),
            "source": source.key,
            "url": source.url,
        }


def fingerprint(event):
    return hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()


class CalendarHTML(HTMLParser):
    """Collect only visible text, table rows, calendar cards and structured event scripts."""

    def __init__(self):
        super().__init__()
        self.words, self.tables, self.cards, self.scripts = [], [], [], []
        self.hidden = ""
        self.script = self.row = self.cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"script", "style"}:
            self.hidden = tag
            if tag == "script" and attrs.get("type", "").lower() == "application/ld+json":
                self.script = []
        elif "data-card-date" in attrs:
            self.cards.append(attrs)
        elif tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []
        elif tag in {"br", "p"} and self.cell is not None:
            self.cell.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            if self.script is not None:
                self.scripts.append("".join(self.script))
            self.hidden, self.script = "", None
        elif tag in {"td", "th"} and self.cell is not None and self.row is not None:
            lines = " ".join(self.cell).splitlines()
            self.row.append("\n".join(line.strip() for line in lines if line.strip()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.tables.append(self.row)
            self.row = self.cell = None

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        if self.hidden:
            return
        value = " ".join(data.split())
        if value:
            self.words.append(value)
            if self.cell is not None:
                self.cell.append(value)


MONTH = r"(?:Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|Oct\w*|Nov\w*|Dec\w*)\.?"
DATE_RANGE = rf"({MONTH})\s+(\d{{1,2}})\s*[-–—]\s*(?:({MONTH})\s+)?(\d{{1,2}}),?\s+(20\d{{2}})"


def dates(match):
    month, first, end_month, last, year = match.groups()

    def day(m, d):
        return datetime.strptime(f"{year} {m[:3]} {d}", "%Y %b %d").date()

    return day(month, first), day(end_month or month, last)


def nahb(source, html):
    for row in html.tables:
        if len(row) != 4 or not re.fullmatch(r"20\d\d", row[0]):
            continue
        match = re.fullmatch(DATE_RANGE, f"{row[1]} {row[0]}", re.I)
        city, sep, venue = row[3].rpartition(",")
        if match and sep:
            yield Listing(source.label, source.sector, *dates(match), city.strip(), venue.strip())


def structured(source, html):
    for script in html.scripts:
        try:
            root = json.loads(script)
        except ValueError:
            continue
        nodes = root if isinstance(root, list) else [root]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            nodes.extend(node.get("@graph", []) if isinstance(node.get("@graph"), list) else [])
            if node.get("@type") != "Event" or node.get("name") != source.label:
                continue
            withdrawn = node.get("eventStatus", "").rsplit("/", 1)[-1] not in {
                "",
                "EventScheduled",
                "EventRescheduled",
            } or node.get("eventAttendanceMode", "").endswith("OnlineEventAttendanceMode")
            if withdrawn:
                # Keep a tombstone even if the organizer removed the physical location.
                start = date.fromisoformat(node["startDate"][:10])
                yield Listing(source.label, source.sector, start, start, "", withdrawn=True)
                continue
            loc = node.get("location")
            if not isinstance(loc, dict) or loc.get("@type") != "Place":
                continue
            addr = loc.get("address")
            if not isinstance(addr, dict) or not addr.get("addressLocality"):
                continue
            city = addr["addressLocality"]
            venue = loc.get("name", "")
            if (
                not venue
                and city.startswith("Las Vegas")
                and "Las Vegas Convention Center" in " ".join(html.words)
            ):
                venue = "Las Vegas Convention Center"
            yield Listing(
                source.label,
                source.sector,
                date.fromisoformat(node["startDate"][:10]),
                date.fromisoformat(node["endDate"][:10]),
                city,
                venue,
            )


def agc(source, html):
    years = []
    for row in html.tables:
        if row and row[0] == "Meeting":
            years = row[1:]
            continue
        if len(row) != len(years) + 1 or not re.search(r"conference|convention|symposium", row[0], re.I):
            continue
        for year, cell in zip(years, row[1:]):
            lines = cell.splitlines()
            for index, line in enumerate(lines[:-2]):
                match = re.fullmatch(DATE_RANGE, f"{line} {year}", re.I)
                if match:
                    venue, city = lines[index + 1 : index + 3]
                    season = lines[index - 1] if index else ""
                    name = (
                        f"{row[0]} ({season})" if season in {"Winter", "Summer", "Fall", "Spring"} else row[0]
                    )
                    yield Listing(name, source.sector, *dates(match), city, venue)


def banner(source, html):
    text = " ".join(html.words)
    # Scope dates to the organizer's venue banner to avoid hotel deadlines and old press releases.
    if source.key == "hd":
        place = re.search(r"\b(Mandalay Bay),\s*(Las Vegas)\s*[•|]?\s*" + DATE_RANGE, text, re.I)
        if place:
            match = re.search(DATE_RANGE, place[0], re.I)
            yield Listing(source.label, source.sector, *dates(match), place[2].title(), place[1].title())
    else:
        place = re.search(DATE_RANGE + r"\s*[•|]\s*(Javits Center),\s*(NYC|New York)\b", text, re.I)
        if place:
            match = re.search(DATE_RANGE, place[0], re.I)
            yield Listing(source.label, source.sector, *dates(match), "New York, NY", place[6])


def directory(source, html):
    for card in html.cards:
        name = (card.get("data-card-title") or "").strip()
        city = (card.get("data-card-location") or "").strip()
        when = (card.get("data-card-date") or "").strip()
        if not city or not re.search(
            r"conference|convention|expo|industry show|design (forum|match|NY)|\b(ICFF|EDspaces|BuildPoint)\b",
            name,
            re.I,
        ):
            continue
        match = re.fullmatch(DATE_RANGE, when, re.I)
        if match:
            start, end = dates(match)
        else:
            try:
                first, last = when.split(" - ")
                start, end = (datetime.strptime(d, "%b %d, %Y").date() for d in (first, last))
            except ValueError:
                continue
        sector = CONSTRUCTION if re.search(r"construct|build", name, re.I) else DESIGN
        yield Listing(name, sector, start, end, city)


def conference_venue(source, html):
    # The conference's hotel page pairs the show dates with its official venue, city and state.
    for when, place in zip(html.words, html.words[1:]):
        match = re.fullmatch(DATE_RANGE, when, re.I)
        parts = [part.strip() for part in place.rsplit(",", 2)]
        if match and len(parts) == 3 and all(parts) and re.fullmatch(r"[A-Z]{2}", parts[2]):
            venue, city, state = parts
            yield Listing(source.label, source.sector, *dates(match), f"{city}, {state}", venue)
            return


def markets(source, html):
    cities = {
        "High Point Market": "High Point, NC",
        "Las Vegas Market": "Las Vegas, NV",
        "Atlanta Market": "Atlanta, GA",
        "Casual Market Atlanta": "Atlanta, GA",
        "Dallas Market Center": "Dallas, TX",
        "Shoppe Object New York": "New York, NY",
        "Tupelo Furniture Market": "Tupelo, MS",
    }
    for index, name in enumerate(html.words):
        if name not in cities:
            continue
        for line in html.words[index + 1 : index + 9]:
            if line.startswith("(Pre-Market:"):
                continue
            season, sep, when = line.partition(":")
            match = re.fullmatch(DATE_RANGE, when.strip() if sep else line, re.I)
            if not match or (sep and season not in {"Spring", "Summer", "Fall", "Winter"}):
                break
            edition = f"{name} ({season})" if sep else name
            yield Listing(
                edition, DESIGN, *dates(match), cities[name], name if name == "Dallas Market Center" else ""
            )


def parse(source, text):
    html = CalendarHTML()
    html.feed(text)
    html.close()
    read = {
        "nahb": nahb,
        "agc": agc,
        "structured": structured,
        "banner": banner,
        "directory": directory,
        "conference_venue": conference_venue,
        "markets": markets,
    }[source.parser]
    records = [e.record(source) for e in read(source, html) if e.starts <= e.ends]
    if not records:
        raise ValueError("No dated in-person conventions recognized. Check the organizer page.")
    return records


def read_page(client, url, limit, *, robots=False):
    public_url(url)
    with client.stream("GET", url, headers={"User-Agent": AGENT}, follow_redirects=False) as response:
        if robots and response.status_code == 404:
            return ""
        if response.status_code != 200:
            raise ValueError(f"The source returned HTTP {response.status_code}.")
        data = bytearray()
        for chunk in response.iter_bytes(65536):
            if len(data) + len(chunk) > limit:
                raise ValueError("The source exceeded the download limit.")
            data.extend(chunk)
        return data.decode(response.encoding or "utf-8", errors="replace")


def fetch(client: httpx.Client, source):
    host = urlsplit(source.url).netloc
    rules = RobotFileParser()
    rules.parse(read_page(client, f"https://{host}/robots.txt", 512_000, robots=True).splitlines())
    rate = rules.request_rate(AGENT)
    delay = max(rules.crawl_delay(AGENT) or 0, rate.seconds / max(1, rate.requests) if rate else 0)
    if not rules.can_fetch(AGENT, source.url) or delay > 10:
        raise ValueError("The source’s robots policy restricts this scan.")
    if delay:
        time.sleep(delay)
    return parse(source, read_page(client, source.url, 2_000_000))
