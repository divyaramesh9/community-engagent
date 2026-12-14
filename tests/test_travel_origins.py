import unittest
from unittest.mock import patch

import tools


class TravelOriginTests(unittest.TestCase):
    def test_provider_receives_normalized_waypoints(self):
        examples = {
            "42nd st stop on the 1 subway line": "Times Sq-42 St Subway Station, Manhattan, New York City",
            "near penn station": "Pennsylvania Station, Manhattan, New York City",
            "40th and 5th ave": "40th Street & 5th Avenue, New York City",
            "W 50th St and 9th Ave, Manhattan": "W 50th Street & 9th Avenue, Manhattan",
            "350 W 110th St": "350 W 110th St",
        }
        for place, expected in examples.items():
            with self.subTest(place=place), patch.object(tools, "maps_key", return_value="test"), patch.object(
                    tools, "request_json", return_value={"routes": [{"duration": "600s"}]}) as request:
                result = tools.get_travel_time(place, "City Hall, Manhattan", "public transit")
                self.assertEqual(result["duration_minutes"], 10)
                self.assertEqual(request.call_args.kwargs["body"]["origin"], {"address": expected})
