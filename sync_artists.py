"""
Adds new artists to artists.csv from YouTube Music playlists.

Usage:
  python sync_artists.py --dry-run   # print what would change, write nothing
  python sync_artists.py             # update artists.csv

The playlists come from YTMUSIC_PLAYLISTS (in .env locally, a repository
secret in GitHub Actions): links separated by spaces or line breaks. Anything
after a # in a link is ignored, so .env can note which playlist it is
("...?list=PL123#electro"). Each playlist must be set to Unlisted or Public,
because this reads them without signing in.
That's deliberate -- the only way to reach a private list, Liked Songs
included, is with cookies that open the whole Google account. The links are
kept out of the repo because it's public, and out of the output because
GitHub Actions logs are too: a playlist is named by title, or by its
position in YTMUSIC_PLAYLISTS if it can't be read.

The sync only ever adds:
  - An artist not in artists.csv yet gets a new row, with the starting
    category/priority ytmusic_sources.json gives that playlist.
  - An artist already there keeps everything filled in by hand. Its
    "playlist" column gains the playlist's name if it wasn't recorded yet,
    and a blank category is filled in from ytmusic_sources.json. Priority is
    only set on new rows: blank there can be a deliberate choice.
  - Nothing is removed or deactivated when a song leaves a playlist: plenty
    of rows were added by hand or came from elsewhere, so "not in any
    playlist" doesn't mean "not wanted". To drop an artist for good, set
    ignore=TRUE -- deleting the row would just get it re-added.

Two kinds of new artist are added with ignore=TRUE straight away, so no
scraper spends time or Apify money on them (set it back to blank to undo,
the sync won't touch it again):
  - Collaboration only: every song of theirs in the playlists is credited
    together with someone else.
  - Ended: MusicBrainz says they've died or split up. Looked up once, when
    the artist is first found. Small acts are often missing there, and those
    are added as normal.

Only each song's first credited artist counts, otherwise every "feat."
guest would become an artist to scrape. Videos uploaded by ordinary users
or by labels/radio stations are skipped (--dry-run lists them), because
their "artist" is really the uploading channel's name.

YouTube Music has no official API; this uses the unofficial ytmusicapi
package, so expect it to need a `pip install -U ytmusicapi` now and then.
"""

import argparse
import csv
import io
import json
import os
import re
import sys
import time
import unicodedata

from dotenv import load_dotenv
from ytmusicapi import YTMusic

import check_artist_status as musicbrainz
import shows_common as common
from check_data import VALID_CATEGORIES, VALID_PRIORITIES

load_dotenv()

SOURCES_JSON = "ytmusic_sources.json"

COL_NAME, COL_PLAYLIST, COL_ACTIVE, COL_IGNORE, COL_CATEGORY, COL_PRIORITY = range(6)

# priority "top" is only ever set by hand in artists.csv
PLAYLIST_PRIORITIES = VALID_PRIORITIES - {"top"}

# songs (ATV) and official music videos (OMV). On anything else the "artist"
# is just the uploading channel -- including deleted videos, which have no
# type at all. A song that's merely unavailable has no type either, but
# unlike those it still has its album.
ARTIST_VIDEO_TYPES = {"MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"}
INVISIBLE = " \t\u200b\u200e\u200f\ufeff"  # seen trailing on real YouTube artist names
NOT_ARTISTS = {"various artists"}


def match_key(name):
    # folds away spelling differences between YouTube Music and artists.csv
    # (case, diacritics, punctuation, "&" vs "and", leading "The") so they
    # don't create a second row for the same band. For comparison only --
    # the name written to artists.csv is never folded.
    name = common.normalize_band(name)
    text = name.translate(common._NON_DECOMPOSING_LETTERS)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = re.sub(r"^the\s+", "", text.casefold().replace("&", " and ").strip())
    # a name that's all punctuation ("!!!") would fold to nothing
    return re.sub(r"[\W_]+", "", text) or name.casefold()


def artists_from_tracks(tracks):
    """Returns (artist names in list order without repeats, skipped channel
    videos, match_keys of artists with at least one song of their own)."""
    names, skipped, solo = {}, [], set()
    for track in tracks:
        artists = track.get("artists") or []
        name = (artists[0].get("name") or "").strip(INVISIBLE) if artists else ""
        if not name or name.lower() in NOT_ARTISTS:
            continue
        if track.get("videoType") not in ARTIST_VIDEO_TYPES and not track.get("album"):
            skipped.append(f"{name}: {track.get('title')}")
            continue
        key = match_key(name)
        names.setdefault(key, common.normalize_band(name))
        if all(match_key(a.get("name") or "") in ("", key) for a in artists):
            solo.add(key)
    return list(names.values()), skipped, solo


def playlist_id(link):
    # accepts any YouTube / YouTube Music link with a list= part, or a bare ID
    match = re.search(r"[?&]list=([\w-]+)", link) or re.fullmatch(r"([\w-]+)", link)
    return match.group(1) if match else None


def fetch_sources(yt, links, tags, show_skipped=False):
    """Returns ([(playlist title, tags, artist names)], solo match_keys, [problems])."""
    sources, solo, problems = [], set(), []
    for i, link in enumerate(links, start=1):
        try:
            playlist = yt.get_playlist(playlist_id(link), limit=None)
            title, tracks = playlist["title"].strip(), playlist["tracks"]
        except Exception as e:
            # ytmusicapi raises a bare KeyError for a private/missing
            # playlist, with YouTube's whole response in its message --
            # hence only the type here
            problems.append(f"link {i} of {len(links)} couldn't be read ({type(e).__name__}). "
                            f"Is it a playlist link, and set to Unlisted or Public?")
            continue
        names, skipped, playlist_solo = artists_from_tracks(tracks)
        solo |= playlist_solo
        print(f"{title}: {len(tracks)} songs, {len(names)} artists, {len(skipped)} channel uploads skipped")
        if show_skipped:
            for s in skipped:
                print(f"    skipped: {s}")
        if not tracks:
            problems.append(f"{title!r} came back empty")
        sources.append((title, tags.get(title.casefold(), {}), names))

    # ytmusic_sources.json's order decides whose tags win, not the links' order
    order = list(tags)
    sources.sort(key=lambda s: order.index(s[0].casefold()) if s[0].casefold() in tags else len(order))
    return sources, solo, problems


def merge(rows, sources):
    """Applies sources to artists.csv's data rows (header excluded) in place.
    Returns (added rows, already existing rows that changed)."""
    by_key = {}
    for row in rows:
        by_key.setdefault(match_key(row[COL_NAME]), row)
    width = max((len(r) for r in rows), default=COL_PRIORITY + 1)

    added, updated = {}, {}  # keyed by id(row), a row can come up in several playlists
    for label, tags, names in sources:
        for name in names:
            row = by_key.get(match_key(name))
            if row is None:
                row = [name] + [""] * (width - 1)
                by_key[match_key(name)] = row
                rows.append(row)
                added[id(row)] = row
            before = list(row)

            labels = [x.strip() for x in row[COL_PLAYLIST].split(";") if x.strip()]
            if label.casefold() not in [x.casefold() for x in labels]:
                row[COL_PLAYLIST] = "; ".join(labels + [label])
            # only ever fill in blanks, so the first playlist with a value wins
            row[COL_CATEGORY] = row[COL_CATEGORY] or tags.get("category", "")
            if id(row) in added:
                row[COL_PRIORITY] = row[COL_PRIORITY] or tags.get("priority", "")
            elif row != before:
                updated[id(row)] = row

    rows.sort(key=lambda r: r[COL_NAME].lower())  # the order artists.csv is already in
    return list(added.values()), list(updated.values())


def has_ended(name, data):
    # stricter than check_artist_status.resolve_active(), which trusts the
    # top hit: with several artists of the same name, all have to have ended,
    # since nobody reviews this before the row is ignored
    same_name = [a for a in (data or {}).get("artists") or []
                 if a.get("score", 0) >= musicbrainz.MIN_SCORE and match_key(a.get("name") or "") == match_key(name)]
    return bool(same_name) and all((a.get("life-span") or {}).get("ended") for a in same_name)


def ignore_unwanted(added, solo):
    """Sets ignore=TRUE on new rows not worth searching for.
    Returns {artist name: reason}."""
    reasons = {}
    to_check = []
    for row in added:
        if match_key(row[COL_NAME]) in solo:
            to_check.append(row)
        else:
            reasons[row[COL_NAME]] = "only in collaborations"

    if to_check:
        print(f"\nLooking up {len(to_check)} new artist(s) on MusicBrainz...")
    for i, row in enumerate(to_check):
        if i:
            time.sleep(musicbrainz.REQUEST_DELAY)
        # a failed lookup returns None (after logging why) and counts as active
        if has_ended(row[COL_NAME], musicbrainz.search_artist(row[COL_NAME])):
            reasons[row[COL_NAME]] = "ended, says MusicBrainz"

    for row in added:
        if row[COL_NAME] in reasons:
            row[COL_IGNORE] = "TRUE"
    return reasons


def load_rows(path=common.ARTISTS_CSV):
    with open(path, encoding="utf-8", newline="") as f:
        header, *rows = csv.reader(f)
    return header, [r for r in rows if r and r[COL_NAME].strip()]


def save_rows(header, rows, path=common.ARTISTS_CSV):
    # built in memory first, so an error can't leave a half-written file
    out = io.StringIO(newline="")
    csv.writer(out).writerows([header, *rows])
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(out.getvalue())


def main():
    parser = argparse.ArgumentParser(description="Add new artists to artists.csv from YouTube Music playlists.")
    parser.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    links = os.environ.get("YTMUSIC_PLAYLISTS", "").split()
    if not links:
        sys.exit("Set the YTMUSIC_PLAYLISTS environment variable first (see the top of sync_artists.py).")
    with open(SOURCES_JSON, encoding="utf-8") as f:
        tags = {k.casefold(): v for k, v in json.load(f).items() if not k.startswith("_")}
    for name, tag in tags.items():
        if tag.get("category", "") not in VALID_CATEGORIES or tag.get("priority", "") not in PLAYLIST_PRIORITIES:
            sys.exit(f"{SOURCES_JSON}: {name!r} has a value that isn't allowed. Category: "
                     f"{sorted(VALID_CATEGORIES)}, priority: {sorted(PLAYLIST_PRIORITIES)}. artists.csv is unchanged.")

    sources, solo, problems = fetch_sources(YTMusic(), links, tags, show_skipped=args.dry_run)
    header, rows = load_rows()
    added, updated = merge(rows, sources)
    reasons = ignore_unwanted(added, solo)

    print(f"\n{len(added)} new artist(s), {len(reasons)} of them ignored:")
    for row in sorted(added, key=lambda r: r[COL_NAME].lower()):
        details = ", ".join(x for x in (row[COL_CATEGORY], row[COL_PRIORITY] and f"priority {row[COL_PRIORITY]}") if x)
        print(f"  {row[COL_NAME]}  [{row[COL_PLAYLIST]}]" + (f"  ({details})" if details else "")
              + (f"  IGNORED: {reasons[row[COL_NAME]]}" if row[COL_NAME] in reasons else ""))
    print(f"{len(updated)} existing artist(s) with a playlist name or category filled in.")

    if args.dry_run:
        print("\nDry run, nothing written.")
    elif added or updated:
        save_rows(header, rows)
        print(f"\nWrote {common.ARTISTS_CSV} ({len(rows)} artists).")
    else:
        print("\nNothing to change.")

    if problems:
        print(f"\n{len(problems)} problem(s):")
        for p in problems:
            print(f"  {p}")
        sys.exit(1)


if __name__ == "__main__":
    main()
