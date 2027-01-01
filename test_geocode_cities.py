"""
Unit tests for geocode_cities.py, with the lookup service faked -- no
network calls.

Run with: python -m unittest test_geocode_cities.py
"""

import contextlib
import io
import unittest
from unittest import mock

import geocode_cities as geo


def result(name, addresstype, cls="boundary", typ="administrative", lat="1", lon="2"):
    return {"display_name": name, "addresstype": addresstype, "class": cls, "type": typ, "lat": lat, "lon": lon}


class PickSettlementTests(unittest.TestCase):
    def pick(self, city, *results):
        place = geo.pick_settlement(city, results)
        return place and place["display_name"]

    def test_town_beats_a_village_of_the_same_name(self):
        self.assertEqual(self.pick("Vitrolles", result("Vitrolles, Gap", "village"), result("Vitrolles, Istres", "town")), "Vitrolles, Istres")

    def test_town_with_a_different_name_does_not(self):
        for other in ("Büchenbach, Roth", "Buchenbacher Berg, X"):
            self.assertEqual(self.pick("Buchenbach", result("Buchenbach, Dreisamtal", "village"), result(other, "town")), "Buchenbach, Dreisamtal")

    def test_first_result_wins_between_cities(self):
        self.assertEqual(self.pick("Newport", result("Newport, Wales", "city"), result("Newport, Essex", "town")), "Newport, Wales")

    def test_only_settlements_count(self):
        self.assertIsNone(self.pick("Camden Area", result("Camden Close Play Area", "leisure", "leisure", "playground")))
        self.assertIsNone(self.pick("Derbyshire", result("Peak District", "protected_area", "boundary", "protected_area")))


class MainTests(unittest.TestCase):
    def test_one_failure_does_not_stop_the_rest_and_known_cities_are_kept(self):
        def geocode(city, country):
            if city == "Fulda":
                raise OSError("connection reset")
            return result("Gent, Belgium", "city", lat="51", lon="3.7") if city == "Gent" else None

        shows = [{"city": c, "country": "XX"} for c in ("Oslo", "Fulda", "Gent", "Nowhere")]
        saved, out = {}, io.StringIO()
        with mock.patch.object(geo.common, "load_shows", lambda: shows), mock.patch.object(geo, "geocode", geocode), \
             mock.patch.object(geo, "load_coordinates", lambda: {"Oslo|XX": {"lat": 9, "lon": 9}}), \
             mock.patch.object(geo, "save_coordinates", saved.update), mock.patch.object(geo, "REQUEST_DELAY", 0), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            geo.main()
        self.assertEqual(saved, {"Oslo|XX": {"lat": 9, "lon": 9}, "Gent|XX": {"lat": 51.0, "lon": 3.7}})
        self.assertIn("1 not found (need a manual entry): Nowhere|XX", out.getvalue())
        self.assertIn("1 lookups failed (tried again next run): Fulda|XX", out.getvalue())


if __name__ == "__main__":
    unittest.main()
