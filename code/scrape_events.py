"""Run: python3 -m pip install lxml python-dateutil && python3 scrape_events.py
Requires Python 3.11+ and curl. All dates/times represent NYC local time.
Refreshes published listings from the selected public calendars.
"""
import argparse
import concurrent.futures
import html as entities
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dateutil.parser import parse
from lxml import etree, html

from event_retrieval import event_mode, event_setting
from event_metadata import SCHEMA as ENRICHMENT_SCHEMA, enrich_catalog, fingerprint
import gemini_keys
from gemini_client import ADDRESS_PREFIX, DEFAULT_MODEL
from difflib import SequenceMatcher
import unicodedata


NY = ZoneInfo("America/New_York")
_source_dir = Path(__file__).resolve().parent
_REPO_ROOT = _source_dir.parent if _source_dir.name == "code" else _source_dir
DB = _REPO_ROOT / "data" / "events.sqlite"

def fetch(url, timeout=35):
    headers = ["-A", "Mozilla/5.0"] if urlsplit(url).hostname in {"nyc.legistar.com", "webapi.legistar.com"} else []
    response = subprocess.run(["curl", *headers, "-fsSL", "--max-time", str(timeout), url],
                              capture_output=True, check=True)
    return html.fromstring(response.stdout.decode("utf-8", errors="replace"))


def fetch_json(url, timeout=35):
    headers = ["-A", "Mozilla/5.0"] if urlsplit(url).hostname in {"nyc.legistar.com", "webapi.legistar.com"} else []
    response = subprocess.run(["curl", *headers, "-fsSL", "--max-time", str(timeout), url],
                              capture_output=True, check=True)
    return json.loads(response.stdout.decode("utf-8", errors="replace"))


def text_lines(node):
    pieces = []
    for element in node.iter():
        if element.text:
            pieces.append(element.text)
        if element.tag == "br":
            pieces.append("\n")
        if element is not node and element.tail:
            pieces.append(element.tail)
    return [" ".join(line.split()) for line in "".join(pieces).splitlines() if line.split()]


def text(node):
    return " ".join(text_lines(node))


def first(node, xpath):
    matches = node.xpath(xpath)
    return text(matches[0]) if matches else None


def cls(name):
    return f'.//*[contains(concat(" ",normalize-space(@class)," "), " {name} ")]'


def pages(url):
    seen = set()
    while url and url not in seen:
        seen.add(url)
        doc = fetch(url)
        yield doc
        links = doc.xpath('//a[@rel="next"]/@href | //li[contains(@class,"pager__item--next")]/a/@href')
        url = urljoin(url, links[0]) if links else None


def image_in(node, base):
    """The first real picture a listing shows (lazy-loaded or not), as an absolute URL."""
    if node is None:
        return None
    for src in node.xpath('.//img/@data-src | .//img/@data-image | .//img/@src'):
        url = urljoin(base, src.strip())
        if (urlsplit(url).scheme in {"http", "https"}
                and not re.search(r"\.svg(\?|$)|spacer|placeholder|blank\.gif|logo|icon", url, re.I)):
            return url
    return None


def structured_image(event):
    """schema.org Event.image, which may be a URL, a list of them, or an ImageObject."""
    image = event.get("image")
    if isinstance(image, list):
        image = image[0] if image else None
    if isinstance(image, dict):
        image = image.get("url")
    return image if isinstance(image, str) and image.startswith(("http://", "https://")) else None


def record(title, url, day, kind, **fields):
    return dict(title=title, source_url=url, start_date=parse(day).date().isoformat(),
                event_type=kind, **fields)


def clock(value):
    return parse(value).strftime("%H:%M") if value else None


def category(title, default):
    for pattern, kind in [(r"restoration|clean.?up|volunteer shift","volunteer_shift"),
                          (r"town hall","town_hall"), (r"hearing","hearing"),
                          (r"training|workshop|know your rights","workshop"),
                          (r"rally|protest|march for|kick ice","protest"),
                          (r"office hours","office_hours")]:
        if re.search(pattern,title,re.I):
            return kind
    return default


def card_fields(card, base):
    """Read labeled microdata and explicit registration links within this listing."""
    def prop(name):
        nodes = card.xpath('.//*[@itemprop=$name]', name=name)
        if len(nodes) == 1:
            node = nodes[0]
            return node.get("content") or node.get("href") or text(node) or None
        return None

    fields = {"street_address": prop("streetAddress")}
    venues = card.xpath('.//*[@itemprop="location"]//*[@itemprop="name"]')
    if len(venues) == 1:
        fields["venue_name"] = venues[0].get("content") or text(venues[0])
    urls = {urljoin(base, a.get("href")) for a in card.xpath('.//a[@href]')
            if normalize(text(a)) in {"register", "register here", "sign up", "rsvp", "registration"}}
    if len(urls) == 1:
        link = urls.pop()
        if urlsplit(link).scheme in {"http", "https"}:
            fields["registration_url"] = link
    return {key: value for key, value in fields.items() if value}


def squarespace(url, source, borough):
    doc = fetch(url)
    for card in doc.xpath(cls("eventlist-event--upcoming")):
        link = card.xpath(cls("eventlist-title-link"))[0]
        title = text(link)
        desc = first(card,cls("eventlist-description")) or first(card,cls("eventlist-excerpt"))
        if source == "Forest Park Trust" and not re.search(r"restoration|volunteer|stewardship|clean.?up",title,re.I):
            continue
        times = card.xpath('.//time[@datetime]')
        start = first(card,cls("event-time-localized-start"))
        end = first(card,cls("event-time-localized-end"))
        yield record(title,urljoin(url,link.get("href")),times[0].get("datetime"),
                     category(title,"community_event"), description=desc,organizer=source,
                     start_time=clock(start),end_time=clock(end),end_date=times[-1].get("datetime")[:10],
                     location_text=first(card,cls("eventlist-meta-address")),borough=borough,
                     image_url=image_in(card, url), **card_fields(card, url))


def meeting_id(url):
    match = re.search(r"[?&]ID=(\d+)(?:&|$)", url, re.I)
    return match[1] if match else None


def council_page(url, page=None):
    if page is None:
        page = fetch(url)
    for tr in page.xpath('//tr[td]'):
        links = tr.xpath('./td//a[contains(@id,"hypMeetingDetail") or contains(@href,"MeetingDetail.aspx")]')
        if not links:
            continue
        target = urljoin(url, links[0].get("href") or "")
        if urlsplit(target).hostname not in {"nyc.legistar.com", "legistar.council.nyc.gov"} or not meeting_id(target):
            continue
        cells = tr.xpath("./td")
        values = [text(c) for c in cells]
        day_index = next((i for i,v in enumerate(values) if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}",v)), None)
        if not day_index:
            continue
        name = values[day_index-1]
        # Legistar sometimes hides the iCalendar column between date and time.
        i = day_index+1
        if values[i].lower() in ("", "icalendar", "ical", "add to calendar") and len(values)>i+3:
            i += 1
        time = values[i]
        venue = (text_lines(cells[i+1]) or [""])[0] or None
        topic = values[i+2]
        t = re.search(r"\b\d{1,2}:\d{2}(?:\s*[AP]M)?",time,re.I)
        cancelled = re.search(r"\bcancell?ed\b", " ".join(values[:i+3]),re.I)
        yield record(name,target,values[day_index],"public_meeting",
                     description=topic or None, organizer=name, location_text=venue, venue_name=venue,
                     start_time=clock(t.group()) if t else None,
                     status="cancelled" if cancelled else ("scheduled" if t else "unconfirmed"))


def council(url, source, borough):
    errors = []
    for endpoint in dict.fromkeys([url,"https://nyc.legistar.com/Calendar.aspx",
                                   "https://legistar.council.nyc.gov/Calendar.aspx"]):
        try:
            rows = list(council_page(endpoint))
            if not rows:
                raise ValueError("no recognizable meeting rows")
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, etree.ParserError) as exc:
            errors.append(f"{endpoint} {exc}")
            continue
        yield from rows
        return
    # Independent public Legistar feed when both HTML hosts fail.
    day = datetime.now(NY).date().isoformat()
    endpoint = ("https://webapi.legistar.com/v1/nyc/events?"
                f"$filter=EventDate%20ge%20datetime%27{day}T00:00:00%27"
                "&$orderby=EventDate%20asc&$top=500")
    try:
        rows = []
        for item in fetch_json(endpoint):
            mid = int(item["EventId"])
            target = f"https://nyc.legistar.com/MeetingDetail.aspx?ID={mid}&GUID={item['EventGuid']}"
            name = item["EventBodyName"]
            time = item.get("EventTime") or ""
            status = " ".join(str(item.get(k) or "") for k in
                              ("EventAgendaStatusName","EventMinutesStatusName","EventTime","EventLocation"))
            t = re.search(r"\b\d{1,2}:\d{2}(?:\s*[AP]M)?",time,re.I)
            cancelled = re.search(r"\bcancell?ed\b",status,re.I)
            place = item.get("EventLocation") or ""
            venue = (text_lines(html.fragment_fromstring(place,create_parent="div")) or [None])[0]
            rows.append(record(name,target,item["EventDate"][:10],"public_meeting",
                               organizer=name, location_text=venue, venue_name=venue,
                               start_time=clock(t.group()) if t else None,
                               status="cancelled" if cancelled else ("scheduled" if t else "unconfirmed")))
        if not rows:
            raise ValueError("empty public feed")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, etree.ParserError) as exc:
        raise ValueError(f"Council feed failed ({exc}). Calendars: " + " | ".join(errors)) from exc
    yield from rows


def saved_council(path, url):
    rows = list(council_page(url, html.parse(str(path))))
    if not rows:
        raise ValueError("Saved calendar has no recognizable meeting rows")
    return rows


def structured_place(event, base):
    places = event.get("location") or []
    places = places if isinstance(places, list) else [places]
    physical = [p for p in places if isinstance(p, dict) and p.get("@type") != "VirtualLocation"]
    remote = any(isinstance(p, dict) and p.get("@type") == "VirtualLocation" for p in places)
    loc = physical[0] if len(physical) == 1 else {}
    addr = loc.get("address") or {}
    street = addr.get("streetAddress") if isinstance(addr, dict) else addr
    locality = addr.get("addressLocality") if isinstance(addr, dict) else None
    mode = str(event.get("eventAttendanceMode", "")).split("/")[-1]
    mode = {"OnlineEventAttendanceMode": "online", "OfflineEventAttendanceMode": "in_person",
            "MixedEventAttendanceMode": "hybrid"}.get(mode)
    offers = event.get("offers") or []
    offers = offers if isinstance(offers, list) else [offers]
    urls = {urljoin(base, o["url"]) for o in offers if isinstance(o, dict) and isinstance(o.get("url"), str)}
    registration = next(iter(urls)) if len(urls) == 1 else None
    if registration and urlsplit(registration).scheme not in {"https", "http"}:
        registration = None
    return dict(location_text=", ".join(filter(None, [loc.get("name"), street, locality])) or
                next((p for p in places if isinstance(p, str)), None),
                venue_name=loc.get("name"), street_address=street, registration_url=registration,
                attendance_mode=mode or ("hybrid" if remote and physical else "online" if remote else None))


def board(url, source, borough):
    doc = fetch(url)
    for script in doc.xpath('//script[@type="application/ld+json"]/text()'):
        entries = json.loads(script)
        if isinstance(entries, dict) and "@graph" in entries:
            entries = entries["@graph"]
        for e in entries if isinstance(entries,list) else [entries]:
            if not isinstance(e, dict) or e.get("@type") != "Event" or "office closed" in e["name"].lower():
                continue
            title = entities.unescape(e["name"])
            desc = entities.unescape(e.get("description") or "")
            published_status = (e.get("eventStatus") or "").lower()
            status = "scheduled"
            if "cancel" in (title.lower() + published_status):
                status = "cancelled"
            elif "postpon" in published_status:
                status = "unconfirmed"
            yield record(title,e["url"],e["startDate"],category(title,"public_meeting"),
                         organizer=source,borough=borough,description=text(html.fromstring(desc)) if desc.strip() else None,
                         **structured_place(e, url),
                         start_time=e["startDate"][11:16] or None,end_time=(e.get("endDate") or "")[11:16] or None,
                         end_date=(e.get("endDate") or "")[:10] or None,
                         status=status, image_url=structured_image(e))


def hope_detail_fields(url):
    try:
        doc = fetch(url, timeout=10)
    except (OSError, subprocess.SubprocessError, etree.LxmlError, ValueError):
        return {}
    street = first(doc, './/span[contains(concat(" ",normalize-space(@class)," "), " address-line1 ")]')
    return {"street_address": street} if street else {}


def detail_fields_by_url(urls, loader, workers=4):
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(unique))) as pool:
        return dict(zip(unique, pool.map(loader, unique)))


def hope(url, source, borough):
    pending = []
    for doc in pages(url):
        for card in doc.xpath(cls("views-row")):
            links = card.xpath('.//h3//a')
            if not links or not first(card,cls("date")):
                continue
            link = links[0]
            day = first(card,cls("date")).strip(" |")
            hours = (first(card,cls("time")) or "").split(" - ")
            place = first(card,cls("field--name-field-areas")+"//a")
            detail_url = urljoin(url,link.get("href"))
            row = record(text(link),detail_url,day,"volunteer_shift",
                         description=("Serving: " + ", ".join(text(a) for a in card.xpath(cls("field--name-field-populations")+"//a"))) if card.xpath(cls("field--name-field-populations")+"//a") else None,
                         key=link.get("href")+"|"+day+"|"+hours[0], organizer=first(card,cls("affiliate")),
                         start_time=clock(hours[0]), end_time=clock(hours[1]) if len(hours)>1 else None,
                         location_text=place,borough=place, image_url=image_in(card, url), **card_fields(card, url))
            pending.append((detail_url, row))
    details = detail_fields_by_url((url for url, _row in pending), hope_detail_fields)
    for detail_url, row in pending:
        for field, value in details.get(detail_url, {}).items():
            if value and not row.get(field):
                row[field] = value
        yield row


def cares_session_record(item, source_url=None):
    session_id = item.get("Id")
    if source_url is None:
        if not session_id:
            return None
        source_url = f"https://www.newyorkcares.org/project/{session_id}"
    title = item.get("Public_Session_Name__c") or item.get("Public_Project_Name__tl")
    day = item.get("Session_Start_Date__c")
    start = salesforce_time(item.get("Session_Start_Time__c"), item.get("Session_Start_Time_Formatted__c"))
    if not title or not day or not start:
        return None
    description = " ".join((item.get("Description__c") or "").split()) or None
    organizer = (item.get("CommunityPartnerName__tl") or item.get("Community_Partner_Name__c")
                 or item.get("Community_Partner_Name__tl"))
    return record(
        title, source_url, day, "volunteer_shift",
        organizer=organizer,
        start_time=start,
        end_time=salesforce_time(item.get("Session_End_Time__c"), item.get("Session_End_Time_Formatted__c")),
        end_date=item.get("Session_End_Date__c") or None,
        location_text=item.get("Borough__c"), borough=item.get("Borough__c"),
        venue_name=item.get("Location_Name__tl"),
        description=description,
        status="scheduled" if item.get("Status__c") == "Published" else "unconfirmed",
    )


def cares(url, source, borough):
    parts = urlsplit(url)
    match = re.search(r"/search/(\d+)", parts.path)
    if not match:
        raise ValueError("unsupported New York Cares search URL")
    first_page = int(match.group(1))
    endpoint = f"{parts.scheme}://{parts.netloc}/api/search"
    seen = set()

    def load_page(page):
        payload = fetch_json(f"{endpoint}/{page}", timeout=20)
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            return []
        rows = payload[0].get("data")
        return rows if isinstance(rows, list) else []

    page = first_page
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        while page <= first_page + 99:
            numbers = list(range(page, page + 8))
            batches = list(pool.map(load_page, numbers))
            exhausted = False
            for rows in batches:
                if not rows:
                    exhausted = True
                    break
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    row = cares_session_record(item)
                    if not row or row["source_url"] in seen:
                        continue
                    seen.add(row["source_url"])
                    yield row
            if exhausted:
                break
            page += len(numbers)


def library(url,source,borough):
    for card in fetch(url).xpath(cls("event-content")):
        link = card.xpath('./a')[0]
        stamp = re.search(r'-(\d{8})-(\d{4}[ap]m)',link.get("href"))
        if stamp:
            dt = datetime.strptime("".join(stamp.groups()),"%Y%m%d%I%M%p")
            yield record(text(link),urljoin(url,link.get("href")),dt.date().isoformat(),
                         category(text(link),"civic_engagement"),start_time=dt.strftime("%H:%M"),borough=borough,
                         description=first(card,'./p[last()]'),location_text=first(card,cls("location")),
                         image_url=image_in(card.getparent(), url), **card_fields(card, url))


def bronx(url,source,borough):
    urls = dict.fromkeys(fetch(url).xpath('//a[contains(@href,"/event/")]/@href'))
    for address in urls:
        doc = fetch(urljoin(url,address))
        fields = {}
        for row in doc.xpath('//tr[td[2]]'):
            cells = row.xpath('./td')
            fields[text(cells[0]).lower()] = text(cells[1])
        title = (first(doc,'//title') or '').removesuffix(' - Bronx River Alliance')
        if fields.get("date") and title and re.search(r"meeting|restoration|workshop|clean.?up|volunteer",title,re.I):
            yield record(title,urljoin(url,address),fields["date"],category(title,"community_meeting"),
                         organizer=source,borough=borough,location_text=fields.get("location"),
                         street_address=fields.get("address"), venue_name=fields.get("venue"),
                         description=next(iter(doc.xpath('//meta[@property="og:description"]/@content')),None),
                         start_time=clock(fields.get("start time")),end_time=clock(fields.get("end time")),
                         image_url=next(iter(doc.xpath('//meta[@property="og:image"]/@content')), None))


def senate(url,source,borough):
    for doc in pages(url):
        for link in doc.xpath(cls("c-event-name")+"//a"):
            card = link.xpath('ancestor::*[contains(@class,"content__item")][1]')[0]
            place = first(card,cls("c-location")) or ""
            venue = first(card,cls("c-event-location")) or ""
            if not re.search(r'brooklyn|bronx|queens|staten island|new york, *new york|forest hills|flushing|woodhaven|jamaica|astoria|manhattan',place,re.I):
                continue
            title = text(link)
            if not re.search(r'town hall|constituent|office hours|workshop|forum|hearing|volunteer|civic',title,re.I):
                continue
            day = urlsplit(link.get("href")).path.split("/")[-2]
            times = [text(t) for t in card.xpath('.//time')]
            yield record(title,urljoin(url,link.get("href")),day.replace("-"," "),category(title,"civic_engagement"),
                         organizer=first(card,cls("c-senator")),location_text=" ".join([venue,place]).strip(), venue_name=venue or None,
                         start_time=clock(times[0]) if times else None,end_time=clock(times[1]) if len(times)>1 else None)


SOURCES = [
    ("NYC Council","https://nyc.legistar.com/Calendar.aspx",council,None),
    ("Brooklyn CB17","https://cbbrooklyn.cityofnewyork.us/cb17/events/list/",board,"Brooklyn"),
    ("Manhattan CB4","https://cbmanhattan.cityofnewyork.us/cb4/events/list/",board,"Manhattan"),
    ("Hope for New York","https://volunteer.hfny.org/",hope,None),
    ("New York Cares","https://www.newyorkcares.org/api/search/1",cares,None),
    ("Brooklyn Public Library","https://www.bklynlibrary.org/event-series/civic-engagement",library,"Brooklyn"),
    ("Bronx River Alliance","https://bronxriver.org/visit-the-river/calendar",bronx,"Bronx"),
    ("Forest Park Trust","https://theforestparktrust.squarespace.com/events",squarespace,"Queens"),
    ("Hands Off NYC","https://www.handsoffnyc.com/calendar",squarespace,None),
    ("Riders Alliance","https://www.ridersalliance.org/events",squarespace,None),
    ("NYS Senate","https://www.nysenate.gov/events/month",senate,None),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    description TEXT,
    organizer TEXT,
    event_type TEXT,
    start_date TEXT NOT NULL,
    start_time TEXT,
    end_date TEXT,
    end_time TEXT,
    timezone TEXT NOT NULL DEFAULT 'America/New_York',
    status TEXT NOT NULL DEFAULT 'scheduled',
    attendance_mode TEXT,
    setting TEXT,
    location_text TEXT,
    venue_name TEXT,
    street_address TEXT,
    borough TEXT,
    registration_url TEXT
);

CREATE TABLE IF NOT EXISTS event_sources (
    source_name TEXT NOT NULL,
    source_occurrence_key TEXT NOT NULL,
    event_id INTEGER NOT NULL REFERENCES events(event_id),
    source_url TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    PRIMARY KEY (source_name, source_occurrence_key)
);

CREATE TABLE IF NOT EXISTS source_refresh_status (
    source_name TEXT PRIMARY KEY,
    last_run_id TEXT,
    last_attempt_at TEXT,
    last_attempt_success INTEGER NOT NULL DEFAULT 0,
    last_count INTEGER,
    last_success_at TEXT,
    last_success_run_id TEXT,
    last_failure_summary TEXT
);

CREATE INDEX IF NOT EXISTS events_by_date ON events(start_date, borough);
CREATE INDEX IF NOT EXISTS sources_by_event ON event_sources(event_id);
"""

# These calendars expose a distinct upcoming-events section. Only infer
# disappearance within the dates we actually observed on that calendar.
UPCOMING_CALENDARS = {"Forest Park Trust", "Hands Off NYC", "Riders Alliance", "New York Cares"}

BROAD_LOCATIONS = {
    "nyc", "new york", "new york city", "new york ny", "citywide",
    "brooklyn", "manhattan", "queens", "bronx", "the bronx",
    "staten island", "virtual", "online", "zoom", "tbd", "tba",
}


def normalize(value):
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join(re.findall(r"\w+", value))


def places(row):
    """Use a named venue, street address, or specific published location."""
    result = set()
    for field in ("street_address", "venue_name", "location_text"):
        value = normalize(row.get(field))
        if not value or value in BROAD_LOCATIONS:
            continue
        if value == normalize(row.get("borough")):
            continue
        # Free-text locations can be just a neighborhood. Require evidence
        # of a venue or address before using that field to merge events.
        if field == "location_text" and not re.search(
            r"\d|\b(park|library|center|centre|hall|school|church|plaza|"
            r"auditorium|museum|avenue|street|boulevard|room|campus)\b", value
        ):
            continue
        value = re.sub(r"\bstreet\b", "st", value)
        value = re.sub(r"\bavenue\b", "ave", value)
        value = re.sub(r"\bboulevard\b", "blvd", value)
        result.add(value)
    return result


def find_match(db, source, row):
    if not row.get("start_time") or not places(row):
        return None

    candidates = db.execute(
        """
        SELECT e.* FROM events AS e
        WHERE e.start_date = ? AND e.start_time = ?
          AND NOT EXISTS (
              SELECT 1 FROM event_sources AS s
              WHERE s.event_id = e.event_id AND s.source_name = ?
          )
        """,
        (row["start_date"], row["start_time"], source),
    )
    matches = []
    title = normalize(row["title"])
    for candidate in candidates:
        other = dict(candidate)
        if not places(row).intersection(places(other)):
            continue
        other_title = normalize(other["title"])
        # Protect similarly named committee districts, sessions, and shifts.
        if re.findall(r"\d+", title) != re.findall(r"\d+", other_title):
            continue
        if SequenceMatcher(None, title, other_title).ratio() >= 0.90:
            matches.append(other["event_id"])

    # Leave ambiguous matches separate.
    return matches[0] if len(matches) == 1 else None


def normalize_location_fields(row):
    """Pull a single published street address out of a combined location field."""
    row = dict(row)
    venue = re.sub(r"^event location:\s*", "", (row.get("venue_name") or "").strip(),
                   flags=re.IGNORECASE)
    if row.get("venue_name"):
        row["venue_name"] = venue or None

    location = re.sub(r"^event location:\s*", "", (row.get("location_text") or "").strip(),
                      flags=re.IGNORECASE)
    delimiter = r"[,;\n]|\s+[-–—]\s+"

    def address_parts(value):
        return [(value, None)] + [
            (value[separator.end():].strip(), separator.start())
            for separator in re.finditer(delimiter, value)
        ]

    addresses = {}
    for value in (venue, location):
        for part, _ in address_parts(value):
            if match := ADDRESS_PREFIX.match(part):
                address = match.group()
                if re.search(r"\b(?:or|and) \d", address, re.IGNORECASE):
                    return row
                addresses.setdefault(normalize(address), address)
    if len(addresses) != 1:
        return row
    address = next(iter(addresses.values()))
    existing = row.get("street_address")
    if existing and normalize(existing) != normalize(address):
        return row
    if not existing:
        row["street_address"] = address
    if ADDRESS_PREFIX.match(venue):
        if not location:
            row["location_text"] = row["venue_name"]
        row["venue_name"] = None  # Room and floor instructions remain in location_text.
    else:
        for part, separator in address_parts(venue):
            match = ADDRESS_PREFIX.match(part)
            if separator is not None and match and normalize(match.group()) == normalize(address):
                row["venue_name"] = venue[:separator].strip() or None
                break
    return row


def backfill_location_fields(db):
    """Normalize existing rows in place and preserve current enrichment labels."""
    rows = db.execute("""
        SELECT e.*, g.fingerprint AS cached_fingerprint
        FROM events e LEFT JOIN event_enrichment g USING (event_id)
        WHERE e.venue_name IS NOT NULL OR e.location_text IS NOT NULL
    """)
    columns = [column[0] for column in rows.description]
    for record in rows.fetchall():
        old = dict(zip(columns, record))
        new = normalize_location_fields(old)
        fields = ("venue_name", "street_address", "location_text")
        values = tuple(new.get(field) for field in fields)
        if values == tuple(old.get(field) for field in fields):
            continue
        db.execute("UPDATE events SET venue_name=?, street_address=?, location_text=? WHERE event_id=?",
                   (*values, old["event_id"]))
        if old["cached_fingerprint"] and old["cached_fingerprint"] == fingerprint(old):
            db.execute("UPDATE event_enrichment SET fingerprint=? WHERE event_id=?",
                       (fingerprint(new), old["event_id"]))


def sanitize_failure(error):
    """Short, single-line failure text suitable for operator status output."""
    text = " ".join(str(error).split())
    text = re.sub(r"(?i)(api[_-]?key|key|token|secret)=([^\s&]+)", r"\1=[redacted]", text)
    return text[:240] or error.__class__.__name__


def record_source_result(db, source, run_id, success, *, count=None, error=None, now=None):
    """Record one source attempt without erasing the previous success time.

    A successful empty scrape is still a success: count may be zero. Failed
    attempts update only attempt/failure fields and preserve last_success_at.
    """
    stamp = (now or datetime.now(NY)).isoformat(timespec="seconds")
    failure = None if success else sanitize_failure(error or "refresh failed")
    with db:
        db.execute(
            """
            INSERT INTO source_refresh_status
                (source_name, last_run_id, last_attempt_at, last_attempt_success,
                 last_count, last_success_at, last_success_run_id, last_failure_summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_name) DO UPDATE SET
                last_run_id = excluded.last_run_id,
                last_attempt_at = excluded.last_attempt_at,
                last_attempt_success = excluded.last_attempt_success,
                last_count = excluded.last_count,
                last_failure_summary = excluded.last_failure_summary,
                last_success_at = CASE WHEN excluded.last_attempt_success = 1
                    THEN excluded.last_attempt_at
                    ELSE source_refresh_status.last_success_at END,
                last_success_run_id = CASE WHEN excluded.last_attempt_success = 1
                    THEN excluded.last_success_run_id
                    ELSE source_refresh_status.last_success_run_id END
            """,
            (source, run_id, stamp, int(bool(success)), count,
             stamp if success else None, run_id if success else None, failure),
        )


class RefreshLock:
    """Small cross-process lock file for the catalog's refresh writer.

    On POSIX systems this uses an advisory flock on a stable lock-file inode,
    so a crashed process releases the lock automatically and the file does not
    need to be deleted. The exclusive-file fallback is only for platforms
    without flock.
    """

    def __init__(self, db_path, *, stale_after_seconds=6 * 3600):
        self.path = Path(str(db_path) + ".refresh.lock")
        self.stale_after_seconds = stale_after_seconds
        self.fd = None
        self.uses_flock = False

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_WRONLY)
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.uses_flock = True
            except (BlockingIOError, OSError):
                if self.fd is not None:
                    os.close(self.fd)
                    self.fd = None
                return False
        else:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = datetime.now().timestamp() - self.path.stat().st_mtime
                    if age <= self.stale_after_seconds:
                        return False
                    os.unlink(self.path)  # stale lock artifact, not catalog data
                    self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except (OSError, FileNotFoundError):
                    return False
        os.ftruncate(self.fd, 0)
        os.write(self.fd, f"pid={os.getpid()} started={datetime.now(NY).isoformat()}\n".encode())
        return True

    def release(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            if self.uses_flock:
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
            os.close(fd)
            if not self.uses_flock:
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass
            self.uses_flock = False


def catalog_freshness(db_path=DB, *, now=None):
    """Read-only operator view of source refresh freshness.

    Returns configured sources even when no run has been recorded. A source is
    stale when it has never succeeded or its latest success is over 24 hours old.
    """
    current = now or datetime.now(NY)
    path = Path(db_path)
    if not path.exists():
        return {"error": "catalog_missing", "catalog": str(path), "sources": [],
                "latest_run_partial_failure": False}
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True) as db:
            db.row_factory = sqlite3.Row
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_refresh_status'"
            ).fetchone()
            rows = {row["source_name"]: dict(row) for row in db.execute(
                "SELECT * FROM source_refresh_status")} if table else {}
    except sqlite3.Error as error:
        return {"error": "catalog_unavailable", "detail": sanitize_failure(error),
                "catalog": str(path), "sources": [], "latest_run_partial_failure": False}

    sources = []
    latest_attempt = None
    latest_run = None
    ordered_sources = [source for source, _url, _parser, _borough in SOURCES]
    ordered_sources += sorted(set(rows) - set(ordered_sources))
    for source in ordered_sources:
        row = rows.get(source) or {}
        success_at = row.get("last_success_at")
        stale = True
        if success_at:
            try:
                stale = (current - datetime.fromisoformat(success_at)).total_seconds() > 24 * 3600
            except (TypeError, ValueError):
                stale = True
        attempted_at = row.get("last_attempt_at")
        if attempted_at:
            try:
                parsed_attempt = datetime.fromisoformat(attempted_at)
                if latest_attempt is None or parsed_attempt > latest_attempt:
                    latest_attempt = parsed_attempt
                    latest_run = row.get("last_run_id")
            except (TypeError, ValueError):
                pass
        sources.append({
            "source": source,
            "last_attempt_at": attempted_at,
            "last_attempt_success": bool(row.get("last_attempt_success")) if row else False,
            "last_success_at": success_at,
            "last_count": row.get("last_count"),
            "stale_over_24h": stale,
            "failure": row.get("last_failure_summary"),
        })
    partial = bool(latest_run and any(
        row.get("last_run_id") == latest_run and not row.get("last_attempt_success")
        for row in rows.values()))
    return {"catalog": str(path), "generated_at": current.isoformat(timespec="seconds"),
            "sources": sources, "latest_run_id": latest_run,
            "latest_run_partial_failure": partial}


def prepare_database(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    if "setting" not in {r[1] for r in db.execute("PRAGMA table_info(events)")}:
        db.execute("ALTER TABLE events ADD COLUMN setting TEXT")
    columns = {r[1] for r in db.execute("PRAGMA table_info(event_sources)")}
    for name, definition in (
        ("active", "INTEGER NOT NULL DEFAULT 1"),
        ("reported_status", "TEXT NOT NULL DEFAULT 'scheduled'"),
        ("authoritative", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE event_sources ADD COLUMN {name} {definition}")
    db.executescript(ENRICHMENT_SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        event_columns = {r[1] for r in db.execute("PRAGMA table_info(events)")}
        for column in ("latitude", "longitude"):
            if column in event_columns:
                db.execute(f"ALTER TABLE events DROP COLUMN {column}")
        backfill_location_fields(db)

    db.execute("""
        CREATE VIEW IF NOT EXISTS upcoming_events AS
        SELECT * FROM events WHERE status = 'scheduled'
    """)
    db.commit()


def is_cancelled(row):
    return (
        row.get("status") == "cancelled"
        or bool(re.search(r"\bcancell?ed\b", row["title"], re.I))
    )


def salesforce_time(value, formatted=None):
    if isinstance(value, str) and re.match(r"\d{2}:\d{2}", value):
        return value[:5]
    return clock(formatted) if formatted else None


def new_york_cares_sessions(source_url):
    match = re.fullmatch(r"/project/([A-Za-z0-9]+)/?", urlsplit(source_url or "").path)
    if not match:
        return []
    endpoint = (
        "https://www.newyorkcares.org/api/session/retrieve/"
        f"{match.group(1)}?html=true&variant=detail"
    )
    doc = fetch(endpoint, timeout=10)
    scripts = doc.xpath('//script[@id="session-tl-data"]/text()')
    if not scripts:
        return []
    payload = json.loads(scripts[0].strip())
    if not isinstance(payload, list):
        return []
    rows = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        row = cares_session_record(item, source_url)
        if row:
            rows.append(row)
    return rows


def live_source_verifier():
    """Reload each relevant publisher calendar or project feed at most once per search."""
    sources = {name: (url, parser, borough) for name, url, parser, borough in SOURCES}
    listings = {}

    def verify(event, refs):
        event = dict(event)
        verified = set()
        for name, key, source_url in refs:
            if name not in sources:
                continue
            if name not in listings:
                if name == "New York Cares":
                    listings[name] = {}
                else:
                    url, parser, borough = sources[name]
                    try:
                        by_key = {}
                        for listing in parser(url, name, borough):
                            row = normalize_location_fields(listing)
                            listing_key = row.get("key", row["source_url"])
                            if name == "NYC Council":
                                listing_key = meeting_id(row["source_url"]) or listing_key
                            by_key.setdefault(listing_key, []).append(row)
                        listings[name] = by_key
                    except (OSError, subprocess.SubprocessError, etree.LxmlError, ValueError, IndexError, KeyError,
                            TypeError, AttributeError):
                        listings[name] = {}
            if name == "New York Cares" and key not in listings[name]:
                try:
                    listings[name][key] = [
                        normalize_location_fields(listing)
                        for listing in new_york_cares_sessions(source_url or key)
                    ]
                except (OSError, subprocess.SubprocessError, etree.LxmlError, ValueError, IndexError, KeyError,
                        TypeError, AttributeError):
                    listings[name][key] = []
            lookup_key = key
            if name == "NYC Council":
                lookup_key = meeting_id(source_url or key) or key
            for row in listings[name].get(lookup_key, ()):
                if row["start_date"] != event["start_date"]:
                    continue
                if is_cancelled(row) or row.get("status") == "unconfirmed":
                    return []
                changed_details = any(
                    row.get(field) and event.get(field)
                    and normalize(row[field]) != normalize(event[field])
                    for field in ("end_date", "end_time", "location_text", "venue_name", "street_address")
                )
                if (
                    row.get("status", "scheduled") == "scheduled"
                    and normalize(row["title"]) == normalize(event["title"])
                    and row.get("start_time") == event["start_time"]
                    and not changed_details
                ):
                    url = urlsplit(row["source_url"])
                    if url.scheme in {"http", "https"} and url.hostname and url.username is None:
                        verified.add(row["source_url"])
        return sorted(verified)

    return verify


VENUE_BOROUGHS = {
    "prospect park": "Brooklyn", "mccarren park": "Brooklyn",
    "forest park": "Queens", "flushing meadows corona park": "Queens",
    "van cortlandt park": "Bronx", "pelham bay park": "Bronx",
    "central park": "Manhattan", "bryant park": "Manhattan",
    "conference house park": "Staten Island",
}


def enrich(row, source=None):
    row = normalize_location_fields(row)
    row.setdefault("description", None)
    mode = event_mode(row)
    title = normalize(row["title"])
    local = normalize(row.get("location_text"))
    description = normalize(row["description"])
    if mode is None and source in {"New York Cares", "Hope for New York"}:
        remote_cues = r"\b(?:virtual|virtually|remote|online|zoom|webex|webinar|hybrid)\b"
        if source == "New York Cares":
            # Separate the three required virtual training sessions from the shift.
            description = re.split(r"\btraining is required for this program\b", description, maxsplit=1)[0]
        if not re.search(remote_cues, f"{title} {local} {description}"):
            mode = "in_person"
    setting = event_setting(dict(row, resolved_attendance_mode=mode))
    place = normalize(" ".join(filter(None, [row.get("venue_name"), row.get("location_text")])))
    outdoor_site = re.search(r"\b(?:park|beach|garden|trail|waterfront|greenway)\b", f"{place} {title}")
    outdoor_work = re.search(
        r"\b(?:clean\s?up|restoration|stewardship|(?:tree|bulb|native) planting|"
        r"trail (?:work|maintenance|repair)|garden (?:work\s?day|volunteer(?:ing)?))\b", title
    )
    garden_workday = re.search(r"\b(?:community )?garden work\s?day\b", title)
    indoors_or_planning = re.search(
        r"\b(?:planning|meeting|training|webinar|orientation|indoors?|visitor cent(?:er|re))\b",
        f"{title} {place}",
    )
    if setting is None and mode != "online":
        if source == "NYC Council" and re.search(r"\b(?:hearing rooms?|committee rooms?|council chambers|8th floor)\b", place):
            setting = "indoor"
        elif (not indoors_or_planning and not re.search(r"\bindoors?\b", description)
              and ((outdoor_site and outdoor_work) or garden_workday)):
            setting = "outdoor"
        if setting is not None and mode is None and (source in {"NYC Council", "Forest Park Trust"} and (place or outdoor_site)):
            mode = "in_person"
    row["attendance_mode"], row["setting"] = mode, setting
    names = ("Brooklyn", "Queens", "Bronx", "Manhattan", "Staten Island")
    borough_names = {b.lower(): b for b in names}
    declared = normalize(row.get("borough")).removeprefix("the ")
    row["borough"] = borough_names.get(declared)
    if not row["borough"] and source == "Hope for New York" and (declared or local.removeprefix("the ")) in {
        "uptown", "east side", "west side", "midtown", "harlem", "downtown",
    }:
        row["borough"] = "Manhattan"
    if not row["borough"] and source == "NYC Council" and re.search(r"\b(?:250 broadway|city hall(?! park))", place):
        row["borough"] = "Manhattan"
    # Match a locality component, so Brooklyn Avenue supplies no borough.
    locality_parts = re.split(r"[,;\n]", row.get("location_text") or "")
    localities = {re.sub(r" (?:ny|new york)(?: \d{5})?$", "", normalize(part)).removeprefix("the ")
                  for part in locality_parts}
    matches = localities & borough_names.keys()
    if not row["borough"] and len(matches) == 1:
        row["borough"] = borough_names[matches.pop()]
    venue_matches = {borough for venue, borough in VENUE_BOROUGHS.items()
                     if re.search(r"\b" + re.escape(venue) + r"\b", place)}
    if not row["borough"] and len(venue_matches) == 1:
        row["borough"] = venue_matches.pop()
    return row


EVENT_IMAGE_TYPES = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"), (b"RIFF", ".webp"))
EVENT_IMAGE_MAX_BYTES = 3 * 1024 * 1024


def event_image_dir(db):
    """Per-event photos live next to the catalog file, where the server looks for them."""
    row = db.execute("PRAGMA database_list").fetchone()
    return Path(row[2]).resolve().parent / "event_images" if row and row[2] else None


def download_event_image(folder, event_id, url):
    """Save one listing photo as <event_id>.<ext>; anything that is not a raster image is dropped."""
    if any((folder / f"{event_id}{suffix}").exists() for _magic, suffix in EVENT_IMAGE_TYPES):
        return False
    if urlsplit(url).scheme not in {"http", "https"}:
        return False
    request = Request(url, headers={"User-Agent": "community-engagent-media/1.0 (event card images)", "Accept": "image/*"})
    with urlopen(request, timeout=15) as response:
        data = response.read(EVENT_IMAGE_MAX_BYTES + 1)
    if len(data) > EVENT_IMAGE_MAX_BYTES:
        return False
    suffix = next((s for magic, s in EVENT_IMAGE_TYPES if data.startswith(magic)), None)
    if suffix == ".webp" and data[8:12] != b"WEBP":
        suffix = None
    if not suffix:
        return False
    partial = folder / f".{event_id}{suffix}.part"
    partial.write_bytes(data)
    partial.replace(folder / f"{event_id}{suffix}")
    return True


def store_event_images(db, images):
    """Download listing photos after the catalog commit, so a slow image never holds the write lock."""
    folder = event_image_dir(db)
    if folder is None or not images:
        return 0

    def one(pair):
        try:
            return download_event_image(folder, *pair)
        except (OSError, ValueError):
            return False

    folder.mkdir(exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        return sum(pool.map(one, images))


def save(db, source, records):
    now = datetime.now(NY)
    stamp = now.isoformat(timespec="seconds")
    seen = set()
    dates = []
    images = {}

    with db:
        db.execute("BEGIN IMMEDIATE")
        legacy_keys = {}
        if source == "NYC Council":
            for old_key, old_url in db.execute("SELECT source_occurrence_key,source_url FROM event_sources WHERE source_name=?", (source,)):
                mid = meeting_id(old_url)
                if mid:
                    legacy_keys[mid] = old_key
        for original in records:
            row = enrich(original, source)
            image = row.pop("image_url", None)
            url = row.pop("source_url")
            key = row.pop("key", url)
            if source == "NYC Council" and meeting_id(url):
                mid = meeting_id(url)
                key = legacy_keys.setdefault(mid, key)
            if key in seen:
                continue
            seen.add(key)
            dates.append(row["start_date"])

            existing = db.execute(
                """SELECT event_id FROM event_sources
                   WHERE source_name = ? AND source_occurrence_key = ?""",
                (source, key),
            ).fetchone()

            if existing:
                event_id = existing["event_id"]
            else:
                event_id = find_match(db, source, row)

            status = "cancelled" if is_cancelled(row) else row.get("status", "scheduled")
            row.pop("status", None)
            # The database computes the shared status from all source listings.
            if event_id is None:
                fields = list(row)
                placeholders = ", ".join("?" for _ in fields)
                cursor = db.execute(
                    f"INSERT INTO events ({', '.join(fields)}) VALUES ({placeholders})",
                    tuple(row.values()),
                )
                event_id = cursor.lastrowid
            elif existing:
                # Preserve details supplied by another listing when this
                # source doesn't publish that field.
                sole_source = not db.execute("SELECT 1 FROM event_sources WHERE event_id=? "
                                             "AND source_name<>?", (event_id, source)).fetchone()
                updates = {k: v for k, v in row.items() if v is not None or sole_source}
                if sole_source:
                    for field in ("venue_name", "location_text", "street_address", "registration_url"):
                        updates.setdefault(field, None)
                assignments = ", ".join(f"{field} = ?" for field in updates)
                db.execute(
                    f"UPDATE events SET {assignments} WHERE event_id = ?",
                    (*updates.values(), event_id),
                )
            else:
                # A second source can fill gaps in an already matched event.
                fields = list(row)
                assignments = ", ".join(
                    f"{field} = COALESCE({field}, ?)" for field in fields
                )
                db.execute(
                    f"UPDATE events SET {assignments} WHERE event_id = ?",
                    (*row.values(), event_id),
                )

            authoritative = (
                source in {"NYC Council", "Brooklyn CB17", "Manhattan CB4"}
                or normalize(source) == normalize(row.get("organizer"))
            )
            db.execute(
                """
                INSERT INTO event_sources
                    (source_name, source_occurrence_key, event_id, source_url,
                     last_checked_at, active, reported_status, authoritative)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(source_name, source_occurrence_key) DO UPDATE SET
                    source_url = excluded.source_url,
                    last_checked_at = excluded.last_checked_at,
                    active = 1,
                    reported_status = excluded.reported_status,
                    authoritative = excluded.authoritative
                """,
                (source, key, event_id, url, stamp, status, int(authoritative)),
            )
            if image:
                images.setdefault(event_id, image)

        if source in UPCOMING_CALENDARS and dates:
            # The last visible date may be a partial page. Only reconcile
            # strictly before it. An empty response establishes no coverage.
            previous = db.execute(
                """
                SELECT s.source_occurrence_key
                FROM event_sources AS s JOIN events AS e USING (event_id)
                WHERE s.source_name = ? AND s.active = 1
                  AND e.start_date >= ? AND e.start_date < ?
                """,
                (source, now.date().isoformat(), max(dates)),
            ).fetchall()
            db.executemany(
                """UPDATE event_sources SET active = 0
                   WHERE source_name = ? AND source_occurrence_key = ?""",
                [(source, r[0]) for r in previous if r[0] not in seen],
            )
    store_event_images(db, list(images.items()))
    return len(seen)


def update_statuses(db):
    now = datetime.now(NY)
    today = now.date().isoformat()
    local_time = now.strftime("%H:%M")
    with db:
        db.execute(
            """
            UPDATE events AS e SET status = CASE
                WHEN EXISTS (
                    SELECT 1 FROM event_sources s WHERE s.event_id = e.event_id
                    AND s.reported_status = 'cancelled' AND s.authoritative = 1
                ) THEN 'cancelled'
                WHEN EXISTS (
                    SELECT 1 FROM event_sources s WHERE s.event_id = e.event_id
                    AND s.active = 1 AND s.reported_status = 'cancelled'
                ) AND NOT EXISTS (
                    SELECT 1 FROM event_sources s WHERE s.event_id = e.event_id
                    AND s.active = 1 AND s.reported_status <> 'cancelled'
                ) THEN 'cancelled'
                WHEN COALESCE(e.end_date, e.start_date) < ?
                  OR (COALESCE(e.end_date, e.start_date) = ?
                      AND e.end_time IS NOT NULL AND e.end_time <= ?)
                    THEN 'past'
                WHEN NOT EXISTS (
                    SELECT 1 FROM event_sources s
                    WHERE s.event_id = e.event_id AND s.active = 1
                ) THEN 'withdrawn'
                WHEN EXISTS (
                    SELECT 1 FROM event_sources s WHERE s.event_id = e.event_id
                    AND s.active = 1 AND s.reported_status = 'scheduled'
                ) THEN 'scheduled'
                ELSE 'unconfirmed'
            END
            """,
            (today, today, local_time),
        )


def print_metadata_coverage(db):
    """Report missing fields for active, scheduled source occurrences."""
    print("Metadata missing among active, scheduled source occurrences")
    for row in db.execute("""
        SELECT source_name, COUNT(*) AS n, SUM(COALESCE(borough, '') = '') AS borough,
               SUM(COALESCE(attendance_mode, '') = '') AS attendance_mode,
               SUM(COALESCE(setting, '') = '') AS setting
        FROM event_sources JOIN events USING (event_id)
        WHERE active = 1 AND status = 'scheduled'
        GROUP BY source_name ORDER BY source_name
    """):
        counts = ", ".join(f"{field} {row[field]}/{row['n']} ({row[field]/row['n']:.1%})"
                           for field in ("borough", "attendance_mode", "setting"))
        print(f"{row['source_name']}: {counts}")

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB,
                        help="event catalog path (default: the app's durable data/events.sqlite)")
    parser.add_argument("--gemini-max-requests", type=int,
                        help="optional Gemini request cap per refresh, including retries (0 disables enrichment)")
    parser.add_argument("--gemini-model", default=DEFAULT_MODEL)
    parser.add_argument("--council-html", type=Path, help="Import only a locally saved Council calendar HTML file")
    parser.add_argument("--council-only", action="store_true", help="Fetch only the NYC Council calendar")
    parser.add_argument("--normalize-locations-only", action="store_true",
                        help="clean existing location fields without fetching listings or calling Gemini")
    args = parser.parse_args(argv)
    if ((args.gemini_max_requests is not None and args.gemini_max_requests < 0)
            or not re.fullmatch(r"[a-zA-Z0-9._-]+", args.gemini_model)):
        parser.error("use a nonnegative request limit and a bare Gemini model name")
    db_path = args.db
    if args.normalize_locations_only and not db_path.is_file():
        parser.error(f"event catalog not found: {db_path}")

    lock = RefreshLock(db_path)
    if not lock.acquire():
        print(f"refresh already in progress for {db_path}; not starting an overlapping job",
              file=sys.stderr)
        return 2

    has_gemini_keys = bool(gemini_keys.discover_keys())
    run_id = uuid.uuid4().hex
    failures = 0
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path, timeout=30) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            prepare_database(db)
            if args.normalize_locations_only:
                print(f"Normalized location fields in {db_path}")
                return 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                jobs = {
                    source: (pool.submit(saved_council, args.council_html, url) if args.council_html
                             else pool.submit(list, parser(url, source, borough)))
                    for source, url, parser, borough in SOURCES
                    if not (args.council_only or args.council_html) or source == "NYC Council"
                }
                # Fetch concurrently but import in a consistent source order.
                # A source can commit partial success even when another fails.
                for source, job in jobs.items():
                    try:
                        count = save(db, source, job.result())
                        record_source_result(db, source, run_id, True, count=count)
                        print(f"{source}: {count} listings checked", flush=True)
                    except Exception as exc:
                        failures += 1
                        try:
                            record_source_result(db, source, run_id, False, error=exc)
                        except sqlite3.Error:
                            pass
                        print(f"{source}: refresh failed: {sanitize_failure(exc)}", file=sys.stderr)
            update_statuses(db)
            if has_gemini_keys and args.gemini_max_requests != 0:
                # key=None: enrich_catalog draws from the shared Gemini key
                # pool (gemini_keys.default_pool()), so --gemini-max-requests
                # stays one TOTAL request budget across however many keys
                # are configured, with rotation on 429/invalid-key handled
                # transparently underneath.
                requests, enriched = enrich_catalog(db, None, args.gemini_model, args.gemini_max_requests, jobs)
                print(f"Gemini enrichment: {enriched} listings processed in {requests} requests")
            for row in db.execute(
                "SELECT status, COUNT(*) AS n FROM events GROUP BY status ORDER BY status"
            ):
                print(f"{row['status']}: {row['n']}")
            print_metadata_coverage(db)
        print(db_path)
        return int(bool(failures))
    except sqlite3.Error as exc:
        print(f"catalog refresh unavailable: {sanitize_failure(exc)}", file=sys.stderr)
        return 2
    finally:
        lock.release()


if __name__ == "__main__":
    # Load .env (if present) before reading any Gemini-related env vars.
    # Deliberately NOT inside main(): tests call main() directly with
    # os.environ already patched and must never have a real .env file leak
    # real keys into them. load_env_file() never overrides already-set vars
    # and only returns variable NAMES, never values.
    gemini_keys.load_env_file(_REPO_ROOT / ".env")
    sys.exit(main())
