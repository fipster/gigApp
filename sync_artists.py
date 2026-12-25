"""
Adds new artists to artists.csv from YouTube Music playlists.

Usage:
  python sync_artists.py --dry-run   # print what would change, write nothing
  python sync_artists.py             # update artists.csv

The playlists come from YTMUSIC_PLAYLISTS (in .env locally, a repository
secret in GitHub Actions): links separated by spaces. Each playlist must be
set to Unlisted or Public, because this reads them without signing in.
That's deliberate -- the only way to reach a private list, Liked Songs
included, is with cookies that open the whole Google account. The links are
kept out of the repo because it's public, and out of the output because
GitHub Actions logs are too: a playlist is named by title, or by its
position in YTMUSIC_PLAYLISTS if it can't be read.

The sync only ever adds:
  - An artist not in artists.csv yet gets a new row, with the starting
    category/priority ytmusic_sources.json gives that playlist.
  - An artist already there keeps every hand-edited column (active, ignore,
    category, priority, attended, visited). The only thing touched is
    "playlist", which gains the playlist's name if it wasn't recorded yet.
  - Nothing is removed or deactivated when a song leaves a playlist: plenty
    of rows were added by hand or came from elsewhere, so "not in any
    playlist" doesn't mean "not wanted". To drop an artist for good, set
    ignore=TRUE -- deleting the row would just get it re-added.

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
import unicodedata

from dotenv import load_dotenv
from ytmusicapi import YTMusic

import shows_common as common

load_dotenv()

SOURCES_JSON = "ytmusic_sources.json"

COL_NAME, COL_PLAYLIST, COL_ACTIVE, COL_IGNORE, COL_CATEGORY, COL_PRIORITY = range(6)

# songs (ATV) and official music videos (OMV). On anything else the "artist"
# is just the uploading channel -- including deleted videos, which have no
# type at all. A song that's merely unavailable has no type either, but
# unlike those it still has its album.
ARTIST_VIDEO_TYPES = {"MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"}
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
    """Returns (artist names in list order without repeats, skipped channel videos)."""
    names, skipped = {}, []
    for track in tracks:
        artists = track.get("artists") or []
        name = (artists[0].get("name") or "").strip() if artists else ""
        if not name or name.lower() in NOT_ARTISTS:
            continue
        if track.get("videoType") not in ARTIST_VIDEO_TYPES and not track.get("album"):
            skipped.append(f"{name}: {track.get('title')}")
            continue
        names.setdefault(match_key(name), common.normalize_band(name))
    return list(names.values()), skipped


def playlist_id(link):
    # accepts any YouTube / YouTube Music link with a list= part, or a bare ID
    match = re.search(r"[?&]list=([\w-]+)", link) or re.fullmatch(r"([\w-]+)", link)
    return match.group(1) if match else None


def fetch_sources(yt, links, tags, show_skipped=False):
    """Returns ([(playlist title, tags, artist names)], [problems])."""
    sources, problems = [], []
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
        names, skipped = artists_from_tracks(tracks)
        print(f"{title}: {len(tracks)} songs, {len(names)} artists, {len(skipped)} channel uploads skipped")
        if show_skipped:
            for s in skipped:
                print(f"    skipped: {s}")
        if not tracks:
            problems.append(f"{title!r} came back empty")
        sources.append((title, tags.get(title, {}), names))

    # ytmusic_sources.json's order decides whose tags win, not the links' order
    order = list(tags)
    sources.sort(key=lambda s: order.index(s[0]) if s[0] in tags else len(order))
    return sources, problems


def merge(rows, sources):
    """Applies sources to artists.csv's data rows (header excluded) in place.
    Returns (added rows, [(row, label)] for labels added to existing rows)."""
    by_key = {}
    for row in rows:
        by_key.setdefault(match_key(row[COL_NAME]), row)
    width = max((len(r) for r in rows), default=COL_PRIORITY + 1)

    added, labelled = [], []
    for label, defaults, names in sources:
        for name in names:
            row = by_key.get(match_key(name))
            if row is None:
                row = [""] * width
                row[COL_NAME] = name
                row[COL_PLAYLIST] = label
                row[COL_CATEGORY] = defaults.get("category", "")
                row[COL_PRIORITY] = defaults.get("priority", "")
                by_key[match_key(name)] = row
                rows.append(row)
                added.append(row)
                continue
            labels = [x.strip() for x in row[COL_PLAYLIST].split(";") if x.strip()]
            if label not in labels:
                row[COL_PLAYLIST] = "; ".join(labels + [label])
                if not any(row is a for a in added):
                    labelled.append((row, label))

    rows.sort(key=lambda r: r[COL_NAME].lower())  # the order artists.csv is already in
    return added, labelled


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
        tags = {k: v for k, v in json.load(f).items() if not k.startswith("_")}

    sources, problems = fetch_sources(YTMusic(), links, tags, show_skipped=args.dry_run)
    header, rows = load_rows()
    added, labelled = merge(rows, sources)

    print(f"\n{len(added)} new artist(s):")
    for row in sorted(added, key=lambda r: r[COL_NAME].lower()):
        details = ", ".join(x for x in (row[COL_CATEGORY], row[COL_PRIORITY] and f"priority {row[COL_PRIORITY]}") if x)
        print(f"  {row[COL_NAME]}  [{row[COL_PLAYLIST]}]" + (f"  ({details})" if details else ""))
    print(f"{len({id(row) for row, _ in labelled})} existing artist(s) with a playlist name added.")

    if args.dry_run:
        print("\nDry run, nothing written.")
    elif added or labelled:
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
