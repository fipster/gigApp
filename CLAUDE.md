# gigApp

A personal tour-date tracker: a static site (HTML/CSS/vanilla JS, no build
step) backed by `shows.json`, which a set of Python scrapers keep populated
with upcoming shows for the artists in `artists.csv`. Deployed via GitHub
Pages, so everything in the repo root is publicly fetchable -- there are no
secrets in tracked files (see **Setup** below for where the real ones live).

## Setup

Python dependencies (no `requirements.txt` yet -- install by hand):

```
pip install python-dotenv playwright ytmusicapi
playwright install chromium
```

`python-dotenv` is used by `scrape_ticketmaster.py`, `scrape_bandsintown.py`
and `sync_artists.py`; `ytmusicapi` by `sync_artists.py` only.
`playwright` (+ its Chromium binary) is used by `scrape_spotify.py`'s stage 2
only -- see that file's docstring for why a real browser engine is needed
there instead of a plain HTTP request.

Create a `.env` file in the repo root (gitignored) with:

```
TICKETMASTER_API_KEY=...   # https://developer.ticketmaster.com
APIFY_API_TOKEN=...        # https://apify.com -- runs the Bandsintown actor
YTMUSIC_PLAYLISTS=...      # Unlisted YouTube Music playlist links, separated by spaces
```

Everything else either needs no key (Fienta, Songkick, Skene,
Piletilevi, MusicBrainz -- all public/reverse-engineered endpoints,
see each script's own docstring) or derives its own credential internally
(Spotify's TOTP-based anonymous token, see `scrape_spotify.py`).

## Running things

**Full scrape pipeline**: `python run_scrapers.py` -- runs every free
source, then the paid one (`scrape_bandsintown.py`, costs real money per
run via Apify), then resolves cross-source duplicates, tags priority, fills
in flight info, and looks up map coordinates for new cities. This is the normal way to refresh `shows.json`; see
`run_scrapers.py`'s own docstring for the exact ordering rationale. Every
run's full console output is also saved to `logs/run_scrapers_<timestamp>.log`
(gitignored) via `shows_common.tee_stdout_to_log()`, so it's still
reviewable after the terminal closes.

**Artist list**: `python sync_artists.py` (`--dry-run` to preview) adds new
artists to `artists.csv` from the YouTube Music playlists linked in
`YTMUSIC_PLAYLISTS`, tagging them per `ytmusic_sources.json`. It also fills in
blank categories on existing rows, but never overwrites a value or removes a row.
New artists known only from collaborations, or dead/disbanded per MusicBrainz,
are added with `ignore=TRUE`. The biweekly
GitHub Actions job runs it right before the scrapers (with the links in a
repository secret of the same name) and commits `artists.csv` along with
`shows.json`; it isn't part of `run_scrapers.py`, so run it yourself before a
local scrape.

**A single source**: run any `scrape_<source>.py` directly. Useful for
testing one source or re-running just the paid one on its own.

**`check_artist_status.py`**: checks artists.csv against MusicBrainz for
disbanded/deceased status, independent of the scrape pipeline -- run it
occasionally, not on every scrape (it re-queries every artist each run, so
it's a ~15-20 minute pass, not a cheap one).

**`geocode_cities.py`**: adds coordinates for cities not yet in
`city_coordinates.json` (used by the map view). `run_scrapers.py` runs it last;
only needed by hand after running a single scraper. Fix a wrong match by
editing that file. **`geocode_countries.py`**: same for
`country_coordinates.json`, but standalone -- rerun it if a scrape adds a new
country.

**The frontend**: no build step. Serve the repo root and open `index.html`
-- e.g. `python -m http.server 8000` (matches the `gigapp-static` launch
config in `.claude/launch.json`).

**Validation**: `python check_data.py` checks `shows.json`/`artists.csv`
against the schema/vocabulary the rest of the project assumes (run it
after hand-editing `artists.csv` -- it catches exactly the kind of
cross-column mistake that's happened before). `python -m unittest
test_shows_common.py test_sync_artists.py test_geocode_cities.py` runs unit
tests for the dedup/matching logic in `shows_common.py`, the artist sync and
the city lookup. Neither makes network calls.

## Data model

**`artists.csv`** columns: `artist_name, playlist, active, ignore, category,
priority`.
- `active`/`ignore`: either one (in a scraper's `load_artists()`, now
  `shows_common.load_artists()`) skips the row entirely -- `active=false`
  for "not in the current source playlist," `ignore=true` for "confirmed
  disbanded/inactive" (see `check_artist_status.py`).
- `category`: `est`, `electro`, `punkish`, `räps` or blank. Comes from the
  artist's playlist via `ytmusic_sources.json`; the allowed values are
  `VALID_CATEGORIES` in `check_data.py`. Drives the category filter chips in
  `index.html`/`app.js`, which read it straight from `artists.csv` -- a new
  category also needs its own chip there.
- `priority`: `top` (highest, only ever set by hand), `2`, `est` (Estonian-scene
  artists), or blank.
  `top` and `2` are highlighted in the list and weekly views (`app.js`); only
  `top` has a filter chip.

**`shows.json`**: one flat array, each entry `{band, date, city, country,
venue, fest, source, url, flightTLL, flightRIX, note, priority}`. Deduped
across sources by `(band, date, city, country)` -- see
`shows_common.show_key()` and the two resolvers that run after all
scrapers finish (`resolve_same_date_conflicts`, `resolve_festival_duplicates`).

**`wrong_matches.json`**: blocks shows by a different act that shares its name
with one in `artists.csv` (e.g. only keep Vana's shows in Estonia). Applied in
`shows_common.save_shows()`, so for every source; the format is in the file's
`_comment`. Check it first when an artist gets implausible shows.

**Region allowlist**: `countries.json` tags every country with a `region`
(`europe`/`middle_east`/`africa`); `shows_common.ALLOWED_COUNTRIES` is just
that file's key set. Every scraper filters shows to this allowlist -- it's
the actual mechanism deciding "is this show close enough to be worth
flying to from TLL/RIX," not just a display filter.

## Where the good docs already are

Most of the genuinely tricky logic is documented in-place rather than
here -- read the module docstring before touching:
- `shows_common.py` -- dedup/conflict-resolution logic, the region
  allowlist, city/band name aliasing.
- `enrich_flights.py` -- flight-info derivation; `direct_flights.json`'s
  own `_generation_notes` block documents that data's sourcing and refresh
  process in detail.
- `scrape_spotify.py` -- by far the most fragile source (reverse-engineered
  auth, a Playwright-dependent second stage, a documented Developer Terms
  violation this project accepts knowingly); read this one in full before
  changing it.
- Each other `scrape_*.py`'s docstring documents that source's specific
  quirks (false-positive rates, country-resolution limitations, rate
  limits) -- several are known-noisy and expect a manual review pass after
  each run, not just a clean-looking show count.
