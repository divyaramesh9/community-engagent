"""Regenerate code/subway_stations.json from the public MTA dataset.

    python3 make_subway_stations.py

Fetches the MTA subway-stations dataset published on data.ny.gov, collapses
station rows into complexes (one entry per complex with the union of its
daytime routes), and writes the compact JSON consumed by subway_stations.py.
This is a maintenance script; the checked-in JSON is what the demo uses.
"""

import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

DATASET = "https://data.ny.gov/resource/39hk-dx4f.json"
BOROUGHS = {"M": "Manhattan", "Q": "Queens", "Bk": "Brooklyn",
            "Bx": "Bronx", "SI": "Staten Island"}
OUT = Path(__file__).resolve().parent / "subway_stations.json"


def route_key(route):
    return (0, int(route)) if route.isdigit() else (1, route)


def fetch_complexes():
    query = urlencode({
        "$limit": 2000,
        "$select": "stop_name,daytime_routes,complex_id,station_id,borough",
    })
    with urlopen(f"{DATASET}?{query}", timeout=30) as response:
        rows = json.load(response)
    complexes = {}
    for row in rows:
        key = row.get("complex_id") or row["station_id"]
        entry = complexes.setdefault(
            key, {"name": row["stop_name"], "routes": set(),
                  "borough": row.get("borough", "")})
        entry["routes"].update((row.get("daytime_routes") or "").split())
    out = []
    for entry in complexes.values():
        out.append({
            "name": entry["name"],
            "routes": sorted(entry["routes"], key=route_key),
            "borough": BOROUGHS.get(entry["borough"], entry["borough"]),
        })
    out.sort(key=lambda station: station["name"])
    return out


def main():
    stations = fetch_complexes()
    lines = ["["]
    for index, station in enumerate(stations):
        comma = "," if index < len(stations) - 1 else ""
        lines.append("  " + json.dumps(station, separators=(", ", ": ")) + comma)
    lines.append("]")
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {len(stations)} station complexes to {OUT}")


if __name__ == "__main__":
    main()
