"""
Shared utilities for source-specific scrapers (scrape_ticketmaster.py, and
any future scrape_<source>.py). Handles the parts every source needs the
same way: the region allowlist, show deduplication, and loading/saving
shows.json (with past-date pruning). Flight enrichment is handled
separately by enrich_flights.py — it's source-agnostic and doesn't belong
in any one scraper.
"""

import csv
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import date, datetime

SHOWS_JSON = "shows.json"
COUNTRIES_JSON = "countries.json"
ARTIST_STATUS_JSON = "artist_status.json"
ARTISTS_CSV = "artists.csv"
CITY_NAME_ALIASES_JSON = "city_name_aliases.json"
BAND_NAME_ALIASES_JSON = "band_name_aliases.json"
WRONG_MATCHES_JSON = "wrong_matches.json"

with open(COUNTRIES_JSON, encoding="utf-8") as f:
    ALLOWED_COUNTRIES = json.load(f).keys()

with open(CITY_NAME_ALIASES_JSON, encoding="utf-8") as f:
    _city_aliases_raw = json.load(f)
CITY_NAME_ALIASES = {k: v for k, v in _city_aliases_raw.items() if not k.startswith("_")}

with open(BAND_NAME_ALIASES_JSON, encoding="utf-8") as f:
    _band_aliases_raw = json.load(f)
BAND_NAME_ALIASES = {k: v for k, v in _band_aliases_raw.items() if not k.startswith("_")}

with open(WRONG_MATCHES_JSON, encoding="utf-8") as f:
    WRONG_MATCHES = {k: v for k, v in json.load(f).items() if not k.startswith("_")}

# placeholder flight info for scrapers that don't compute it themselves --
# enrich_flights.py fills in the real values afterward
NO_FLIGHT_INFO = {"direct": False, "seasonal": False, "duration_minutes": None}

# several source sites (Fienta, Songkick) block
# or degrade for the default "Python-urllib/x.y" User-Agent but work fine
# with any normal browser-style one -- shared so a future Chrome-version
# bump or fingerprinting change only needs editing here. Not used by every
# scraper: skene.info's own User-Agent is deliberately different (a
# self-identifying one, appropriate for that site, see scrape_skene.py),
# and Ticketmaster/MusicBrainz/Spotify each have their own auth-bearing or
# API-specific headers instead of this generic one.
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def load_artists(path=ARTISTS_CSV):
    # "active" (3rd column) marks an artist deliberately excluded (e.g. not
    # in the current source playlist); "ignore" (4th column) flags a band
    # confirmed inactive/disbanded (see check_artist_status.py). Either one
    # skips the row entirely so scrapers never even attempt it.
    with open(path, encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)  # header row: artist_name,playlist,active,ignore
        return [row[0].strip() for row in reader if row and row[0].strip()
                and (len(row) < 3 or row[2].strip().lower() != "false")
                and (len(row) < 4 or row[3].strip().lower() != "true")]


def country_name_to_code_map():
    # reverse lookup (English country name, lowercased -> ISO code) built
    # from the same countries.json the region allowlist comes from -- used
    # by sources whose own API/HTML gives a country name instead of a code
    # (scrape_bandsintown.py, scrape_songkick.py, the latter also adding
    # its own "uk" alias on top since Songkick uses that instead of the
    # ISO code "GB" or the full name)
    with open(COUNTRIES_JSON, encoding="utf-8") as f:
        countries_data = json.load(f)
    return {info["name"].lower(): code for code, info in countries_data.items()}


def load_artist_priorities(path=ARTISTS_CSV):
    # maps each artist to its priority tier (6th column of artists.csv --
    # see that file's header), so every show can be tagged with how much
    # attention its artist warrants, both for steering scrapers and for display
    with open(path, encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)  # header row
        return {row[0].strip(): row[5].strip() for row in reader if row and row[0].strip() and len(row) > 5}


def normalize_city(city):
    # maps a local/native-language city name to the canonical English name
    # (matching direct_flights.json's destination keys) via city_name_aliases.json,
    # so the same real show reported in different languages by different
    # sources doesn't dedupe as two different cities -- see that file's _comment.
    city = (city or "").strip()
    return CITY_NAME_ALIASES.get(city, city)


def normalize_band(band):
    # maps an old/alternate band name to the canonical one in artists.csv
    # (e.g. Thee Oh Sees -> Oh Sees) via band_name_aliases.json, so a source
    # reporting the old name doesn't dedupe as a different band -- see that
    # file's _comment.
    band = (band or "").strip()
    return BAND_NAME_ALIASES.get(band, band)


SOURCE_PRIORITY = {"Skene": 0, "Bandsintown": 1, "Ticketmaster": 2, "Songkick": 3, "Spotify": 4, "Piletilevi": 5}


def resolve_same_date_conflicts(shows):
    # a band can't play two real shows on the same date, so if sources
    # disagree (different city/venue for the same band+date), keep only
    # the highest-priority source's entry and drop the rest. An entry with
    # a city always beats one without, whatever the source: scrapers keep
    # shows with a blank city, and those must not displace a complete entry
    groups = defaultdict(list)
    for s in shows:
        groups[(normalize_band(s["band"]), s["date"])].append(s)

    resolved, dropped = [], []
    for group in groups.values():
        if len(group) == 1:
            resolved.append(group[0])
            continue
        group.sort(key=lambda s: (not normalize_city(s["city"]), SOURCE_PRIORITY.get(s.get("source"), 99)))
        resolved.append(group[0])
        dropped.append((group[0], group[1:]))

    return resolved, dropped


FESTIVAL_MERGE_WINDOW_DAYS = 5


def resolve_festival_duplicates(shows):
    # a festival appearance sometimes gets scraped twice: once as a
    # generic festival-name listing, once as the artist's specific day/
    # venue, with each source's date guess drifting by a few days. If a
    # band has two entries in the same city within a few days of each
    # other and at least one is flagged as a festival, they're almost
    # certainly the same real appearance -- merge them via union-find
    # (a cluster can have 3+ mutually-overlapping entries) and keep the
    # highest-priority source's entry. Note: when a cluster's entries
    # share the same source, SOURCE_PRIORITY doesn't differentiate and
    # the survivor is effectively "whichever sorted first" -- not a
    # deliberate choice, just the tiebreak's fallback behavior.
    #
    # Recall gap: `fest` is set inconsistently per-source (see
    # scrape_bandsintown.py/scrape_songkick.py/scrape_ticketmaster.py's
    # own festival-detection heuristics; Fienta never sets
    # it), so a genuine festival dupe with fest=None on both sides will
    # slip through this filter undetected -- same "manual review still
    # expected" caveat as the rest of this pipeline.
    by_group = defaultdict(list)
    for i, s in enumerate(shows):
        if not normalize_city(s["city"]):
            continue  # two unknown cities aren't evidence of the same city
        key = (normalize_band(s["band"]), _fold_city_for_matching(normalize_city(s["city"])), s["country"])
        by_group[key].append(i)

    parent = list(range(len(shows)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    for idxs in by_group.values():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                s1, s2 = shows[i], shows[j]
                gap = abs((date.fromisoformat(s1["date"]) - date.fromisoformat(s2["date"])).days)
                if gap <= FESTIVAL_MERGE_WINDOW_DAYS and (s1.get("fest") == "FESTIVAL" or s2.get("fest") == "FESTIVAL"):
                    union(i, j)

    clusters = defaultdict(list)
    for i in range(len(shows)):
        clusters[find(i)].append(shows[i])

    resolved, dropped = [], []
    for cluster in clusters.values():
        if len(cluster) == 1:
            resolved.append(cluster[0])
            continue
        cluster.sort(key=lambda s: SOURCE_PRIORITY.get(s.get("source"), 99))
        resolved.append(cluster[0])
        dropped.append((cluster[0], cluster[1:]))

    return resolved, dropped


# letters NFKD doesn't decompose into a base + combining mark (each is its
# own distinct codepoint), so they'd otherwise survive diacritic-stripping
# untouched and keep two spellings of the same city apart (e.g. Polish
# "Bielsko-Biała" vs "Bielsko-biala")
_NON_DECOMPOSING_LETTERS = str.maketrans({
    "ł": "l", "Ł": "L",
    "ø": "o", "Ø": "O",
    "đ": "d", "Đ": "D",
    "ß": "ss",
    "ı": "i",
})


def _fold_city_for_matching(city):
    # beyond the alias table (genuinely different words, e.g. "Wien" vs
    # "Vienna"), sources also disagree on formatting for the *same* word --
    # case ("Gdansk" vs "gdansk"), diacritics ("Gdańsk"), hyphen-vs-space
    # ("Stoke-On-Trent" vs "Stoke On Trent"), apostrophes ("St David's" vs
    # "St Davids"), and trailing parentheticals ("Alicante (Alacant)").
    # This folds all of that away for dedup-key comparison only -- the
    # stored/displayed city text (via normalize_city) is untouched, so
    # whichever source's spelling happens to win the merge is still shown
    # as-is, just no longer creates a duplicate entry.
    city = re.sub(r"\s*\([^)]*\)\s*$", "", city)
    city = city.translate(_NON_DECOMPOSING_LETTERS)
    city = unicodedata.normalize("NFKD", city)
    city = "".join(c for c in city if not unicodedata.combining(c))
    city = city.replace("'", "")
    city = re.sub(r"[-/]", " ", city)
    city = re.sub(r"\s+", " ", city).strip()
    return city.lower()


def show_key(show):
    # dedupe on band+date+city+country rather than venue name: different
    # sources sometimes describe the "venue" differently for the same real
    # event (e.g. Ticketmaster reports the physical venue, Bandsintown
    # reports the festival name), so matching on venue text misses
    # cross-source duplicates. A band playing two different venues in the
    # same city on the same day is rare enough to accept as a tradeoff.
    folded_city = _fold_city_for_matching(normalize_city(show["city"]))
    return (normalize_band(show["band"]), show["date"], folded_city, show["country"])


def load_shows(path=SHOWS_JSON):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return []


def is_wrong_match(show):
    # a show by a different act that shares its name with one in
    # artists.csv -- see wrong_matches.json's _comment
    rule = WRONG_MATCHES.get(normalize_band(show["band"]))
    if not rule:
        return False
    if "only_countries" in rule and show["country"] not in rule["only_countries"]:
        return True
    text = unicodedata.normalize("NFKD", f"{show.get('venue') or ''} {show.get('url') or ''}")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return any(t.casefold() in text for t in rule.get("not_text", []))


def save_shows(shows, path=SHOWS_JSON):
    today = date.today().isoformat()
    result = sorted((s for s in shows if s["date"] >= today and not is_wrong_match(s)), key=lambda s: (s["date"], s["band"]))
    for s in result:
        s["city"] = normalize_city(s["city"])
        s["band"] = normalize_band(s["band"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return result


def load_artist_status(path=ARTIST_STATUS_JSON):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def is_inactive(artist_status, artist):
    # unknown artists default to active (not skipped) -- only an explicit
    # active: false (from check_artist_status.py or a manual edit) skips them
    return artist_status.get(artist, {}).get("active", True) is False


def confirm_inactive_artist_show(show, artist_status):
    # a show turning up for an artist already confirmed inactive is unusual
    # enough to need a human's yes -- could be a real reunion, but is often
    # a mismatched or tribute-act listing (e.g. a deceased artist's "show"
    # that's actually a cover act or memorial concert); artists are no
    # longer skipped from searching just for being marked inactive (a
    # reunion would otherwise never be found), so this is the safety net
    # instead. Only runs for attended/manual scrape runs -- input() would
    # hang a scheduled/background one.
    if not is_inactive(artist_status, show["band"]):
        return True
    prompt = (f"    inactive artist {show['band']!r} has a listed show: "
              f"{show['date']} {show['city']} — {show['venue']} ({show['source']}). Keep it? [y/N] ")
    return input(prompt).strip().lower() == "y"


LOGS_DIR = "logs"


class _Tee:
    # duplicates every write to two streams at once -- used below to send
    # a run's output to both the console (so it's still visible live) and
    # a log file (so it survives after the terminal closes)
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        # flush immediately after every write, not just on an explicit
        # flush() call -- stdout is block-buffered (not line-buffered)
        # whenever it isn't attached to a terminal, e.g. piped into
        # GitHub Actions' log collector, which otherwise holds ordinary
        # print() output for a long time while unbuffered stderr writes
        # (errors) show up instantly, making a run look stuck/silent when
        # it's actually progressing normally
        for s in self._streams:
            s.write(data)
            s.flush()

    def flush(self):
        for s in self._streams:
            s.flush()


def tee_stdout_to_log(name, logs_dir=LOGS_DIR):
    """Call once near the top of a script's main() -- mirrors everything
    subsequently printed to stdout/stderr (by this script AND anything it
    imports/calls, since they all go through the same process-wide
    sys.stdout) into logs/<name>_<timestamp>.log as well as the console.
    Returns the opened log file's path. Gitignored -- these are run
    artifacts, not something to commit."""
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir, f"{name}_{datetime.now():%Y%m%d_%H%M%S}.log")
    log_file = open(log_path, "a", encoding="utf-8")
    sys.stdout = _Tee(sys.stdout, log_file)
    sys.stderr = _Tee(sys.stderr, log_file)
    print(f"logging this run to {log_path}")
    return log_path
