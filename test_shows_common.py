"""
Unit tests for shows_common.py's pure functions -- the most-reused logic
in the project (every scraper calls into these) and the kind of thing
that's already regressed silently once before: a comma inside a band
name once got truncated into the wrong artist name in shows.json, fixed
by hand after the fact (see git history, commit 0b3940c). No network
calls needed, so these run fast and belong in any future CI setup.

Run with: python -m unittest test_shows_common.py
"""

import contextlib
import io
import json
import unittest
from unittest import mock

import scrape_piletilevi
import scrape_skene
import scrape_ticketmaster
import shows_common as common


class FoldCityForMatchingTests(unittest.TestCase):
    """Pure text-normalization behavior -- doesn't depend on
    city_name_aliases.json's current contents, only on the folding rules
    documented in _fold_city_for_matching's own comment."""

    def test_case_insensitive(self):
        self.assertEqual(common._fold_city_for_matching("Gdansk"), common._fold_city_for_matching("gdansk"))

    def test_diacritics_stripped(self):
        self.assertEqual(common._fold_city_for_matching("Gdańsk"), common._fold_city_for_matching("Gdansk"))

    def test_non_decomposing_letters(self):
        # NFKD doesn't decompose these into base+combining-mark, so they'd
        # survive plain diacritic-stripping untouched without the explicit
        # translation table -- this is the docstring's own example
        self.assertEqual(common._fold_city_for_matching("Bielsko-Biała"), common._fold_city_for_matching("Bielsko-biala"))

    def test_hyphen_vs_space(self):
        self.assertEqual(common._fold_city_for_matching("Stoke-On-Trent"), common._fold_city_for_matching("Stoke On Trent"))

    def test_apostrophe_stripped(self):
        self.assertEqual(common._fold_city_for_matching("St David's"), common._fold_city_for_matching("St Davids"))

    def test_trailing_parenthetical_stripped(self):
        self.assertEqual(common._fold_city_for_matching("Alicante (Alacant)"), common._fold_city_for_matching("Alicante"))

    def test_distinct_cities_stay_distinct(self):
        self.assertNotEqual(common._fold_city_for_matching("Paris"), common._fold_city_for_matching("London"))


class NormalizeCityAndBandTests(unittest.TestCase):
    """normalize_city/normalize_band depend on the alias tables loaded from
    city_name_aliases.json/band_name_aliases.json -- monkeypatched here so
    these tests don't depend on (or break from changes to) those files'
    real current contents."""

    def setUp(self):
        self._orig_city_aliases = common.CITY_NAME_ALIASES
        self._orig_band_aliases = common.BAND_NAME_ALIASES
        common.CITY_NAME_ALIASES = {"Wien": "Vienna"}
        common.BAND_NAME_ALIASES = {"Thee Oh Sees": "Oh Sees"}

    def tearDown(self):
        common.CITY_NAME_ALIASES = self._orig_city_aliases
        common.BAND_NAME_ALIASES = self._orig_band_aliases

    def test_known_city_alias_mapped(self):
        self.assertEqual(common.normalize_city("Wien"), "Vienna")

    def test_unknown_city_passthrough(self):
        self.assertEqual(common.normalize_city("Marseille"), "Marseille")

    def test_known_band_alias_mapped(self):
        self.assertEqual(common.normalize_band("Thee Oh Sees"), "Oh Sees")

    def test_unknown_band_passthrough(self):
        self.assertEqual(common.normalize_band("Protomartyr"), "Protomartyr")

    def test_none_and_whitespace_handled(self):
        self.assertEqual(common.normalize_city(None), "")
        self.assertEqual(common.normalize_city("  Marseille  "), "Marseille")


class ShowKeyTests(unittest.TestCase):
    def setUp(self):
        self._orig_city_aliases = common.CITY_NAME_ALIASES
        self._orig_band_aliases = common.BAND_NAME_ALIASES
        common.CITY_NAME_ALIASES = {}
        common.BAND_NAME_ALIASES = {}

    def tearDown(self):
        common.CITY_NAME_ALIASES = self._orig_city_aliases
        common.BAND_NAME_ALIASES = self._orig_band_aliases

    def make_show(self, **overrides):
        show = {"band": "Protomartyr", "date": "2026-10-19", "city": "Prague", "country": "CZ", "venue": "MeetFactory"}
        show.update(overrides)
        return show

    def test_same_core_fields_same_key_regardless_of_venue(self):
        # deliberate tradeoff documented in show_key()'s own comment: venue
        # text differing across sources shouldn't create a duplicate
        a = self.make_show(venue="MeetFactory")
        b = self.make_show(venue="Festival name as reported by another source")
        self.assertEqual(common.show_key(a), common.show_key(b))

    def test_city_formatting_difference_still_dedupes(self):
        # same word, different case/diacritics -- _fold_city_for_matching's
        # job. A genuinely different-language exonym (e.g. "München" vs
        # "Munich") is NOT folded here -- that's normalize_city's/the
        # alias table's job instead, a separate mechanism.
        a = self.make_show(city="GDAŃSK")
        b = self.make_show(city="gdansk")
        self.assertNotEqual(a["city"], b["city"])
        self.assertEqual(common.show_key(a), common.show_key(b))

    def test_different_date_different_key(self):
        a = self.make_show(date="2026-10-19")
        b = self.make_show(date="2026-10-20")
        self.assertNotEqual(common.show_key(a), common.show_key(b))

    def test_different_country_different_key(self):
        a = self.make_show(country="CZ")
        b = self.make_show(country="SK")
        self.assertNotEqual(common.show_key(a), common.show_key(b))


class ResolveSameDateConflictsTests(unittest.TestCase):
    def make_show(self, source, **overrides):
        show = {"band": "Protomartyr", "date": "2026-10-19", "city": "Prague", "country": "CZ", "venue": "MeetFactory", "source": source}
        show.update(overrides)
        return show

    def test_single_entry_passes_through_untouched(self):
        shows = [self.make_show("Bandsintown")]
        resolved, dropped = common.resolve_same_date_conflicts(shows)
        self.assertEqual(resolved, shows)
        self.assertEqual(dropped, [])

    def test_conflict_resolved_by_source_priority(self):
        # Bandsintown (priority 1) must beat Songkick (priority 3) per
        # shows_common.SOURCE_PRIORITY
        low = self.make_show("Songkick", city="Prague")
        high = self.make_show("Bandsintown", city="Different City")
        resolved, dropped = common.resolve_same_date_conflicts([low, high])
        self.assertEqual(resolved, [high])
        self.assertEqual(len(dropped), 1)
        kept, removed = dropped[0]
        self.assertEqual(kept["source"], "Bandsintown")
        self.assertEqual([r["source"] for r in removed], ["Songkick"])

    def test_unranked_source_loses_to_ranked_one(self):
        ranked = self.make_show("Skene")  # priority 0, highest
        unranked = self.make_show("SomeNewSourceNotInTheDict")
        resolved, dropped = common.resolve_same_date_conflicts([unranked, ranked])
        self.assertEqual(resolved, [ranked])

    def test_entry_with_city_beats_blank_city_from_higher_priority_source(self):
        blank = self.make_show("Skene", city="")  # priority 0, highest
        complete = self.make_show("Songkick")
        resolved, dropped = common.resolve_same_date_conflicts([blank, complete])
        self.assertEqual(resolved, [complete])

    def test_lone_blank_city_entry_is_kept(self):
        shows = [self.make_show("Skene", city="")]
        resolved, dropped = common.resolve_same_date_conflicts(shows)
        self.assertEqual(resolved, shows)

    def test_no_conflict_across_different_bands(self):
        a = self.make_show("Bandsintown", band="Protomartyr")
        b = self.make_show("Songkick", band="Dry Cleaning")
        resolved, dropped = common.resolve_same_date_conflicts([a, b])
        self.assertEqual(len(resolved), 2)
        self.assertEqual(dropped, [])


class ResolveFestivalDuplicatesTests(unittest.TestCase):
    def make_show(self, source, date, city="Castelbuono", country="IT", fest=None, venue="Some Venue"):
        return {"band": "Dry Cleaning", "date": date, "city": city, "country": country, "venue": venue, "source": source, "fest": fest}

    def test_merges_when_one_side_is_festival_and_within_window(self):
        festival_listing = self.make_show("Bandsintown", "2026-08-06", fest="FESTIVAL", venue="Ypsigrock Festival 2026")
        specific_venue = self.make_show("Spotify", "2026-08-07", fest=None, venue="Piazza Castello")
        resolved, dropped = common.resolve_festival_duplicates([festival_listing, specific_venue])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["source"], "Bandsintown")  # higher SOURCE_PRIORITY wins
        self.assertEqual(len(dropped), 1)

    def test_does_not_merge_when_neither_side_is_a_festival(self):
        # real false-positive case this guards against: legitimate
        # multi-night stands at the same venue (e.g. an opera run) must
        # NOT collapse into one just for being close in date/city
        night_one = self.make_show("Bandsintown", "2026-08-06", fest=None)
        night_two = self.make_show("Songkick", "2026-08-07", fest=None)
        resolved, dropped = common.resolve_festival_duplicates([night_one, night_two])
        self.assertEqual(len(resolved), 2)
        self.assertEqual(dropped, [])

    def test_does_not_merge_beyond_the_window(self):
        far_apart_a = self.make_show("Bandsintown", "2026-08-01", fest="FESTIVAL")
        far_apart_b = self.make_show("Songkick", "2026-08-31", fest=None)
        resolved, dropped = common.resolve_festival_duplicates([far_apart_a, far_apart_b])
        self.assertEqual(len(resolved), 2)

    def test_transitive_three_way_cluster_merges(self):
        # a<->b qualifies (gap 4, a is festival), b<->c qualifies (gap 4, b
        # is festival), but a<->c does NOT directly qualify (gap 8, over
        # the 5-day window) -- all three must still end up in one cluster
        # via union-find's transitivity, connected through b (matches the
        # real "Maruja | Trento" 3-way case this was built for)
        a = self.make_show("Songkick", "2026-08-01", fest="FESTIVAL")
        b = self.make_show("Bandsintown", "2026-08-05", fest="FESTIVAL")
        c = self.make_show("Ticketmaster", "2026-08-09", fest=None)
        resolved, dropped = common.resolve_festival_duplicates([a, b, c])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["source"], "Bandsintown")
        self.assertEqual(len(dropped[0][1]), 2)

    def test_different_city_does_not_merge(self):
        a = self.make_show("Bandsintown", "2026-08-06", city="Castelbuono", fest="FESTIVAL")
        b = self.make_show("Songkick", "2026-08-07", city="Grottaglie", fest=None)
        resolved, dropped = common.resolve_festival_duplicates([a, b])
        self.assertEqual(len(resolved), 2)

    def test_blank_cities_do_not_merge_with_each_other(self):
        a = self.make_show("Bandsintown", "2026-08-06", city="", fest="FESTIVAL")
        b = self.make_show("Songkick", "2026-08-07", city="", fest=None)
        resolved, dropped = common.resolve_festival_duplicates([a, b])
        self.assertEqual(len(resolved), 2)


class SkeneLocationTests(unittest.TestCase):
    def test_city_and_country(self):
        self.assertEqual(scrape_skene.resolve_location({"c": "Põhjamaad", "linn": "Bergen, Norra"}), ("Bergen", "NO"))

    def test_estonian_city_category(self):
        self.assertEqual(scrape_skene.resolve_location({"c": "Tallinn"}), ("Tallinn", "EE"))

    def test_country_without_city_is_kept_with_blank_city(self):
        for linn in ("Norra", ", Norra"):
            entry = {"c": "Põhjamaad", "linn": linn, "d": "2999-01-01"}
            show = scrape_skene.to_show("Protomartyr", entry)
            self.assertEqual((show["city"], show["country"]), ("", "NO"))

    def test_unknown_country_is_still_skipped(self):
        for linn in ("", "Bergen", "Bergen, Atlantis"):
            entry = {"c": "Euroopa", "linn": linn, "d": "2999-01-01"}
            self.assertIsNone(scrape_skene.to_show("Protomartyr", entry))


class PiletileviTests(unittest.TestCase):
    """Titles and slugs are real ones from Piletilevi's sitemap (2026-12-25),
    apart from the made-up support act and "(UK)"."""

    def test_slugify(self):
        self.assertEqual(scrape_piletilevi.slugify("Fontaines D.C."), "fontaines-d-c")
        self.assertEqual(scrape_piletilevi.slugify("Mari Jürjens"), "mari-jurjens")
        # must not become "21"
        self.assertEqual(scrape_piletilevi.slugify("Юность-21"), "")

    def test_url_matches_whole_words_only(self):
        url = "https://www.piletilevi.ee/piletid/DOKLT2AYSC/fontaines-d-c-kalnu-parkas"
        self.assertTrue(scrape_piletilevi.url_mentions(url, "fontaines-d-c"))
        self.assertFalse(scrape_piletilevi.url_mentions(url, "fontaine"))

    def test_title_naming_the_artist(self):
        for title, artist in (("Morcheeba", "Morcheeba"),
                              ("FONTAINES D.C. | Kalnų parkas", "Fontaines D.C."),
                              ("Morcheeba (UK) + Support", "Morcheeba")):
            self.assertTrue(scrape_piletilevi.title_names_artist(title, artist), title)

    def test_title_merely_containing_the_name(self):
        for title, artist in (("Chicago Blues Brothers", "Chicago"),
                              ("Dorian Gray portree", "Gray"),
                              ("Philip Glass, Max Richter, Ludovico Einaudi. Tribuutkontsert", "Philip Glass")):
            self.assertFalse(scrape_piletilevi.title_names_artist(title, artist), title)

    def make_event(self, **overrides):
        event = {"@type": "Event", "name": "Morcheeba", "startDate": "2999-04-20T19:00:00+03:00",
                 "eventStatus": "https://schema.org/EventScheduled",
                 "location": {"name": "Alexela Kontserdimaja, Tallinn",
                              "address": {"addressLocality": "Tallinn", "addressCountry": "EE"}}}
        event.update(overrides)
        return event

    def run_main(self, site):
        """Runs the scraper against {url: html}; returns (urls fetched, shows saved)."""
        fetched, saved = [], []
        with mock.patch.object(scrape_piletilevi, "fetch", lambda url: fetched.append(url) or site[url]), \
             mock.patch.object(scrape_piletilevi, "load_sitemap_urls", lambda: [u for u in site if "/series/" in u]), \
             mock.patch.object(scrape_piletilevi, "REQUEST_DELAY", 0), \
             mock.patch.object(common, "load_artists", lambda: ["Morcheeba"]), \
             mock.patch.object(common, "load_shows", lambda: []), \
             mock.patch.object(common, "load_artist_status", lambda: {}), \
             mock.patch.object(common, "save_shows", lambda shows: saved.extend(shows) or shows), \
             contextlib.redirect_stdout(io.StringIO()):
            scrape_piletilevi.main()
        return fetched, saved

    def test_series_dates_are_followed_only_if_title_names_artist(self):
        base = scrape_piletilevi.BASE_URL
        series, event = f"{base}/series/S1/morcheeba", f"{base}/piletid/E1/morcheeba"
        link = '<a href="/piletid/E1/morcheeba">'
        event_html = f'<script type="application/ld+json">{json.dumps({"@graph": [self.make_event()]})}</script>'

        fetched, saved = self.run_main({series: f"<title>Morcheeba - Piletilevi</title>{link}", event: event_html})
        self.assertEqual(fetched, [series, event])
        self.assertEqual([(s["band"], s["url"]) for s in saved], [("Morcheeba", event)])

        fetched, saved = self.run_main({series: f"<title>A Morcheeba evening - Piletilevi</title>{link}", event: event_html})
        self.assertEqual((fetched, saved), ([series], []))

    def test_to_show(self):
        show = scrape_piletilevi.to_show("Morcheeba", self.make_event(), "u")
        self.assertEqual((show["date"], show["city"], show["country"], show["venue"]),
                         ("2999-04-20", "Tallinn", "EE", "Alexela Kontserdimaja"))

    def test_blank_city_is_kept(self):
        event = self.make_event(location={"name": "Hall", "address": {"addressCountry": "EE"}})
        self.assertEqual(scrape_piletilevi.to_show("Morcheeba", event, "u")["city"], "")

    def test_cancelled_past_and_out_of_region_are_dropped(self):
        for overrides in ({"eventStatus": "https://schema.org/EventCancelled"}, {"startDate": "2020-01-01"},
                          {"location": {"address": {"addressLocality": "Austin", "addressCountry": "US"}}}):
            self.assertIsNone(scrape_piletilevi.to_show("Morcheeba", self.make_event(**overrides), "u"))



class WrongMatchTests(unittest.TestCase):
    RULES = {"Vana": {"only_countries": ["EE"]}, "Down": {"not_text": ["pairc"]}}

    def wrong(self, band, country="GB", venue="", url=""):
        with mock.patch.object(common, "WRONG_MATCHES", self.RULES):
            return common.is_wrong_match({"band": band, "country": country, "venue": venue, "url": url})

    def test_only_countries(self):
        self.assertTrue(self.wrong("Vana", "GB"))
        self.assertFalse(self.wrong("Vana", "EE"))

    def test_not_text_checks_venue_and_link_ignoring_case_and_accents(self):
        self.assertTrue(self.wrong("Down", venue="Páirc Esler"))
        self.assertTrue(self.wrong("Down", url="https://x.ie/PAIRC-esler"))
        self.assertFalse(self.wrong("Down", venue="Donington Park"))

    def test_other_artists_are_untouched(self):
        self.assertFalse(self.wrong("Vanar", "GB", venue="Pairc Esler"))


class TicketmasterSegmentTests(unittest.TestCase):
    def act(self, id, segment, name="Tosca"):
        return {"id": id, "name": name, "classifications": [{"segment": {"name": segment}}]}

    def find(self, *acts):
        with mock.patch.object(scrape_ticketmaster, "api_get", lambda *a: {"_embedded": {"attractions": list(acts)}}):
            return scrape_ticketmaster.find_attraction_id("Tosca")[0]

    def test_music_act_beats_an_earlier_one_of_another_kind(self):
        self.assertEqual(self.find(self.act("opera", "Arts & Theatre"), self.act("duo", "Music"), self.act("duo2", "Music")), "duo")

    def test_non_music_act_is_used_if_it_is_the_only_one_but_never_sports(self):
        self.assertEqual(self.find(self.act("poet", "Arts & Theatre")), "poet")
        self.assertEqual(self.find({"id": "bare", "name": "Tosca"}), "bare")
        self.assertIsNone(self.find(self.act("team", "Sports")))

    def test_sports_events_are_skipped(self):
        event = {"name": "x", "dates": {"start": {"localDate": "2999-01-01"}}, "url": "u",
                 "_embedded": {"venues": [{"name": "V", "city": {"name": "Newry"}, "country": {"countryCode": "GB"}}]}}
        self.assertIsNotNone(scrape_ticketmaster.to_show("Down", event))
        self.assertIsNone(scrape_ticketmaster.to_show("Down", {**event, "classifications": [{"segment": {"name": "Sports"}}]}))


if __name__ == "__main__":
    unittest.main()
