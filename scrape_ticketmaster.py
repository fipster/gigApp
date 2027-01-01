"""
Scrapes upcoming shows for artists in artists.csv from the Ticketmaster
Discovery API and merges them into shows.json, preserving any
manually-edited fields on entries that already exist.

This script only fetches show data (band, date, city, venue, url, ...) —
it does not compute flight info. Run enrich_flights.py afterward to fill
in flightTLL/flightRIX/note for any shows missing them.

Requires a Ticketmaster Discovery API key: https://developer.ticketmaster.com
Put it in a .env file (gitignored) in this directory:

    TICKETMASTER_API_KEY=your-key-here

Each event carries a dates.status.code ("onsale", "offsale", "cancelled",
"postponed", "rescheduled", ...); cancelled/postponed events are skipped,
otherwise a cancelled show would get imported as if it were a real,
bookable date (found via a *CANCELLED* Crowbar @ Wrocław listing that
had made it into shows.json). This filter only applies going forward --
a re-scrape is what actually removes an already-imported cancelled show,
not this fix by itself.

Different acts can share a name (Tosca the duo and Tosca the opera), and
Ticketmaster sometimes attaches an event to the wrong one (Gaelic football's
"Down v Tyrone" to the band Down). So the act listed under Music is
preferred, and sports events are always skipped. Two music acts with the same
name can't be told apart here -- that's what wrong_matches.json is for.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import date, datetime, timezone

from dotenv import load_dotenv

import shows_common as common

load_dotenv()

# some artist names contain characters the default Windows console codepage can't print
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

API_KEY = os.environ.get("TICKETMASTER_API_KEY")
BASE_URL = "https://app.ticketmaster.com/discovery/v2"
ARTISTS_CSV = "artists.csv"
SOURCE_NAME = "Ticketmaster"
REQUEST_DELAY = 0.25  # ~4 req/sec, under the 5 req/sec limit
MAX_RATE_LIMIT_RETRIES = 3


def api_get(path, params, retries=MAX_RATE_LIMIT_RETRIES):
    params = dict(params, apikey=API_KEY)
    url = f"{BASE_URL}/{path}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            available = e.headers.get("Rate-Limit-Available")
            if retries <= 0 or available == "0":
                reset_ms = e.headers.get("Rate-Limit-Reset")
                reset_msg = ""
                if reset_ms:
                    reset_time = datetime.fromtimestamp(int(reset_ms) / 1000, timezone.utc)
                    reset_msg = f" Quota resets at {reset_time.isoformat()}."
                sys.exit(f"Ticketmaster daily quota exhausted.{reset_msg} Aborting rather than burning through every remaining artist with failed requests.")
            print(f"  rate limited, backing off 5s ({retries} retries left)", file=sys.stderr)
            time.sleep(5)
            return api_get(path, params, retries=retries - 1)
        print(f"  HTTP {e.code} on {path}: {e.read().decode('utf-8', 'ignore')[:200]}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  error on {path}: {e}", file=sys.stderr)
        return None


def segment(item):
    # Ticketmaster's top-level category of an act or event: "Music",
    # "Sports", "Arts & Theatre", ... ("" if it has none)
    classification = (item.get("classifications") or [{}])[0]
    return (classification.get("segment") or {}).get("name") or ""


def find_attraction_id(artist):
    """Returns (attraction_id_or_None, error_occurred). error_occurred
    distinguishes a real request failure from a genuine "no such attraction"
    result, so the caller can print a retry warning instead of treating the
    error as a clean "not found"."""
    data = api_get("attractions.json", {"keyword": artist, "size": 10})
    if data is None:
        return None, True
    attractions = (data.get("_embedded") or {}).get("attractions") or []
    same_name = [a for a in attractions if a.get("name", "").strip().lower() == artist.strip().lower()
                 and segment(a) != "Sports"]
    # sorted() is stable: Ticketmaster's own order decides within each group
    same_name.sort(key=lambda a: segment(a) != "Music")
    return (same_name[0]["id"] if same_name else None), False


def fetch_events(attraction_id):
    """Returns (events, error_occurred) -- events collected before an error
    (if any) are still returned, since a partial page is better than none,
    but error_occurred tells the caller not to treat this as a complete,
    cleanly-checked result."""
    events = []
    page = 0
    while True:
        data = api_get("events.json", {"attractionId": attraction_id, "size": 200, "page": page})
        if data is None:
            return events, True
        page_events = (data.get("_embedded") or {}).get("events") or []
        events.extend(page_events)
        total_pages = (data.get("page") or {}).get("totalPages", 1)
        page += 1
        if page >= total_pages:
            break
        time.sleep(REQUEST_DELAY)
    return events, False


def to_show(artist, event):
    # dates.status.code is "onsale"/"offsale"/"cancelled"/"postponed"/"rescheduled";
    # only a still-on-sale-or-not-yet-onsale date is a real, bookable show --
    # a cancelled/postponed/rescheduled one would otherwise show up as a
    # phantom show at its stale original date (found via a *CANCELLED*
    # Crowbar @ Wrocław listing, and confirmed rescheduled shows carry their
    # old date in this same field via scrape_songkick.py's equivalent fix).
    status_code = ((event.get("dates") or {}).get("status") or {}).get("code") or ""
    if status_code in ("cancelled", "postponed", "rescheduled") or segment(event) == "Sports":
        return None

    venues = (event.get("_embedded") or {}).get("venues") or [{}]
    venue = venues[0]
    country_code = ((venue.get("country") or {}).get("countryCode")) or ""
    if country_code not in common.ALLOWED_COUNTRIES:
        return None

    event_date = ((event.get("dates") or {}).get("start") or {}).get("localDate") or ""
    if not event_date or event_date < date.today().isoformat():
        return None

    attractions = (event.get("_embedded") or {}).get("attractions") or []
    is_festival = len(attractions) > 3 or "festival" in event.get("name", "").lower()

    city = venue.get("city", {}).get("name") or ""
    # a small number of Ticketmaster venues have no "name" in the API
    # response at all (confirmed live, e.g. Stockholm's Debaser Strand) --
    # fall back to the street address, then the city, rather than leaving
    # this blank
    venue_name = venue.get("name") or (venue.get("address") or {}).get("line1") or city

    return {
        "band": artist,
        "date": event_date,
        "city": city,
        "country": country_code,
        "venue": venue_name,
        "fest": "FESTIVAL" if is_festival else None,
        "source": SOURCE_NAME,
        "url": event.get("url") or "",
        # placeholders — run enrich_flights.py to fill these in properly
        "flightTLL": dict(common.NO_FLIGHT_INFO),
        "flightRIX": dict(common.NO_FLIGHT_INFO),
        "note": "",
    }


def main():
    if not API_KEY:
        sys.exit("Set the TICKETMASTER_API_KEY environment variable first.")

    artists = common.load_artists(ARTISTS_CSV)
    existing = common.load_shows()
    existing_by_key = {common.show_key(s): s for s in existing}
    merged = dict(existing_by_key)

    artist_status = common.load_artist_status()

    for i, artist in enumerate(artists, 1):
        attraction_id, id_error = find_attraction_id(artist)
        time.sleep(REQUEST_DELAY)
        if id_error:
            print(f"[{i}/{len(artists)}] {artist} — error, will retry next run", file=sys.stderr)
            continue

        new_count = 0
        if attraction_id:
            events, events_error = fetch_events(attraction_id)
            for event in events:
                show = to_show(artist, event)
                if show is None:
                    continue
                key = common.show_key(show)
                if key in existing_by_key:
                    continue
                if not common.confirm_inactive_artist_show(show, artist_status):
                    continue
                merged[key] = show
                new_count += 1
            time.sleep(REQUEST_DELAY)
            if events_error:
                print(f"[{i}/{len(artists)}] {artist} — {new_count} new show(s) (error mid-fetch, will retry next run)", file=sys.stderr)
                continue
            print(f"[{i}/{len(artists)}] {artist} — {new_count} new show(s)")
        else:
            print(f"[{i}/{len(artists)}] {artist} — not found")

    result = common.save_shows(list(merged.values()))

    print(f"\nDone. {len(result)} total shows ({len(result) - len(existing)} new).")


if __name__ == "__main__":
    main()
