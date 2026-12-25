"""
Scrapes upcoming shows for artists in artists.csv from Piletilevi
(piletilevi.ee, an Estonian ticket seller that also lists some events
abroad, e.g. in Lithuania) and merges them into shows.json.

Terms: Piletilevi has no public API that we know of. This reads only
public pages that its robots.txt allows, found through the sitemap it
publishes for crawlers, at low volume and for personal use. Note that its
website terms restrict reuse of the site's data; see them before extending
this. If Piletilevi objects, remove it from run_scrapers.py.

How it works: the sitemap has one URL per event (/piletid/<id>/<slug>) and
one per series (/series/<id>/<slug> -- a tour or repeated show, whose
individual dates are NOT in the sitemap but are linked from the series
page). Artist names are matched against the slugs locally, so only pages
that might be relevant are ever fetched: a run is a handful of requests,
not one per artist. Date, venue, city and country then come from the event
page's schema.org JSON-LD.

False positives: a slug match alone is weak ("Gray" matches "Dorian Gray",
"Chicago" matches "Chicago Blues Brothers", and there are many tribute
concerts). So a show is only saved if the artist's name is a complete part
of the event title ("FONTAINES D.C. | Kalnų parkas" counts) and the title
doesn't mention a tribute. Everything else that matched is printed as a
"possible match" rather than saved or silently dropped -- a real show with
a title like "Artist live in Tallinn" ends up there, so skim those lines
after a run.

Known gaps:
  - Artists whose names contain non-Latin letters (e.g. Cyrillic) are
    skipped, since Piletilevi's transliteration into slugs isn't known.
  - An artist who only appears in an event's description (a festival
    line-up, a support act), not its title, isn't found. The same goes for
    a series whose title doesn't name the artist.

This script only fetches show data -- it does not compute flight info.
Run enrich_flights.py afterward to fill in flightTLL/flightRIX/note.
"""

import html
import json
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import date

import shows_common as common

# some artist names contain characters the default Windows console codepage can't print
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_URL = "https://www.piletilevi.ee"
SITEMAP_INDEX_URL = f"{BASE_URL}/sitemap/index.xml"
SOURCE_NAME = "Piletilevi"
REQUEST_DELAY = 1.0
# self-identifying rather than browser-spoofing, same as scrape_skene.py
REQUEST_HEADERS = {"User-Agent": "gigApp/1.0 (personal project)"}

LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
EVENT_LINK_RE = re.compile(r"/piletid/[A-Z0-9]+/[^\"'?#\s\\<>]+")
JSON_LD_RE = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.DOTALL)

# separators between the parts of an event title, e.g. "Artist | Venue",
# "Artist - Tour name", "Artist + Support". Deliberately not "&"/"and"/"ja",
# which are as likely to be inside one band's name as between two bands
TITLE_SEPARATOR_RE = re.compile(r"[|/:,+•]|\s[-–—]\s")
TRIBUTE_RE = re.compile(r"tribu(te|ut)|\bcover", re.IGNORECASE)


def fetch(url):
    request = urllib.request.Request(url, headers=REQUEST_HEADERS)
    with urllib.request.urlopen(request, timeout=30) as resp:
        return resp.read().decode("utf-8")


def slugify(text):
    """Lowercase ASCII words joined by hyphens, like Piletilevi's own URL
    slugs. Returns "" if any letter has no Latin base form: dropping those
    would leave a misleading fragment ("Юность-21" -> "21")."""
    text = text.translate(common._NON_DECOMPOSING_LETTERS)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    if any(c.isalnum() and not c.isascii() for c in text):
        return ""
    text = re.sub(r"['’`´]", "", text.lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def url_mentions(url, artist_slug):
    # whole words only: "gray" must not match "grayson"
    return f"-{artist_slug}-" in f"-{url.rsplit('/', 1)[-1]}-"


def title_names_artist(title, artist):
    """True if the artist is a complete part of the title, not just a word
    somewhere in it -- see "False positives" in the module docstring."""
    if TRIBUTE_RE.search(title):
        return False
    title = re.sub(r"\([^)]*\)", " ", title)  # "Artist (UK)"
    target = slugify(artist)
    # the whole title too, for artists with a separator in their own name
    return target in {slugify(part) for part in [title, *TITLE_SEPARATOR_RE.split(title)]}


def load_sitemap_urls():
    """Returns every event and series URL in the sitemap."""
    urls = []
    for sitemap in LOC_RE.findall(fetch(SITEMAP_INDEX_URL)):
        if re.search(r"/(EVENT|SERIES)_\d+\.xml$", sitemap):
            time.sleep(REQUEST_DELAY)
            urls.extend(LOC_RE.findall(fetch(sitemap)))
    return urls


def extract_events(page_html):
    """Returns the schema.org Event objects in a page's JSON-LD."""
    events = []
    for block in JSON_LD_RE.findall(page_html):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
        events.extend(n for n in nodes if isinstance(n, dict) and str(n.get("@type")).endswith("Event"))
    return events


def page_title(page_html):
    # series pages have no Event JSON-LD, so their name comes from <title>
    match = re.search(r"<title[^>]*>([^<]*)", page_html)
    return html.unescape(match.group(1)).strip().removesuffix(" - Piletilevi") if match else ""


def to_show(artist, event, url):
    # only a still-scheduled show is a real, bookable date -- same reasoning
    # as scrape_songkick.py
    if not (event.get("eventStatus") or "").endswith("EventScheduled"):
        return None

    event_date = (event.get("startDate") or "")[:10]
    if not event_date or event_date < date.today().isoformat():
        return None

    location = event.get("location") or {}
    address = location.get("address") or {}
    country_code = (address.get("addressCountry") or "").strip().upper()
    if country_code not in common.ALLOWED_COUNTRIES:
        return None

    city = (address.get("addressLocality") or "").strip()
    venue = (location.get("name") or "").strip()
    if city:
        venue = venue.removesuffix(f", {city}")  # "Alexela Kontserdimaja, Tallinn"

    return {
        "band": artist,
        "date": event_date,
        "city": city,
        "country": country_code,
        "venue": venue,
        "fest": "FESTIVAL" if "festival" in (event.get("name") or "").lower() else None,
        "source": SOURCE_NAME,
        "url": url,
        "flightTLL": dict(common.NO_FLIGHT_INFO),
        "flightRIX": dict(common.NO_FLIGHT_INFO),
        "note": "",
    }


def main():
    artists = common.load_artists()
    existing = common.load_shows()
    existing_by_key = {common.show_key(s): s for s in existing}
    merged = dict(existing_by_key)
    artist_status = common.load_artist_status()

    try:
        urls = load_sitemap_urls()
    except Exception as e:
        print(f"error fetching Piletilevi sitemap: {e}", file=sys.stderr)
        return
    if not urls:
        print("error: no events in Piletilevi's sitemap -- has its layout changed?", file=sys.stderr)
        return
    print(f"{len(urls)} events and series in the sitemap")

    pages = {}  # url -> html, or None if it failed; several artists can share a page

    def get_page(url):
        if url not in pages:
            time.sleep(REQUEST_DELAY)
            try:
                pages[url] = fetch(url)
            except Exception as e:
                print(f"  error fetching {url}: {e}", file=sys.stderr)
                pages[url] = None
        return pages[url]

    for i, artist in enumerate(artists, 1):
        artist_slug = slugify(artist)
        if not artist_slug:
            continue

        event_urls = {}  # used as an ordered set
        for url in urls:
            if not url_mentions(url, artist_slug):
                continue
            if "/series/" not in url:
                event_urls[url] = None
                continue
            series_html = get_page(url) or ""
            title = page_title(series_html)
            if title and not title_names_artist(title, artist):
                # one line and no further requests -- a theatre run can
                # have 20+ dates that all fail for the same reason
                print(f"  possible match, not saved: {artist} — series {title!r} — {url}")
                continue
            # series pages also link to unrelated events (e.g. gift cards)
            for path in EVENT_LINK_RE.findall(series_html):
                if url_mentions(path, artist_slug):
                    event_urls[BASE_URL + path] = None

        new_count = 0
        for url in event_urls:
            event_html = get_page(url)
            if event_html is None:
                continue
            events = extract_events(event_html)
            if not events:
                print(f"  no event data on {url}", file=sys.stderr)
            for event in events:
                show = to_show(artist, event, url)
                if show is None:
                    continue
                key = common.show_key(show)
                if key in existing_by_key:
                    continue
                title = event.get("name") or ""
                if not title_names_artist(title, artist):
                    print(f"  possible match, not saved: {artist} — {title!r}, {show['date']}, {show['city']} — {url}")
                    continue
                if not common.confirm_inactive_artist_show(show, artist_status):
                    continue
                merged[key] = show
                new_count += 1
        if event_urls:
            print(f"[{i}/{len(artists)}] {artist} — {new_count} new show(s)")

    result = common.save_shows(list(merged.values()))
    print(f"\nDone. {len(result)} total shows ({len(result) - len(existing)} new).")


if __name__ == "__main__":
    main()
