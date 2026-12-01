"""在路上: two fast samples put her on the road, the address names the city she is in, standing still
half an hour takes her off quietly, the App's 【到了】 ends it out loud."""
import unittest

import collector


def _config():
    return {"generation": 1, "device_id": "d", "source_crs": "wgs84", "enabled_since": 0}


def _fix(ts, lat=23.15, lon=113.33, acc=10.0):
    return {"latitude": lat, "longitude": lon, "horizontalAccuracy": acc, "timeStamp": ts}


class Speed(unittest.TestCase):
    def test_speed_and_heading_between_two_samples(self):
        before = {"latitude": 23.15, "longitude": 113.33, "accuracy_m": 10.0, "sampled_at": 1000.0}
        # ~5 km north in 60 s ≈ 300 km/h minus the two error radii
        speed, heading = collector.speed_between(before, {"latitude": 23.195, "longitude": 113.33,
                                                          "accuracy_m": 10.0, "sampled_at": 1060.0})
        self.assertGreater(speed, 280)
        self.assertLess(speed, 310)
        self.assertEqual(heading, "北")
        self.assertEqual(collector.bearing_text(23.15, 113.33, 23.16, 113.34), "东北")
        self.assertEqual(collector.bearing_text(23.15, 113.33, 23.15, 113.30), "西")

    def test_noise_inside_the_error_radii_is_standing_still(self):
        before = {"latitude": 23.15, "longitude": 113.33, "accuracy_m": 500.0, "sampled_at": 1000.0}
        speed, heading = collector.speed_between(before, {"latitude": 23.153, "longitude": 113.33,
                                                          "accuracy_m": 500.0, "sampled_at": 1060.0})
        self.assertEqual((speed, heading), (0.0, None))

    def test_same_sample_or_too_far_apart_says_nothing(self):
        before = {"latitude": 23.15, "longitude": 113.33, "accuracy_m": 10.0, "sampled_at": 1000.0}
        self.assertEqual(collector.speed_between(before, {**before}), (None, None))
        self.assertEqual(collector.speed_between(before, {**before, "latitude": 24.0, "sampled_at": 1000.0 + 601}),
                         (None, None))
        self.assertEqual(collector.speed_between(None, before), (None, None))


class Train(unittest.TestCase):
    """A ride: every minute a sample ~5 km further north; the geocoder names the city of the latitude."""

    def setUp(self):
        self.cities = []

        def geocode(lat, lon, crs):
            city = "广州市" if lat < 23.5 else "清远市" if lat < 24.0 else "韶关市"
            geocode.last_adcode = "440100" if city == "广州市" else "441800" if city == "清远市" else "440200"
            geocode.last_district = None
            geocode.last_city = city
            self.cities.append(city)
            return f"广东省{city}某区某路"
        self.geocode = geocode

    def ride(self, snap, t0, minutes, lat0=23.15, step=0.045, acc=10.0, switch=None, stop_after=None):
        """Advance ``minutes`` polls; the train stops (same spot) from ``stop_after`` on."""
        for i in range(1, minutes + 1):
            t = t0 + 60 * i
            lat = lat0 + step * (i if stop_after is None else min(i, stop_after))
            snap = collector.poll_once(_config(), snap, t, lambda: _fix(t - 1, lat=lat, acc=acc), self.geocode, None,
                                       travel_switch=switch)
        return snap, t

    def test_two_fast_samples_put_her_on_the_road_and_cities_follow(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        self.assertFalse(snap["travel"]["active"])
        self.assertEqual(snap["address"]["city"], "广州市")
        snap, t = self.ride(snap, 1000.0, 1)
        self.assertFalse(snap["travel"]["active"])  # one fast reading is not a trip
        self.assertEqual(snap["travel"]["fast_streak"], 1)
        snap, t = self.ride(snap, t, 1, lat0=23.15 + 0.045)
        self.assertTrue(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["mode"], "auto")
        self.assertEqual(snap["travel"]["since"], t)
        self.assertEqual(snap["travel"]["start_city"], "广州市")
        self.assertEqual(snap["travel"]["entered_city"], "广州市")
        self.assertIsNone(snap["travel"]["left_city"])
        self.assertGreater(snap["travel"]["speed_kmh"], 250)
        self.assertEqual(snap["travel"]["heading"], "北")
        # north past 23.5: a new city, the old one is the one she just left
        snap, t = self.ride(snap, t, 8, lat0=23.15 + 0.09)
        self.assertEqual(snap["travel"]["entered_city"], "清远市")
        self.assertEqual(snap["travel"]["left_city"], "广州市")
        self.assertTrue(snap["travel"]["active"])
        self.assertIsNone(snap["travel"]["ended_at"])

    def test_poor_accuracy_still_gets_an_address_on_the_road(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 3)
        self.assertTrue(snap["travel"]["active"])
        asked = len(self.cities)
        # a 900 m fix: no address when walking, but on the road the city is still wanted
        snap, t = self.ride(snap, t, 1, lat0=23.15 + 0.135, acc=900.0)
        self.assertEqual(len(self.cities), asked + 1)
        self.assertEqual(snap["address"]["accuracy_m"] if "accuracy_m" in snap["address"] else snap["accuracy_m"], 900.0)
        off = collector.poll_once(_config(), None, 5000.0, lambda: _fix(4999.0, acc=900.0), self.geocode, None)
        self.assertNotIn("address", off)  # not travelling: the old rule stands

    def test_station_stop_does_not_end_it_but_half_an_hour_still_does_quietly(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 3)
        self.assertTrue(snap["travel"]["active"])
        # three minutes at a station
        snap, t = self.ride(snap, t, 3, lat0=23.15 + 0.135, step=0.0)
        self.assertTrue(snap["travel"]["active"])
        self.assertIsNotNone(snap["travel"]["still_since"])
        # moving again clears the stillness
        snap, t = self.ride(snap, t, 2, lat0=23.15 + 0.135)
        self.assertIsNone(snap["travel"]["still_since"])
        # thirty minutes still: off the road, nothing to announce
        snap, t = self.ride(snap, t, 31, lat0=23.15 + 0.225, step=0.0)
        self.assertFalse(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["ended_by"], "still")
        self.assertEqual(snap["travel"]["ended_at"], t)
        self.assertEqual(snap["travel"]["fast_streak"], 0)

    def test_the_switch_starts_and_the_button_ends_once(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        on = {"state": "on", "at": 1010.0}
        snap = collector.poll_once(_config(), snap, 1060.0, lambda: _fix(1059.0), self.geocode, None, travel_switch=on)
        self.assertTrue(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["mode"], "manual")
        self.assertEqual(snap["travel"]["switch_at"], 1010.0)
        snap, t = self.ride(snap, 1060.0, 2, switch=on)  # the same write is not consumed again
        self.assertEqual(snap["travel"]["since"], 1060.0)
        arrived = {"state": "arrived", "at": t + 5}
        snap = collector.poll_once(_config(), snap, t + 60, lambda: _fix(t + 59, lat=23.15 + 0.09), self.geocode, None,
                                   travel_switch=arrived)
        self.assertFalse(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["ended_by"], "button")
        self.assertEqual(snap["travel"]["ended_at"], t + 60)
        self.assertEqual(snap["travel"]["end_city"], "广州市")
        self.assertTrue(snap["travel"]["end_text"].startswith("广东省广州市"))
        # the button also resets the fast streak so a fast reading right after does not re-enter alone
        self.assertEqual(snap["travel"]["fast_streak"], 0)
        # an old switch value never acts again
        snap = collector.poll_once(_config(), snap, t + 120, lambda: _fix(t + 119, lat=23.15 + 0.09), self.geocode, None,
                                   travel_switch=on)
        self.assertFalse(snap["travel"]["active"])

    def test_travel_state_survives_a_poll_without_a_new_sample(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 3)
        again = collector.poll_once(_config(), snap, t + 60, lambda: (_ for _ in ()).throw(RuntimeError("x")),
                                    self.geocode, None)
        self.assertEqual(again["travel"], snap["travel"])

    def test_snapshot_never_logs_text(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        self.assertNotIn("secret", str(snap["travel"]))


class Extras(Train):
    """11-29 follow-ups: the route and top speed for the arrival summary, the vehicle guess, the flight
    landing, the homeward reading, and a subway-style silence that changes nothing."""

    HOME = {"lat": 23.15, "lon": 113.33, "name": "宿舍"}

    def ride_home(self, snap, t0, minutes, lat0, step, acc=10.0):
        for i in range(1, minutes + 1):
            t = t0 + 60 * i
            snap = collector.poll_once(_config(), snap, t, lambda: _fix(t - 1, lat=lat0 + step * i, acc=acc),
                                       self.geocode, None, home=self.HOME)
        return snap, t

    def test_route_top_speed_and_a_train_guess(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 2)
        self.assertTrue(snap["travel"]["active"])
        self.assertEqual([r["city"] for r in snap["travel"]["route"]], ["广州市"])
        snap, t = self.ride(snap, t, 20, lat0=23.15 + 0.09)   # north through 清远 into 韶关
        self.assertEqual([r["city"] for r in snap["travel"]["route"]], ["广州市", "清远市", "韶关市"])
        self.assertGreater(snap["travel"]["max_kmh"], 250)
        self.assertEqual(snap["travel"]["vehicle"], "高铁")
        arrived = {"state": "arrived", "at": t + 5}
        snap = collector.poll_once(_config(), snap, t + 60, lambda: _fix(t + 59, lat=24.2), self.geocode, None,
                                   travel_switch=arrived)
        self.assertFalse(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["vehicle"], "高铁")             # the summary still knows what it was
        self.assertEqual(len(snap["travel"]["route"]), 3)

    def test_a_slow_ride_is_a_car(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 6, step=0.015)   # ~100 km/h
        self.assertTrue(snap["travel"]["active"])
        self.assertLess(snap["travel"]["max_kmh"], 200)
        self.assertEqual(snap["travel"]["vehicle"], "车")

    def test_a_long_silence_ending_far_away_is_a_landing(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        self.assertFalse(snap["travel"]["active"])
        later = 1000.0 + 2 * 3600
        snap = collector.poll_once(_config(), snap, later, lambda: _fix(later - 1, lat=31.2, lon=121.4),
                                   self.geocode, None)     # ~1 300 km in two hours
        self.assertTrue(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["mode"], "auto")
        self.assertEqual(snap["travel"]["vehicle"], "飞机")
        self.assertGreater(snap["travel"]["flight"]["km"], 1000)
        self.assertEqual(snap["travel"]["flight"]["landed_at"], later)
        self.assertIsNone(snap["travel"]["max_kmh"])
        # ground samples afterwards do not turn the plane into a car
        snap, t = self.ride(snap, later, 2, lat0=31.2, step=0.001)
        self.assertEqual(snap["travel"]["vehicle"], "飞机")

    def test_a_subway_silence_changes_nothing(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None)
        snap, t = self.ride(snap, 1000.0, 3)
        self.assertTrue(snap["travel"]["active"])
        quiet = t + 25 * 60   # 25 min without a fix, then 3 km further: no speed, no flight, no stillness
        snap = collector.poll_once(_config(), snap, quiet, lambda: _fix(quiet - 1, lat=23.15 + 0.135 + 0.027),
                                   self.geocode, None)
        self.assertTrue(snap["travel"]["active"])
        self.assertIsNone(snap["travel"].get("still_since"))
        self.assertIsNone(snap["travel"].get("flight"))
        self.assertEqual(snap["travel"]["vehicle"], "高铁")

    def test_homeward_once_the_distance_home_clearly_shrinks(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), self.geocode, None, home=self.HOME)
        snap, t = self.ride_home(snap, 1000.0, 12, lat0=23.15, step=0.045)   # ~60 km north of home
        self.assertTrue(snap["travel"]["active"])
        self.assertFalse(snap["travel"]["homeward"])
        self.assertGreater(snap["travel"]["home_km"], 50)
        far = snap["travel"]["home_km_max"]
        # turning round: a few km back is not yet "homeward" …
        snap, t = self.ride_home(snap, t, 2, lat0=23.15 + 0.045 * 12, step=-0.045)
        self.assertFalse(snap["travel"]["homeward"])
        # … a fifth of the way back is
        snap, t = self.ride_home(snap, t, 4, lat0=23.15 + 0.045 * 10, step=-0.045)
        self.assertTrue(snap["travel"]["homeward"])
        self.assertGreater(snap["travel"]["homeward_at"], t - 4 * 60)   # flipped 20 km back, inside this leg
        self.assertLessEqual(snap["travel"]["homeward_at"], t)
        self.assertEqual(snap["travel"]["home_km_max"], far)
        arrived = {"state": "arrived", "at": t + 5}
        snap = collector.poll_once(_config(), snap, t + 60, lambda: _fix(t + 59), self.geocode, None,
                                   travel_switch=arrived, home=self.HOME)
        self.assertFalse(snap["travel"]["active"])
        self.assertTrue(snap["travel"]["homeward"])
        self.assertLess(snap["travel"]["end_home_km"], 1)

    def test_home_point_reads_places_json(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "places.json"
            p.write_text(json.dumps({"places": [{"id": "a", "name": "实验室", "lat": 1, "lon": 2},
                                                {"id": "b", "name": "宿舍", "lat": "23.15", "lon": "113.33"}]}))
            self.assertEqual(collector.home_point(p), {"lat": 23.15, "lon": 113.33, "name": "宿舍"})
            p.write_text("{not json")
            self.assertIsNone(collector.home_point(p))
            self.assertIsNone(collector.home_point(Path(d) / "missing.json"))


class DeviceContent(Train):
    """What the live device really hands over: the location inside a device-content dict next to the
    battery. Speed, kilometres and the auto-enter must still see the previous fix (a battery read used to
    overwrite that variable, and every live trip came out as 0 km, no speed, no vehicle)."""

    def content(self, ts, lat):
        return {"location": _fix(ts, lat=lat), "batteryLevel": 0.5, "batteryStatus": "NotCharging"}

    def test_speed_and_kilometres_survive_the_battery_read(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: self.content(999.0, 23.15), self.geocode, None)
        self.assertEqual(snap["battery"]["level"], 0.5)
        t = 1000.0
        for i in range(1, 4):   # ~5 km north every minute, ~300 km/h
            t = 1000.0 + 60 * i
            lat = 23.15 + 0.045 * i
            snap = collector.poll_once(_config(), snap, t, lambda: self.content(t - 1, lat), self.geocode, None)
        self.assertTrue(snap["travel"]["active"])
        self.assertEqual(snap["travel"]["mode"], "auto")
        self.assertGreater(snap["travel"]["speed_kmh"], 250)
        self.assertGreater(snap["travel"]["max_kmh"], 250)
        self.assertEqual(snap["travel"]["vehicle"], "高铁")
        self.assertGreater(snap["travel"]["km"], 4.0)   # the first leg after entering (~5 km) is counted
        arrived = {"state": "arrived", "at": t + 5}
        snap = collector.poll_once(_config(), snap, t + 60, lambda: self.content(t + 59, 23.15 + 0.045 * 4),
                                   self.geocode, None, travel_switch=arrived)
        record = collector.trip_record(snap["travel"])
        self.assertGreater(record["km"], 9.0)
        self.assertEqual(record["mode"], "auto")        # the ledger keeps how the trip began
        self.assertEqual(record["vehicle"], "高铁")


class CloseSamples(unittest.TestCase):
    """Two fixes a few seconds apart: a small GPS hop divided by a tiny gap is not a speed (a bike ride
    once got 135 km/h and a 车 label from a 180 m hop over 4 s). The next minute's sample still counts."""

    def test_a_hop_over_a_few_seconds_is_not_a_speed(self):
        before = {"latitude": 23.15, "longitude": 113.33, "accuracy_m": 14.0, "sampled_at": 1000.0}
        hop = {"latitude": 23.15 + 0.0016, "longitude": 113.33, "accuracy_m": 13.0, "sampled_at": 1004.0}
        self.assertEqual(collector.speed_between(before, hop), (None, None))
        minute = {"latitude": 23.15 + 0.0016, "longitude": 113.33, "accuracy_m": 13.0, "sampled_at": 1060.0}
        speed, heading = collector.speed_between(before, minute)
        self.assertGreater(speed, 5)
        self.assertLess(speed, 15)
        self.assertEqual(heading, "北")


if __name__ == "__main__":
    unittest.main()
