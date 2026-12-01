"""里程账: kilometres add up while on the road and a finished trip becomes one appended line in trips.jsonl."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import collector


def _config():
    return {"generation": 1, "device_id": "d", "source_crs": "wgs84", "enabled_since": 0}


def _fix(ts, lat=23.15, lon=113.33, acc=10.0):
    return {"latitude": lat, "longitude": lon, "horizontalAccuracy": acc, "timeStamp": ts}


def _geocode(lat, lon, crs):
    city = "广州市" if lat < 23.5 else "清远市" if lat < 24.0 else "韶关市"
    _geocode.last_adcode, _geocode.last_district, _geocode.last_city = None, None, city
    return f"广东省{city}某区某路"


def ride(snap, t0, minutes, lat0=23.15, step=0.045, acc=10.0, switch=None, gap=60):
    t = t0
    for i in range(1, minutes + 1):
        t = t0 + gap * i
        lat = lat0 + step * i
        snap = collector.poll_once(_config(), snap, t, lambda: _fix(t - 1, lat=lat, acc=acc), _geocode, None,
                                   travel_switch=switch)
    return snap, t


def start_trip():
    snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), _geocode, None)
    snap, t = ride(snap, 1000.0, 2)
    assert snap["travel"]["active"]
    return snap, t


class Kilometres(unittest.TestCase):
    def test_legs_add_up_only_while_on_the_road(self):
        snap, t = start_trip()
        self.assertEqual(snap["travel"]["km"], 0.0)
        snap, t = ride(snap, t, 4, lat0=23.15 + 0.09)
        self.assertAlmostEqual(snap["travel"]["km"], 20.0, delta=0.6)
        before = snap["travel"]["km"]
        snap, t = ride(snap, t, 2, lat0=23.15 + 0.27, step=0.0)
        self.assertEqual(snap["travel"]["km"], before)

    def test_a_silence_is_bridged_straight(self):
        snap, t = start_trip()
        snap, t = ride(snap, t, 1, lat0=23.15 + 0.09 + 0.135 - 0.045, gap=660)
        self.assertAlmostEqual(snap["travel"]["km"], 15.0, delta=0.6)
        self.assertTrue(snap["travel"]["active"])

    def test_a_landing_adds_the_flight(self):
        snap = collector.poll_once(_config(), None, 1000.0, lambda: _fix(999.0), _geocode, None)
        far = 1000.0 + 2 * 3600
        snap = collector.poll_once(_config(), snap, far, lambda: _fix(far - 1, lat=31.2, lon=121.5), _geocode, None)
        self.assertEqual(snap["travel"]["vehicle"], "飞机")
        self.assertAlmostEqual(snap["travel"]["km"], snap["travel"]["flight"]["km"], delta=0.2)


class Ledger(unittest.TestCase):
    def test_trip_ended_and_record(self):
        snap, t = start_trip()
        snap, t = ride(snap, t, 6, lat0=23.15 + 0.09)
        prev = snap
        snap, t = ride(snap, t, 1, lat0=23.15 + 0.36, switch={"state": "arrived", "at": t + 1})
        self.assertTrue(collector.trip_ended(prev, snap))
        self.assertFalse(collector.trip_ended(snap, snap))
        self.assertFalse(collector.trip_ended(None, snap))
        rec = collector.trip_record(snap["travel"])
        self.assertEqual((rec["ended_by"], rec["start_city"], rec["end_city"], rec["cities_passed"], rec["vehicle"]),
                         ("button", "广州市", "清远市", 1, "高铁"))
        self.assertAlmostEqual(rec["km"], 35.0, delta=1.0)
        self.assertGreater(rec["max_kmh"], 250)
        self.assertFalse(rec["max_is_average"])
        self.assertEqual(rec["minutes"], 7)
        self.assertEqual(rec["date"], "1970-01-01")

    def test_quiet_false_start_is_not_written_but_a_short_button_trip_is(self):
        quiet = {"active": False, "ended_by": "still", "km": 0.4, "since": 1.0, "ended_at": 1900.0, "route": []}
        self.assertIsNone(collector.trip_record(quiet))
        self.assertIsNotNone(collector.trip_record(dict(quiet, km=1.2)))
        self.assertEqual(collector.trip_record(dict(quiet, ended_by="button"))["km"], 0.4)

    def test_flight_top_speed_is_the_average_marked_as_such(self):
        travel = {"active": False, "ended_by": "still", "km": 1200.0, "since": 1.0, "ended_at": 9000.0, "route": [],
                  "vehicle": "飞机", "max_kmh": 60.0, "flight": {"km": 1190.0, "gap_s": 7200, "kmh": 595}}
        rec = collector.trip_record(travel)
        self.assertEqual((rec["max_kmh"], rec["max_is_average"]), (595.0, True))

    def test_append_trip_is_append_only_and_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "trips.jsonl"
            collector.append_trip(path, {"date": "2026-11-29", "km": 1})
            collector.append_trip(path, {"date": "2026-11-30", "km": 2})
            self.assertEqual([json.loads(x)["km"] for x in path.read_text().splitlines()], [1, 2])
            # 0640 by design (月轮 reads it through the group); never world-readable, whatever the umask.
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o007, 0)

    def test_poll_sequence_writes_once_on_the_ending_poll(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / collector.TRIPS_FILE
            snap, t = start_trip()
            written, prev = 0, snap
            for lat0, switch in ((23.15 + 0.09, None), (23.15 + 0.135, None), (23.15 + 0.18, {"state": "arrived", "at": t + 200})):
                snap, t = ride(prev, t, 1, lat0=lat0, switch=switch)
                if collector.trip_ended(prev, snap):
                    rec = collector.trip_record(snap["travel"])
                    if rec:
                        collector.append_trip(path, rec)
                        written += 1
                prev = snap
            self.assertEqual(written, 1)
            self.assertEqual(len(path.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
