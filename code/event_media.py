"""Pick the picture shown on an event card.

Order of preference:
  1. the event's own photo, saved by the scraper next to the event database;
  2. a photo of a known venue (Wikimedia Commons, credited);
  3. the host organisation's logo;
  4. nothing, and the page draws its own illustration instead.

Only files already on disk are ever offered, so building a card never makes a
network request and a browser never contacts a third-party image host.
"""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

STATIC_MEDIA = Path(__file__).resolve().parent / "static" / "media"
IMAGE_SUFFIXES = (".jpg", ".png", ".webp", ".gif")

# Venue key -> phrases that identify it in an event's place or title.
PLACE_PHRASES = {
    "prospect-park": ("prospect park",),
    "forest-park": ("forest park",),
    "bronx-river": ("bronx river",),
    "central-park": ("central park",),
    "city-hall": ("city hall", "250 broadway"),
    "brooklyn-central-library": ("central library", "grand army plaza"),
    "van-cortlandt-park": ("van cortlandt",),
    "flushing-meadows": ("flushing meadows",),
}

# Host key -> (organiser name patterns, publisher domains).
HOSTS = {
    "nyc-council": (r"\b(nyc|new york city) council\b|\bcity council\b", ("council.nyc.gov", "legistar.council.nyc.gov")),
    "manhattan-cb4": (r"\bmanhattan (cb|community board) ?4\b", ()),
    "community-boards": (r"\bcb ?\d+\b|\bcommunity board\b", ("cityofnewyork.us",)),
    "hope-for-new-york": (r"\bhope for new york\b", ("hfny.org",)),
    "new-york-cares": (r"\bnew york cares\b", ("newyorkcares.org",)),
    "brooklyn-public-library": (r"\bbrooklyn public library\b|\bbpl\b", ("bklynlibrary.org",)),
    "bronx-river-alliance": (r"\bbronx river alliance\b", ("bronxriver.org",)),
    "forest-park-trust": (r"\bforest park trust\b", ("forestparktrust.org", "theforestparktrust.squarespace.com")),
    "hands-off-nyc": (r"\bhands off nyc\b", ("handsoffnyc.com",)),
    "riders-alliance": (r"\briders alliance\b", ("ridersalliance.org",)),
    "nys-senate": (r"\b(nys|new york state) senate\b", ("nysenate.gov",)),
}

_event_dir = None
_manifest = None


def configure(event_db_path):
    """Remember where the scraper keeps per-event photos (next to the event database)."""
    global _event_dir
    _event_dir = Path(event_db_path).resolve().parent / "event_images" if event_db_path else None


def event_image_dir():
    return _event_dir


def manifest():
    global _manifest
    if _manifest is None:
        try:
            _manifest = json.loads((STATIC_MEDIA / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _manifest = {}
        _manifest.setdefault("places", {})
        _manifest.setdefault("logos", {})
    return _manifest


def _own_photo(event):
    event_id = event.get("event_id")
    if _event_dir is None or not isinstance(event_id, int):
        return None
    for suffix in IMAGE_SUFFIXES:
        if (_event_dir / f"{event_id}{suffix}").is_file():
            return {"url": f"/media/events/{event_id}{suffix}", "kind": "photo",
                    "alt": f"Photo for {event.get('title') or 'this event'}"}
    return None


def _place(event):
    if (event.get("resolved_attendance_mode") or event.get("attendance_mode")) == "online":
        return None
    text = " ".join(str(event.get(name) or "") for name in (
        "venue_name", "location_text", "street_address", "display_location", "title")).casefold()
    for key, phrases in PLACE_PHRASES.items():
        entry = manifest()["places"].get(key)
        if entry and any(phrase in text for phrase in phrases):
            return {"url": "/media/" + entry["file"], "kind": "place", "alt": entry.get("alt") or key,
                    "credit": entry.get("credit"), "credit_url": entry.get("credit_url")}
    return None


def _domains(event):
    for url in event.get("source_urls") or []:
        host = urlsplit(str(url)).hostname or ""
        if host:
            yield host.casefold()


def _logo(event):
    organizer = str(event.get("organizer") or "").casefold()
    domains = list(_domains(event))
    for key, (pattern, hosts) in HOSTS.items():
        entry = manifest()["logos"].get(key)
        if not entry:
            continue
        if re.search(pattern, organizer) or any(d == h or d.endswith("." + h) for d in domains for h in hosts):
            return {"url": "/media/" + entry["file"], "kind": "logo", "alt": entry.get("alt") or key,
                    "background": entry.get("background")}
    return None


def event_image(event):
    """The best available picture for an event, or None to keep the drawing."""
    return _own_photo(event) or _place(event) or _logo(event)


MEDIA_PATH = re.compile(r"^/media/(places|logos|events)/([a-z0-9][a-z0-9-]{0,80})\.(jpg|png|webp|gif|svg)$")
CONTENT_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif", "svg": "image/svg+xml"}


def media_file(path):
    """Map a /media/... request path to (file, content type), or None if it is not one of ours."""
    match = MEDIA_PATH.match(path)
    if not match:
        return None
    folder, name, suffix = match.groups()
    if folder == "events":
        if _event_dir is None or suffix == "svg":
            return None
        file = _event_dir / f"{name}.{suffix}"
    else:
        file = STATIC_MEDIA / folder / f"{name}.{suffix}"
    return (file, CONTENT_TYPES[suffix]) if file.is_file() else None
