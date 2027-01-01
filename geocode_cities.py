"""
Looks up latitude/longitude for every unique (city, country) pair
currently in shows.json and writes them to city_coordinates.json, for
map-plotting. run_scrapers.py runs this last, so new cities get a place on
the map automatically; it can also be run on its own.

Each new city is printed with the place it was matched to. Worth a glance
after a run: two places can share a name (there are several Piltons in
England). To correct one, edit its entry in city_coordinates.json -- it's
never looked up again once it's there.

Uses OpenStreetMap's free Nominatim geocoding API
(https://nominatim.openstreetmap.org). No API key needed, but their
usage policy requires staying at/under 1 request/second and sending a
descriptive User-Agent identifying the application -- both handled
below (REQUEST_DELAY, USER_AGENT). Docs:
https://operations.osmfoundation.org/policies/nominatim/

City-level accuracy only (a city-center point, not the specific venue)
-- good enough for the intended map feature.

Incremental like check_artist_status.py: cities already present in
city_coordinates.json are skipped, so a rerun after a scrape only looks
up newly-appeared cities.

Known limitation: Nominatim's structured city= search only recognizes
official city-level places, so small villages/districts/hamlets (e.g.
"Wimborne Saint Giles", a small English village) often return nothing
even though they're real, findable places. When the structured search
comes up empty, this falls back to Nominatim's general free-text search
(q=), which is far more permissive and usually finds these -- at some
cost to precision (it can occasionally match the wrong same-named place
instead of the intended one). A result is only kept if one of the two
searches returns a match at all; a name-plus-country pair that returns
nothing from both is skipped and logged rather than guessed at, and
would need a manual entry in city_coordinates.json to override.

Also known: some "city" values are actually counties/regions/vague area
descriptors ("Cheshire", "Swiss Alps", "South West London") rather than
an actual single city -- likely a source reporting region-level location
instead of a specific city. No single coordinate is meaningfully correct
for these, so a persistent miss on both searches may just mean this
rather than a geocoding shortfall.
"""

import json
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

import shows_common as common

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

COORDINATES_JSON = "city_coordinates.json"
BASE_URL = "https://nominatim.openstreetmap.org/search"
REQUEST_DELAY = 1.1  # Nominatim's policy: stay at/under 1 req/sec

USER_AGENT = "gigApp/1.0 (personal project)"


def load_coordinates(path=COORDINATES_JSON):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_coordinates(coords, path=COORDINATES_JSON):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(coords, f, indent=2, ensure_ascii=False, sort_keys=True)
        f.write("\n")


def coord_key(city, country):
    return f"{city}|{country}"


def _search(params):
    url = f"{BASE_URL}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pick_settlement(city, results):
    """Chooses among Nominatim's results: its first one, unless that's a
    village or smaller and a town/city has the same name -- shows are far
    likelier to be in Vitrolles near Marseille than in the hamlet of
    Vitrolles in the Alps. Streets, parks, churches etc. never count, a
    country-level marker beats a point in the wrong town."""
    places = [r for r in results if r.get("class") == "place"
              or (r.get("class") == "boundary" and r.get("type") == "administrative")]
    if not places or places[0].get("addresstype") in ("city", "town"):
        return places[0] if places else None
    same_name = re.compile(re.escape(city) + r"\b", re.I)
    for r in places:
        if r.get("addresstype") in ("city", "town") and same_name.match(r.get("display_name", "")):
            return r
    return places[0]


def geocode(city, country_code):
    """Returns the matched place, or None if nothing fits. Network errors are
    left to the caller, they don't mean the city is unknown."""
    params = {"countrycodes": country_code.lower(), "format": "json", "limit": 10}
    place = pick_settlement(city, _search({"city": city, **params}))
    if not place:
        # structured search only recognizes official city-level places --
        # fall back to free-text search for villages/districts it misses
        time.sleep(REQUEST_DELAY)
        place = pick_settlement(city, _search({"q": city, **params}))
    return place


def main():
    shows = common.load_shows()
    unique_cities = sorted(set((s["city"], s["country"]) for s in shows if s["city"]))

    coords = load_coordinates()
    found_count = 0
    missing, failed = [], []

    for i, (city, country) in enumerate(unique_cities, 1):
        key = coord_key(city, country)
        if key in coords:
            continue

        print(f"[{i}/{len(unique_cities)}] {city}, {country}")
        try:
            place = geocode(city, country)
        except Exception as e:
            failed.append(key)
            print(f"  lookup failed: {e}", file=sys.stderr)
            time.sleep(REQUEST_DELAY)
            continue
        if place:
            coords[key] = {"lat": float(place["lat"]), "lon": float(place["lon"])}
            print(f"  -> {place.get('display_name', '')}")
            found_count += 1
        else:
            missing.append(key)
            print(f"  no match found", file=sys.stderr)
        time.sleep(REQUEST_DELAY)

    save_coordinates(coords)

    print(f"\nDone. {found_count} new cities geocoded, {len(coords)} total in {COORDINATES_JSON}.")
    if missing:
        print(f"{len(missing)} not found (need a manual entry): {', '.join(missing)}")
    if failed:
        print(f"{len(failed)} lookups failed (tried again next run): {', '.join(failed)}")


if __name__ == "__main__":
    main()
