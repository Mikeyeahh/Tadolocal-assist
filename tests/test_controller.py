"""A pretend house, so no bridge or network is needed. Run: python -m unittest discover -s tests"""
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime

os.environ["TZ"] = "UTC"
time.tzset()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "controller"))
import controller as c  # noqa: E402

logging.disable(logging.CRITICAL)
REAL_TIME, REAL_POST = time.time, c.requests.post


class FakeTado:
    """Behaves like TadoLocal: 0 = off, -1 = on again with the target kept, 5 and up = new target."""
    url = "fake"

    def __init__(self):
        self.rooms = {str(i): {"cur": 20.5, "target": 21.0, "mode": 1, "hum": 50} for i in (1, 2, 3)}
        self.writes = []

    def zones(self):
        return c.normalise_zones({"zones": [
            {"zone_id": int(i), "name": f"Bedroom {i}",
             "state": {"cur_temp_c": r["cur"], "target_temp_c": r["target"], "hum_perc": r["hum"],
                       "mode": r["mode"], "cur_heating": int(bool(r["mode"]) and r["cur"] < r["target"])}}
            for i, r in self.rooms.items()]})

    def set_zone(self, zid, temperature, reason):
        self.writes.append((zid, temperature))
        room = self.rooms[zid]
        room["mode"] = 0 if temperature == 0 else 1
        if temperature > 0:
            room["target"] = temperature


class House(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 1, 15, 12, 30).timestamp()
        self.pushes, self.phone_home = [], True
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c.time.time = lambda: self.now
        c.requests.post = self.post
        self.addCleanup(self.restore)
        self.tado = FakeTado()

    @staticmethod
    def restore():
        c.time.time, c.requests.post = REAL_TIME, REAL_POST

    def post(self, url, json=None, **_):
        self.pushes.append((c._clock(self.now), json["title"], json["message"]))
        return type("R", (), {"raise_for_status": lambda s: None})()

    def controller(self, **extra):
        cfg = {"tadolocal": {"url": "fake"}, "dry_run": False,
               "presence": {"enabled": True, "away_after_minutes": 20, "away_temperature": 15,
                            "devices": [{"name": "Alex", "ip": "192.0.2.1"}]},
               "open_window": {"drop_c": 0.8, "off_minutes": 60, "smart_resume": False},
               "notify": {"enabled": True, "topic": "t", "hold_during_fault": False,
                          "quiet_hours": {"enabled": False}},
               "night_check": {"enabled": False}, "max_temperature": None}
        cfg.update(extra)
        ctl = c.Controller(cfg, os.path.join(self.dir.name, "runtime.json"))
        ctl.api = self.tado
        ctl.presence.check = lambda: (self.phone_home, ["Alex"] if self.phone_home else [])
        ctl.presence_every = 30
        return ctl

    def run_for(self, ctl, minutes, each=None):
        for n in range(int(minutes * 2)):
            if each:
                each(n / 2)
            ctl.tick()
            ctl.notify.flush()
            self.now += 30

    def open_window(self, ctl, room="1"):
        self.run_for(ctl, 1)
        self.run_for(ctl, 4, lambda m: self.tado.rooms[room].update(cur=round(20.5 - m * .5, 2)))
        self.assertIn(room, ctl.window_until)

    def titles(self):
        return [p[1] for p in self.pushes]

    def test_away_and_back_restores_each_target(self):
        self.tado.rooms["2"]["target"] = 18.5
        ctl = self.controller()
        self.run_for(ctl, 1)
        self.phone_home = False
        self.run_for(ctl, 2)
        self.assertEqual({r["target"] for r in self.tado.rooms.values()}, {15})
        self.phone_home = True
        self.run_for(ctl, 2)
        self.assertEqual([r["target"] for r in self.tado.rooms.values()], [21.0, 18.5, 21.0])

    def test_room_switched_off_stays_off(self):
        self.tado.rooms["3"].update(mode=0, cur=19.0)
        ctl = self.controller()
        self.phone_home = False
        self.run_for(ctl, 2)
        self.phone_home = True
        self.run_for(ctl, 5, lambda m: self.tado.rooms["3"].update(cur=19.0 - m * .4))
        self.assertNotIn("3", [z for z, _ in self.tado.writes])

    def test_open_window_holds_then_resumes(self):
        ctl = self.controller()
        self.open_window(ctl)
        self.assertEqual(self.tado.rooms["1"]["mode"], 0)
        self.run_for(ctl, 62)
        self.assertEqual(self.tado.rooms["1"]["mode"], 1)
        self.assertEqual(self.titles(), ["Bedroom 1: window open?", "Bedroom 1: heating resumed"])

    def test_smart_resume_when_the_room_recovers(self):
        ctl = self.controller(open_window={"drop_c": 0.8, "off_minutes": 60, "smart_resume": True})
        self.open_window(ctl)
        start = self.now
        self.run_for(ctl, 20, lambda m: self.tado.rooms["1"].update(cur=round(18.5 + m * .05, 2)))
        self.assertNotIn("1", ctl.window_until)
        self.assertLess(self.now - start, 60 * 60)

    def test_restart_during_a_hold(self):
        self.open_window(self.controller())
        self.run_for(self.controller(), 62)
        self.assertEqual(self.tado.rooms["1"]["mode"], 1)

    def test_leaving_during_a_hold_names_the_room(self):
        ctl = self.controller()
        self.open_window(ctl)
        self.phone_home = False
        self.run_for(ctl, 1)
        self.assertEqual(self.pushes[-1][1], "Everyone out, window may be open")
        self.assertIn("Bedroom 1", self.pushes[-1][2])

    def test_not_warming_and_humidity_alert_once(self):
        self.tado.rooms["1"]["cur"] = 17.0
        self.tado.rooms["2"]["hum"] = 72
        ctl = self.controller()
        self.run_for(ctl, 300)
        self.assertEqual(self.titles(), ["Bedroom 1: not warming up", "Bedroom 2: humidity high"])
        self.assertEqual(self.tado.writes, [])

    def test_push_waits_out_the_hourly_fault(self):
        ctl = self.controller(notify={"enabled": True, "topic": "t", "quiet_hours": {"enabled": False}})
        self.now = datetime(2026, 1, 15, 11, 5).timestamp()
        self.phone_home = False
        self.run_for(ctl, 30)
        self.assertEqual([p[:2] for p in self.pushes], [("11:25", "Everyone out")])

    def test_quiet_hours_send_one_summary(self):
        ctl = self.controller(notify={"enabled": True, "topic": "t", "hold_during_fault": False})
        self.now = datetime(2026, 1, 15, 23, 0).timestamp()
        self.open_window(ctl)
        self.run_for(ctl, 9 * 60)
        self.assertEqual([p[:2] for p in self.pushes], [("07:00", "3 heating updates")])  # window, resumed, not warming

    def test_bad_settings_are_refused(self):
        ctl = self.controller()
        self.run_for(ctl, 1)
        for bad in ("99", "abc", "nan"):
            with self.assertRaises(ValueError):
                ctl.web_action({"action": "settings", "drop_c": bad})
        ctl.web_action({"action": "settings", "drop_c": "1.2"})
        self.assertEqual(self.controller().ow_drop, 1.2)

    def test_pages_render_and_escape_names(self):
        ctl = self.controller()
        self.run_for(ctl, 12)
        self.assertIn("Graphs and stats", c.render_page(ctl.status, "", []))
        for days in c.RANGES:
            page = c.render_stats(ctl.history_db, {"1": "<script>x"}, days, self.now)
            self.assertNotIn("<script>x", page)

    def test_state_file_holds_no_secrets(self):
        ctl = self.controller(web={"password": "hunter2"})
        self.run_for(ctl, 1)
        ctl.save_runtime()
        with open(ctl.state_path) as f:
            self.assertNotIn("hunter2", json.dumps(json.load(f)))


if __name__ == "__main__":
    unittest.main()
