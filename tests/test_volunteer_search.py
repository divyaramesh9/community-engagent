import sys, unittest, tempfile, sqlite3
from pathlib import Path
from datetime import date
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"code"))
import scrape_events as scrape
from event_retrieval import EventFilters, search_events, broad_volunteer_query
from hybrid_event_ranker import HybridRanker

class VolunteerSearch(unittest.TestCase):
    def test_specific_topics_keep_semantic_ranking(self):
        for q in ["food pantry volunteering","park cleanups","volunteer with children","non-volunteer events",""]:
            self.assertFalse(broad_volunteer_query(q,EventFilters()))

    def test_category_filters_grouping_and_travel(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"events.sqlite"
            with sqlite3.connect(path) as db:
                db.row_factory=sqlite3.Row
                scrape.prepare_database(db)
                rows=[]
                for i,(title,borough,kind) in enumerate([
                    ("Pack bags","Brooklyn","volunteer_shift"),
                    ("Pack bags","Brooklyn","volunteer_shift"),
                    ("Meeting","Brooklyn","public_meeting"),
                    ("Sort donations","Queens","volunteer_shift"),
                    ("Deliver meals","Brooklyn","volunteer_shift")]):
                    rows.append(dict(title=title,borough=borough,event_type=kind,
                        start_date=f"2099-01-0{i+1}",start_time="12:00",
                        source_url=f"https://example.org/{i}"))
                scrape.save(db,"Fixture",rows)
            db.close()
            for query in ["volunteer events","volunteering","Volunteer opportunities in Brooklyn"]:
                result=search_events(query,EventFilters(boroughs=("Brooklyn",),max_travel_minutes=45),
                    db_path=path,today=date(2098,12,31),ranker=object.__new__(HybridRanker),
                    travel_time=lambda e:60 if e["title"]=="Deliver meals" else 20)
                self.assertEqual([e["title"] for e in result.events],["Pack bags"])
                self.assertEqual(result.events[0]["occurrence_count"],2)
