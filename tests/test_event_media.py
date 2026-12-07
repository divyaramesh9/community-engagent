"""Offline checks for event pictures: choice order, safe serving, and scraper capture."""

from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import tempfile
import threading
import unittest

from lxml import html

import event_media
import scrape_events as scrape
from response_formatting import event_card

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
HTML = b"<html><body>not a picture</body></html>"


class Pictures(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        event_media.configure(self.root / "events.sqlite")
        self.addCleanup(event_media.configure, None)
        (self.root / "event_images").mkdir()

    def test_own_photo_beats_venue_and_logo(self):
        event = {"event_id": 7, "title": "Cleanup", "venue_name": "Prospect Park", "organizer": "New York Cares"}
        (self.root / "event_images" / "7.jpg").write_bytes(JPEG)
        self.assertEqual(event_media.event_image(event)["url"], "/media/events/7.jpg")

    def test_venue_photo_then_logo_then_nothing(self):
        park = {"event_id": 1, "title": "Cleanup", "venue_name": "Prospect Park", "organizer": "New York Cares"}
        self.assertEqual(event_media.event_image(park)["kind"], "place")
        self.assertTrue(event_media.event_image(park)["credit"])
        hosted = {"event_id": 2, "title": "Shift", "organizer": "New York Cares"}
        self.assertEqual(event_media.event_image(hosted)["kind"], "logo")
        by_domain = {"event_id": 3, "title": "Meeting", "source_urls": ["https://www.ridersalliance.org/events/x"]}
        self.assertEqual(event_media.event_image(by_domain)["url"], "/media/logos/riders-alliance.png")
        self.assertIsNone(event_media.event_image({"event_id": 4, "title": "Potluck", "organizer": "Mutual Aid Hub"}))

    def test_online_events_get_no_venue_photo(self):
        online = {"event_id": 5, "title": "Central Park history talk", "attendance_mode": "online"}
        self.assertIsNone(event_media.event_image(online))

    def test_cards_carry_the_picture(self):
        card = event_card({"event_id": 1, "title": "Cleanup", "venue_name": "Forest Park", "source_urls": []})
        self.assertEqual(card["image"]["url"], "/media/places/forest-park.jpg")

    def test_media_paths_are_confined(self):
        (self.root / "event_images" / "9.jpg").write_bytes(JPEG)
        self.assertEqual(event_media.media_file("/media/events/9.jpg")[1], "image/jpeg")
        for path in ("/media/../server.py", "/media/events/../../x.jpg", "/media/other/a.jpg",
                     "/media/events/9.svg", "/media/places/prospect-park.exe", "/media/places/missing.jpg"):
            self.assertIsNone(event_media.media_file(path), path)


class ScraperCapture(unittest.TestCase):
    def test_listing_images_are_found(self):
        card = html.fromstring('<div><img src="/s/logo.png"><img data-src="//cdn.example/p/photo.jpg"></div>')
        self.assertEqual(scrape.image_in(card, "https://example.org/events"), "https://cdn.example/p/photo.jpg")
        self.assertEqual(scrape.structured_image({"image": [{"url": "https://x.org/a.jpg"}]}), "https://x.org/a.jpg")
        self.assertIsNone(scrape.structured_image({"image": "javascript:alert(1)"}))

    def test_only_real_images_are_saved(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = JPEG if self.path == "/photo" else HTML
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(Path(tmp) / "events.sqlite")
            self.addCleanup(db.close)
            saved = scrape.store_event_images(db, [(1, base + "/photo"), (2, base + "/page")])
            self.assertEqual(saved, 1)
            self.assertTrue((Path(tmp) / "event_images" / "1.jpg").is_file())
            self.assertFalse(any((Path(tmp) / "event_images").glob("2.*")))


if __name__ == "__main__":
    unittest.main()
