"""Download the host logos and venue photos the app shows on event cards.

Run once (or again to refresh):  python code/fetch_media.py
Files land in code/static/media/, with a manifest.json that event_media.py
reads. Venue photos come from Wikimedia Commons and keep their author and
licence so the page can credit them. Nothing here runs at request time: the
server only ever serves the files saved by this script.
"""

import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin
from urllib.request import Request, urlopen

MEDIA = Path(__file__).resolve().parent / "static" / "media"
AGENT = "community-engagent-media/1.0 (event card images)"
MAX_BYTES = 3 * 1024 * 1024

# Venue key -> Wikipedia article. Keys are matched against event places in event_media.py.
PLACES = {
    "prospect-park": "Prospect_Park_(Brooklyn)",
    "forest-park": "Forest_Park_(Queens)",
    "bronx-river": "Bronx_River",
    "central-park": "Central_Park",
    "city-hall": "New_York_City_Hall",
    "brooklyn-central-library": "Central_Library_(Brooklyn_Public_Library)",
    "van-cortlandt-park": "Van_Cortlandt_Park",
    "flushing-meadows": "Flushing_Meadows–Corona_Park",
}

# Host key -> (display name, home page to find the logo on).
HOSTS = {
    "nyc-council": ("New York City Council", "https://council.nyc.gov/"),
    "manhattan-cb4": ("Manhattan Community Board 4", "https://cbmanhattan.cityofnewyork.us/cb4/"),
    "community-boards": ("NYC Community Boards", "https://cbmanhattan.cityofnewyork.us/cb4/"),
    "hope-for-new-york": ("Hope for New York", "https://www.hfny.org/"),
    "new-york-cares": ("New York Cares", "https://www.newyorkcares.org/"),
    "brooklyn-public-library": ("Brooklyn Public Library", "https://www.bklynlibrary.org/"),
    "bronx-river-alliance": ("Bronx River Alliance", "https://bronxriver.org/"),
    "forest-park-trust": ("Forest Park Trust", "https://www.forestparktrust.org/"),
    "hands-off-nyc": ("Hands Off NYC", "https://www.handsoffnyc.com/"),
    "riders-alliance": ("Riders Alliance", "https://www.ridersalliance.org/"),
    "nys-senate": ("New York State Senate", "https://www.nysenate.gov/"),
}

# Where a home page hides its logo from the generic search: an exact file, and the
# background it is designed for (white logos need a dark one).
EXACT_LOGOS = {
    "manhattan-cb4": ("https://cbmanhattan.cityofnewyork.us/cb4/wp-content/uploads/sites/10/2020/06/MCB4-Logo.svg", "#1f4e9c"),
    "nyc-council": ("https://council.nyc.gov/press/wp-content/uploads/sites/56/2020/04/nycc_press.jpg", "#1d1c57"),
    "community-boards": ("https://cbmanhattan.cityofnewyork.us/cb4/wp-content/themes/nyc-cb-manhattan/img/nyc-logo-white-clipped.svg", "#1f4e9c"),
    "riders-alliance": ("https://images.squarespace-cdn.com/content/v1/61033b9bd377817f5bcc6db9/1628808741865-P98DX65SO8CP3LR6YT3M/ridersalliance-primary-fullcolor-darkbackgrounds.png?format=750w", "#1c1b19"),
    "hands-off-nyc": (None, "#1c1b19"),
}

IMAGE_TYPES = {b"\x89PNG": ".png", b"\xff\xd8\xff": ".jpg", b"GIF8": ".gif", b"RIFF": ".webp"}


def get(url, accept="*/*"):
    time.sleep(1.2)  # be polite: Wikimedia rate-limits bursts
    request = Request(url, headers={"User-Agent": AGENT, "Accept": accept})
    with urlopen(request, timeout=30) as response:
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("file too large")
        return data, response.headers.get("Content-Type", "")


def image_suffix(data, content_type):
    """The file suffix for real image bytes, or None for anything else."""
    for magic, suffix in IMAGE_TYPES.items():
        if data.startswith(magic):
            return suffix
    head = data[:400].lstrip().lower()
    if "svg" in content_type or head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        # SVG is served as an <img>, where scripts never run, but strip them anyway.
        return ".svg" if b"<script" not in data.lower() else None
    return None


def plain(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html or "")).strip()


def fetch_place(key, article):
    summary, _ = get("https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(article), "application/json")
    summary = json.loads(summary)
    source = (summary.get("originalimage") or summary.get("thumbnail") or {}).get("source")
    if not source:
        raise ValueError("article has no lead image")
    # Lead images come as ".../commons/thumb/a/ab/<File>/<size>px-<File>?..." or ".../commons/a/ab/<File>".
    parts = source.split("?", 1)[0].split("/")
    file_name = unquote(parts[-2] if "thumb" in parts else parts[-1])
    # en.wikipedia's API answers for its own files and, through the shared repository, for Commons files.
    info, _ = get("https://en.wikipedia.org/w/api.php?action=query&format=json&prop=imageinfo"
                  "&iiprop=url|extmetadata&iiurlwidth=900&titles=File:" + quote(file_name), "application/json")
    page = next(iter(json.loads(info)["query"]["pages"].values()))
    meta = page["imageinfo"][0]
    ext = meta.get("extmetadata", {})
    data, content_type = get(meta.get("thumburl") or meta["url"], "image/*")
    suffix = image_suffix(data, content_type)
    if not suffix or suffix == ".svg":
        raise ValueError("not a photo")
    (MEDIA / "places").mkdir(parents=True, exist_ok=True)
    (MEDIA / "places" / (key + suffix)).write_bytes(data)
    author = plain(ext.get("Artist", {}).get("value")) or "Unknown author"
    licence = plain(ext.get("LicenseShortName", {}).get("value")) or "see source"
    return {"file": f"places/{key}{suffix}", "alt": summary.get("title", key.replace("-", " ")),
            "credit": f"Photo: {author[:60]}, {licence}", "credit_url": meta.get("descriptionurl")}


class IconFinder(HTMLParser):
    """Collect likely logo URLs from a home page, best candidates first."""

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower()
        if tag == "link" and "apple-touch-icon" in rel and a.get("href"):
            self.found.append((0, a["href"]))
        elif tag == "img" and "logo" in (a.get("src", "") + a.get("class", "") + a.get("alt", "") + a.get("id", "")).lower():
            src = a.get("src") or a.get("data-src")
            if src and not src.startswith("data:"):
                self.found.append((1, src))
        elif tag == "link" and "icon" in rel and a.get("href"):
            self.found.append((2, a["href"]))


def fetch_host(key, name, home):
    exact, background = EXACT_LOGOS.get(key, (None, None))
    if exact:
        candidates = [exact]
    else:
        html, _ = get(home, "text/html")
        finder = IconFinder()
        finder.feed(html.decode("utf-8", "replace"))
        candidates = [urljoin(home, href) for _, href in sorted(finder.found, key=lambda pair: pair[0])]
        candidates.append(urljoin(home, "/apple-touch-icon.png"))
    for url in candidates:
        try:
            data, content_type = get(url, "image/*")
        except Exception:
            continue
        suffix = image_suffix(data, content_type)
        if suffix and len(data) > 600:
            (MEDIA / "logos").mkdir(parents=True, exist_ok=True)
            (MEDIA / "logos" / (key + suffix)).write_bytes(data)
            entry = {"file": f"logos/{key}{suffix}", "alt": name + " logo", "source": url}
            if background:
                entry["background"] = background
            return entry
    raise ValueError("no usable logo found")


def main(only=None):
    manifest_path = MEDIA / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"places": {}, "logos": {}}
    for key, article in PLACES.items():
        if only and key not in only:
            continue
        try:
            manifest["places"][key] = fetch_place(key, article)
            print("place", key, "ok")
        except Exception as error:
            print("place", key, "failed:", error, file=sys.stderr)
    for key, (name, home) in HOSTS.items():
        if only and key not in only:
            continue
        try:
            manifest["logos"][key] = fetch_host(key, name, home)
            print("logo", key, "ok", manifest["logos"][key]["source"])
        except Exception as error:
            print("logo", key, "failed:", error, file=sys.stderr)
    MEDIA.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main(set(sys.argv[1:]) or None)
