"""Regression checks for partial results and Council calendar host changes."""
import unittest
from threading import Event
from unittest.mock import patch

from tests import test_unit_checks
import scrape_events as scrape
from event_retrieval import EventFilters, search_events


class SearchVerification(unittest.TestCase):
    setUp = test_unit_checks.Regression.setUp
    add = test_unit_checks.Regression.add
    size = test_unit_checks.Regression.size

    def test_timeout_keeps_only_shifts_that_passed_travel_filter(self):
        self.add(title="First shift")
        self.add(title="Slow shift")
        release = Event()
        self.addCleanup(release.set)

        def travel(event):
            if event["title"] == "Slow shift":
                release.wait(3)
            return 20

        result = search_events(
            filters=EventFilters(max_travel_minutes=30),
            db_path=self.path, travel_time=travel, verification_budget=0.2,
        )
        self.assertTrue(result.verification_incomplete)
        self.assertEqual([row["title"] for row in result.events], ["First shift"])

    def test_council_verifies_old_links_against_new_host(self):
        old_url = "https://legistar.council.nyc.gov/MeetingDetail.aspx?ID=123"
        new_url = "https://nyc.legistar.com/MeetingDetail.aspx?ID=123"
        listing = scrape.record("Committee", new_url, self.day,
                                "public_meeting", start_time="12:00")
        source = ("NYC Council", "https://nyc.legistar.com/Calendar.aspx",
                  lambda *_: [listing], None)
        with patch.object(scrape, "SOURCES", [source]):
            urls = scrape.live_source_verifier()(
                listing, [("NYC Council", old_url, old_url)])
        self.assertEqual(urls, [new_url])
