#!/usr/bin/env python3
"""
tado-aa-local: local replacement for tado_aa.

Runs on top of TadoLocal (HomeKit, LAN only). Implements:
  * presence based home/away (phones on the LAN, ARP/ICMP probe)
  * open window detection from the temperature slope
  * maximum allowed target temperature
  * push notifications via ntfy
  * a small web dashboard: live log, room status and manual overrides

Only talks to TadoLocal's REST API (and ntfy), so no tado cloud quota is used.
"""
import base64
import collections
import csv
import datetime
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
import yaml

try:
    import sqlite3
except ImportError:  # the controller works without it, only the graphs need it
    sqlite3 = None

log = logging.getLogger("tado-aa-local")

RESUME_SCHEDULE = -1
HEATING_OFF = 0
ALL_EVENTS = {"start", "away", "home", "window_open", "window_closed",
              "max_temp", "error"}
# Alerts with their own dashboard switch. They ignore notify.events, so an older
# config.yaml with an explicit event list does not silently swallow them.
SWITCHED_EVENTS = {"not_warming", "humidity", "night", "backup"}
# Settings editable from the dashboard: key -> (label, unit, type, min, max, step)
SETTINGS = {
    "drop_c": ("Open window: temperature drop", "\u00b0C", float, 0.2, 5.0, 0.1),
    "window_minutes": ("Open window: measured over", "min", int, 1, 30, 1),
    "off_minutes": ("Open window: heating off for", "min", int, 1, 120, 1),
    "recover_c": ("Open window: resume once it warms by", "\u00b0C", float, 0.1, 3.0, 0.1),
    "cooldown_minutes": ("Open window: cooldown after", "min", int, 0, 240, 1),
    "away_after_minutes": ("Away after phones unseen", "min", int, 1, 240, 1),
    "away_temperature": ("Away setback (0 = heating off)", "\u00b0C", float, 5.0, 25.0, 0.5),
    "max_temperature": ("Max temperature", "\u00b0C", float, 16.0, 30.0, 0.5),
    "arrival_minutes": ("Preheat window on arrival message", "min", int, 10, 240, 5),
    "stall_minutes": ("Not warming: alert after", "min", int, 15, 240, 5),
    "humidity_limit": ("Humidity: alert at or above", "%", int, 30, 95, 1),
    "humidity_minutes": ("Humidity: alert after", "min", int, 10, 720, 10),
    "quiet_from": ("Quiet hours: from (24 hour clock)", "h", int, 0, 23, 1),
    "quiet_until": ("Quiet hours: until", "h", int, 0, 23, 1),
    "night_low": ("Night check: too cold below", "\u00b0C", float, 8.0, 18.5, 0.5),
    "night_high": ("Night check: too hot above", "\u00b0C", float, 19.0, 30.0, 0.5),
    "night_from": ("Night check: from (24 hour clock)", "h", int, 0, 23, 1),
    "night_until": ("Night check: until", "h", int, 0, 23, 1),
}
NIGHT_AFTER = 15 * 60   # too cold or too hot for this long before the night check alerts
HUMIDITY_RANGE = (30, 95)

RETRY_SECONDS = 60     # wait before retrying a failed zone write
MAX_WRITE_TRIES = 3     # then give up and notify
SAMPLE = 300            # one history row per room every 5 minutes
HISTORY_DAYS = 365      # older rows are deleted
BACKUP_LATE = 48 * 3600  # warn when no nightly backup has worked for this long
RANGES = {1: ("24 hours", 300), 7: ("7 days", 1800), 30: ("30 days", 86400)}  # days -> label, bucket
PUSH_TRIES = 5          # attempts for a push that ntfy did not accept
PUSH_MAX_AGE = 14 * 3600  # a waiting push older than this is dropped (longer than a night)
PUSH_LINES = 20         # most lines in one summary, ntfy limits the message size
URGENT_EVENTS = {"night", "error"}  # sent during quiet hours too
ERROR_ALERT_AFTER = 10  # consecutive failed polls (~5 min at 30 s)
MIN_HOLD = 5 * 60       # an open window hold never ends early before this
RECOVER_HOLD = 3 * 60   # the room must stay recovered this long before resuming
STALL_GAP = 1.0         # a room this far below target should be warming up
STALL_GAP_END = 0.7     # and is close enough again once within this
MODES = ("auto", "home", "away")
SWITCH_LABELS = {"open_window": "Open window detection",
                 "smart_resume": "Resume early when a window closes",
                 "not_warming": "Room not warming alert",
                 "humidity": "Humidity alert",
                 "night_check": "Bedroom night check",
                 "max_temp": "Max temperature limit",
                 "notify": "Push notifications",
                 "quiet": "Quiet hours for pushes",
                 "hold_push": "Delay pushes around ntfy's hourly fault",
                 "live": "Live control (off = dry run)"}


# --------------------------------------------------------------------------- #
# In memory log buffer for the dashboard
# --------------------------------------------------------------------------- #
class RingLog(logging.Handler):
    def __init__(self, size=300):
        super().__init__()
        self.buf = collections.deque(maxlen=size)
        self.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s", "%d %b %H:%M:%S"))

    def emit(self, record):
        try:
            self.buf.append(self.format(record))
        except Exception:
            pass

    def lines(self, n=200):
        self.acquire()  # emit() runs under this lock, so the copy is consistent
        try:
            return list(self.buf)[-n:]
        finally:
            self.release()


RING = RingLog()


# --------------------------------------------------------------------------- #
# TadoLocal client
# --------------------------------------------------------------------------- #
class TadoLocal:
    def __init__(self, url, api_key=None, dry_run=False):
        self.url = url.rstrip("/")
        self.dry_run = dry_run
        self.s = requests.Session()
        if api_key:
            self.s.headers["Authorization"] = f"Bearer {api_key}"

    def zones(self):
        r = self.s.get(f"{self.url}/zones", timeout=10)
        r.raise_for_status()
        return normalise_zones(r.json())

    def set_zone(self, zid, temperature, reason):
        log.info("zone %s -> %s (%s)%s", zid, temperature, reason,
                 " [dry run]" if self.dry_run else "")
        if self.dry_run:
            return
        # TadoLocal 1.1.2 rejects a JSON body (400 "At least the temp or
        # heating mode should be given"); the query string form works.
        value = int(temperature) if temperature in (HEATING_OFF, RESUME_SCHEDULE) \
            else float(temperature)
        r = self.s.post(f"{self.url}/zones/{zid}/set",
                        params={"temperature": value}, timeout=10)
        if not r.ok:
            raise RuntimeError(f"HTTP {r.status_code} from TadoLocal: {r.text[:200]}")


def normalise_zones(data):
    """Return {zone_id: zone_dict}. Tolerates list, dict, or {'zones': ...}."""
    if isinstance(data, dict) and "zones" in data:
        data = data["zones"]
    out = {}
    if isinstance(data, dict):
        for key, z in data.items():
            if not isinstance(z, dict):
                continue
            z = z.get("zone", z)
            out[str(z.get("id", z.get("zone_id", key)))] = z
    elif isinstance(data, list):
        for z in data:
            if not isinstance(z, dict):
                continue
            z = z.get("zone", z)
            zid = z.get("id", z.get("zone_id"))
            if zid is not None:
                out[str(zid)] = z
    return out


def zone_off(z):
    """True when the zone's heating is switched off, None if unknown.
    TadoLocal reports it as state.mode, 0 = off and 1 = on."""
    mode = (z.get("state", z) or {}).get("mode")
    return None if mode is None else mode == 0


def zone_humidity(z):
    try:
        return float((z.get("state", z) or {}).get("hum_perc"))
    except (TypeError, ValueError):
        return None


def zone_state(z):
    st = z.get("state", z) or {}
    return (st.get("cur_temp_c"), st.get("target_temp_c"), st.get("cur_heating"))


# --------------------------------------------------------------------------- #
# Notifications (ntfy)
# --------------------------------------------------------------------------- #
class Notifier:
    def __init__(self, cfg, dry_run):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled")) and bool(cfg.get("topic"))
        self.url = cfg.get("url", "https://ntfy.sh").rstrip("/")
        self.topic = cfg.get("topic")
        self.token = cfg.get("token")
        self.events = set(cfg.get("events") or ALL_EVENTS)
        self.dry_run = dry_run
        self.muted = False
        # ntfy.sh loses many iPhone pushes from about :55 to :23 every hour (Firebase
        # refuses them, github.com/binwiederhier/ntfy/issues/2249). The server still
        # accepts the message, so a loss cannot be detected from here. Pushes made in
        # that spell wait in a queue and go out together afterwards.
        self.hold = bool(cfg.get("hold_during_fault", True))
        self.hold_from = int(cfg.get("hold_from_minute", 55)) % 60
        self.hold_until = int(cfg.get("hold_until_minute", 25)) % 60
        # quiet hours: only urgent pushes go out, the rest becomes one morning summary
        q = cfg.get("quiet_hours") or {}
        self.quiet = bool(q.get("enabled", True))
        self.quiet_from = int(q.get("from_hour", 22)) % 24
        self.quiet_until = int(q.get("until_hour", 7)) % 24
        self.queue = []               # waiting pushes, saved in runtime.json
        self.on_change = lambda: None
        self.lock = threading.RLock()  # replaced by the controller's own lock

    def next_slot(self, now, urgent=False):
        """The time a push may go out: now, or once quiet hours and the hourly
        ntfy fault are both over."""
        if self.quiet and not urgent and self.quiet_from != self.quiet_until:
            t = datetime.datetime.fromtimestamp(now)
            a, b = self.quiet_from, self.quiet_until
            if a <= t.hour < b if a < b else (t.hour >= a or t.hour < b):
                end = t.replace(hour=b, minute=0, second=0, microsecond=0)
                now = (end if end > t else end + datetime.timedelta(days=1)).timestamp()
        minute = now // 60 % 60       # same minutes as UTC, whatever the time zone
        length = (self.hold_until - self.hold_from) % 60
        into = (minute - self.hold_from) % 60
        if not self.hold or into >= length:
            return now
        return now - now % 60 + (length - into) * 60

    def waiting(self, now):
        """(number of waiting pushes, when the next one goes out) or None."""
        if not self.queue:
            return None
        return {"n": len(self.queue),
                "at": _clock(min(self.next_slot(max(now, q["retry"]), q["urgent"]) for q in self.queue))}

    def send(self, *args, **kw):
        with self.lock:
            self._send(*args, **kw)

    def _send(self, event, title, message, tags=(), priority=3):
        wanted = event in self.events or event in SWITCHED_EVENTS
        active = self.enabled and not self.muted and wanted
        now = time.time()
        urgent = event in URGENT_EVENTS
        due = self.next_slot(now, urgent)
        if wanted:
            log.info("notify: %s: %s%s", title, message.replace("\n", " | "),
                     f" (push waits until {_clock(due)})" if active and due > now else "")
        if not active:
            return
        item = {"event": event, "title": title, "message": message, "tags": list(tags),
                "priority": priority, "made": now, "retry": 0, "tries": 0, "urgent": urgent}
        if event in ("away", "home"):  # only the latest state of the house matters
            self.queue = [q for q in self.queue if q["event"] not in ("away", "home")]
        if due > now or not self.post([item], now):
            self.queue.append(item)
        self.on_change()

    def flush(self, now=None):
        """Send whatever is due. Called on every poll."""
        with self.lock:
            self._flush(now)

    def _flush(self, now):
        now = now or time.time()
        if not self.queue:
            return
        if self.muted or not self.enabled:
            self.queue = []
            return self.on_change()
        fresh = [q for q in self.queue if now - q["made"] < PUSH_MAX_AGE]
        ready = [q for q in fresh if q["retry"] <= now == self.next_slot(now, q["urgent"])]
        if not ready and len(fresh) == len(self.queue):
            return
        # one push for all of them: ntfy.sh also limits free users to short bursts
        self.queue = [q for q in fresh if q not in ready]
        if ready and not self.post(ready, now):
            self.queue = ready + self.queue
        self.on_change()

    def post(self, items, now):
        """Publish one push for one or more notices. True when nothing is left to do."""
        def late(q):
            return f"{_clock(q['made'])} " if now - q["made"] > 90 else ""
        if len(items) == 1:
            q = items[0]
            title, message, tags = q["title"], late(q) + q["message"], q["tags"]
        else:
            title, tags = f"{len(items)} heating updates", ["house"]
            lines = []
            for q in items:
                rooms = q["message"].split("\n")[:-1]   # room list of a grouped alert
                lines.append(f"{_clock(q['made'])} {q['title']}"
                             + (f" ({', '.join(rooms)})" if len(rooms) > 1 else ""))
            if len(lines) > PUSH_LINES:
                lines[PUSH_LINES - 1:] = [f"and {len(lines) - PUSH_LINES + 1} more, see the dashboard log"]
            message = "\n".join(lines)
        # JSON publish keeps room names and the degree sign UTF-8 safe
        body = {"topic": self.topic, "title": ("[dry run] " if self.dry_run else "") + title,
                "message": message, "tags": tags, "priority": max(q["priority"] for q in items)}
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            requests.post(self.url, json=body, headers=headers,
                          timeout=5).raise_for_status()
        except Exception as e:  # never let a notification break control
            for q in items:
                q["tries"] += 1
                q["retry"] = now + 60
            keep = items[0]["tries"] < PUSH_TRIES
            log.warning("ntfy failed: %s (%s)", e, "will retry" if keep else "giving up")
            return not keep
        if late(items[0]) or len(items) > 1:
            log.info("push sent: %s", title)
        return True

    def restore(self, items):
        for q in items if isinstance(items, list) else []:
            try:
                self.queue.append({"event": str(q["event"]), "title": str(q["title"]),
                                   "message": str(q["message"]), "tags": list(q["tags"]),
                                   "priority": int(q["priority"]), "made": float(q["made"]),
                                   "retry": float(q.get("retry", 0)), "tries": int(q["tries"]),
                                   "urgent": bool(q.get("urgent"))})
            except (KeyError, TypeError, ValueError):
                continue


def _clock(t):
    return time.strftime("%H:%M", time.localtime(t))


# --------------------------------------------------------------------------- #
# Presence
# --------------------------------------------------------------------------- #
def device_present(ip):
    """ICMP probe; also counts a fresh ARP reply (sleeping iPhones drop ICMP
    but still answer ARP, which leaves the neighbour entry REACHABLE)."""
    ok = subprocess.run(["ping", "-c", "1", "-W", "1", ip],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL).returncode == 0
    if ok:
        return True
    neigh = subprocess.run(["ip", "neigh", "show", ip],
                           capture_output=True, text=True).stdout
    return "REACHABLE" in neigh


class Presence:
    def __init__(self, cfg):
        self.devices = cfg.get("devices", [])
        self.away_after = cfg.get("away_after_minutes", 20) * 60
        now = time.time()
        # assume home at start so a restart never flips the house to away
        self.last_seen = {d["name"]: now for d in self.devices}

    def check(self):
        """Return (home, names seen in this round)."""
        now = time.time()
        seen = []
        for d in self.devices:
            if device_present(d["ip"]):
                self.last_seen[d["name"]] = now
                seen.append(d["name"])
        home = any(now - t < self.away_after for t in self.last_seen.values())
        return home, seen


class ArrivalListener(threading.Thread):
    """Subscribes to a private ntfy topic and turns "arriving <secret> <name>" messages
    into a preheat. Outbound connection only; reconnects by itself."""
    MAX_AGE = 300  # ignore messages older than this many seconds (cache replays)

    def __init__(self, ctl, cfg, notify_cfg):
        super().__init__(daemon=True, name="arrival")
        notify_cfg = notify_cfg or {}
        self.ctl = ctl
        self.url = (cfg.get("url") or notify_cfg.get("url") or "https://ntfy.sh").rstrip("/")
        self.topic = cfg["topic"]
        self.secret = str(cfg["secret"])
        self.token = cfg.get("token")
        self.since = str(int(time.time()))
        self.seen = collections.deque(maxlen=200)

    def handle(self, msg):
        if msg.get("event") != "message" or msg.get("id") in self.seen:
            return
        self.seen.append(msg.get("id"))
        if time.time() - float(msg.get("time", 0)) > self.MAX_AGE:
            log.info("arrival: ignoring an old message")
            return
        parts = str(msg.get("message", "")).strip().split(None, 2)
        cmd = parts[0].lower() if parts else ""
        given = parts[1] if len(parts) > 1 else ""
        if not hmac.compare_digest(given.encode(), self.secret.encode()):
            log.warning("arrival: message with a wrong secret ignored")
            return
        who = parts[2] if len(parts) > 2 else "Someone"
        try:
            if cmd == "arriving":
                log.info("arrival: %s", self.ctl.arrive(who))
            elif cmd == "cancel":
                log.info("arrival: %s", self.ctl.cancel_arrival())
            else:
                log.warning("arrival: unknown command ignored")
        except Exception as ex:
            log.warning("arrival: could not act on message: %s", ex)

    def run(self):
        delay = 5
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        log.info("listening for arrival messages on %s", self.url)
        while True:
            try:
                with requests.get(f"{self.url}/{self.topic}/json", params={"since": self.since},
                                  headers=headers, stream=True, timeout=(10, 120)) as r:
                    r.raise_for_status()
                    delay = 5
                    for line in r.iter_lines(chunk_size=1):  # deliver each line at once
                        if not line:
                            continue
                        msg = json.loads(line)
                        if msg.get("id"):
                            self.since = msg["id"]
                        self.handle(msg)
            except Exception as ex:
                log.warning("arrival listener: %s (retry in %ds)", ex, delay)
            time.sleep(delay)
            delay = min(delay * 2, 300)


def start_arrival(ctl, cfg):
    cfg = cfg or {}
    if not cfg.get("enabled"):
        return None
    if not cfg.get("topic") or not cfg.get("secret"):
        log.error("arrival preheat disabled: set arrival.topic and arrival.secret")
        ctl.arrival_enabled = False
        return None
    if not ctl.presence:
        log.error("arrival preheat disabled: it needs presence to be enabled")
        return None
    if cfg.get("topic") == (ctl.cfg.get("notify") or {}).get("topic"):
        log.warning("arrival.topic should differ from notify.topic")
    t = ArrivalListener(ctl, cfg, ctl.cfg.get("notify"))
    t.start()
    return t


# --------------------------------------------------------------------------- #
# History (graphs and stats)
# --------------------------------------------------------------------------- #
class History:
    """One row per room per 5 minutes in SQLite, plus a "house" row. Polls are
    added up in memory and written together, to go easy on the SD card."""
    HOUSE = "house"

    def __init__(self, path):
        self.path = path
        self.acc, self.bucket, self.last, self.pruned = {}, None, None, 0
        self.broken = False
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS samples (zone TEXT, ts INTEGER, cur REAL, "
                       "target REAL, hum REAL, secs REAL, heat REAL, hold INTEGER, home INTEGER, "
                       "PRIMARY KEY (zone, ts)) WITHOUT ROWID")

    def db(self):
        return _Closing(self.path)

    def add(self, rows, home, now):
        """rows: zone -> (cur, target, hum, heating, held by an open window)."""
        bucket = int(now // SAMPLE) * SAMPLE
        if self.bucket is not None and bucket != self.bucket:
            self.write(now)
        self.bucket = bucket
        # a long gap means the controller was down or stuck, do not count it
        secs = now - self.last if self.last and 0 < now - self.last <= 120 else 0
        self.last = now
        rows = dict(rows)
        rows[self.HOUSE] = (None, None, None, any(r[3] for r in rows.values()),
                            any(r[4] for r in rows.values()))
        for zone, (cur, target, hum, heating, held) in rows.items():
            a = self.acc.setdefault(zone, {"secs": 0, "heat": 0, "hold": 0})
            a.update(cur=cur, target=target, hum=hum, home=int(bool(home)))
            a["secs"] += secs
            a["heat"] += secs if heating else 0
            a["hold"] |= int(bool(held))

    def write(self, now):
        rows = [(z, self.bucket, a["cur"], a["target"], a["hum"], a["secs"], a["heat"],
                 a["hold"], a["home"]) for z, a in self.acc.items()]
        self.acc = {}
        try:
            with self.db() as db:
                db.executemany(
                    "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (zone, ts) DO UPDATE SET "
                    "cur=excluded.cur, target=excluded.target, hum=excluded.hum, "
                    "secs=secs+excluded.secs, heat=heat+excluded.heat, "
                    "hold=max(hold, excluded.hold), home=excluded.home", rows)
                if now - self.pruned > 86400:
                    db.execute("DELETE FROM samples WHERE ts < ?", (now - HISTORY_DAYS * 86400,))
                    self.pruned = now
            self.broken = False
        except sqlite3.Error as e:  # a full or worn SD card must not stop the heating logic
            if not self.broken:
                log.warning("could not save history: %s", e)
            self.broken = True

    def series(self, days, now):
        """zone -> list of (ts, cur, target, hum, secs, heat, hold, home, min, max) per bucket."""
        step = RANGES[days][1]
        shift = time.localtime(now).tm_gmtoff if step == 86400 else 0   # local days
        out = collections.defaultdict(list)
        with self.db() as db:
            for zone, *row in db.execute(
                    "SELECT zone, (ts+?)/?*?-? b, avg(cur), avg(target), avg(hum), sum(secs), sum(heat), "
                    "max(hold), avg(home), min(cur), max(cur) FROM samples WHERE ts >= ? GROUP BY zone, b ORDER BY zone, b",
                    (shift, step, step, shift, now - days * 86400)):
                out[zone].append(tuple(row))
        return out

    def daily(self, days, now):
        """Hours per local day in which at least one room was heating."""
        with self.db() as db:
            got = dict(db.execute(
                "SELECT date(ts,'unixepoch','localtime') d, sum(heat)/3600.0 FROM samples "
                "WHERE zone=? AND ts >= ? GROUP BY d", (self.HOUSE, now - (days + 1) * 86400)))
        today = datetime.date.fromtimestamp(now)
        dates = [today - datetime.timedelta(days=n) for n in range(days - 1, -1, -1)]
        return [(d, got.get(d.isoformat())) for d in dates]

    def holds(self, days, now):
        """zone -> number of separate open window holds."""
        out, prev = collections.Counter(), {}
        with self.db() as db:
            for zone, ts in db.execute("SELECT zone, ts FROM samples WHERE hold=1 AND zone<>? "
                                       "AND ts >= ? ORDER BY zone, ts", (self.HOUSE, now - days * 86400)):
                if ts - prev.get(zone, 0) > 2 * SAMPLE:
                    out[zone] += 1
                prev[zone] = ts
        return out

    def warm_up(self, now, days=14):
        """zone -> typical minutes to gain 1 degree while heating well below target."""
        runs, cur_run = collections.defaultdict(list), {}

        def close(zone):
            r = cur_run.pop(zone, None)
            if r and r[2] - r[0] >= 900 and r[3] - r[1] >= 0.5:
                runs[zone].append((r[2] - r[0]) / 60 / (r[3] - r[1]))
        with self.db() as db:
            for zone, ts, cur, target, secs, heat in db.execute(
                    "SELECT zone, ts, cur, target, secs, heat FROM samples WHERE ts >= ? AND zone<>? "
                    "ORDER BY zone, ts", (now - days * 86400, self.HOUSE)):
                r = cur_run.get(zone)
                if r and ts - r[2] > 2 * SAMPLE:
                    close(zone)
                    r = None
                warming = (cur is not None and target is not None and secs
                           and heat / secs >= 0.5 and target - cur >= 0.3)
                if not warming:
                    close(zone)
                elif r:
                    r[2], r[3] = ts, cur
                else:
                    cur_run[zone] = [ts, cur, ts, cur]
            for zone in list(cur_run):
                close(zone)
        return {z: statistics.median(v) for z, v in runs.items() if len(v) >= 3}

    def csv(self, names, days, now):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "room", "temperature_c", "target_c", "humidity_percent",
                    "heating_minutes", "window_hold", "house"])
        with self.db() as db:
            for zone, ts, cur, target, hum, heat, hold, home in db.execute(
                    "SELECT zone, ts, cur, target, hum, heat, hold, home FROM samples "
                    "WHERE ts >= ? AND zone<>? ORDER BY ts, zone", (now - days * 86400, self.HOUSE)):
                w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)),
                            names.get(zone, zone), cur, target, hum, round(heat / 60, 1),
                            hold, "home" if home else "away"])
        return buf.getvalue()


class _Closing:
    """SQLite connection that commits and closes at the end of a with block."""
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.con = sqlite3.connect(self.path, timeout=5)
        return self.con

    def __exit__(self, kind, *_):
        try:
            if kind is None:
                self.con.commit()
        finally:
            self.con.close()


# --------------------------------------------------------------------------- #
# Controller
# --------------------------------------------------------------------------- #
class Controller:
    def __init__(self, cfg, state_path=None):
        self.cfg = cfg
        self.dry_run = cfg.get("dry_run", True)
        tl = cfg["tadolocal"]
        self.api = TadoLocal(tl["url"], tl.get("api_key"), self.dry_run)
        self.notify = Notifier(cfg.get("notify"), self.dry_run)
        self.only_zones = {str(z) for z in cfg.get("zones") or []}
        self.names = {}

        pres = cfg.get("presence", {})
        self.presence = Presence(pres) if pres.get("enabled") else None
        self.presence_every = pres.get("check_seconds", 60)
        self.away_temp = pres.get("away_temperature", HEATING_OFF)
        self.home = True            # what the heating is currently set up for
        self.detected_home = True   # what the phones say
        self.seen_now = []
        self.next_presence = 0
        arr = cfg.get("arrival") or {}
        self.arrival_enabled = bool(arr.get("enabled")) and bool(self.presence)
        self.arrival_window = int(arr.get("window_minutes", 90)) * 60
        self.arriving_until = 0     # phones say away, but treat the house as home until then
        self.arriving_by = ""

        ow = cfg.get("open_window", {})
        self.ow_enabled = ow.get("enabled", True)
        self.ow_drop = ow.get("drop_c", 0.8)
        self.ow_window = ow.get("window_minutes", 5) * 60
        self.ow_off = ow.get("off_minutes", 15) * 60
        self.ow_cooldown = ow.get("cooldown_minutes", 20) * 60

        self.ow_smart = bool(ow.get("smart_resume", True))
        self.ow_recover = ow.get("recover_c", 0.3)

        nw = cfg.get("not_warming") or {}
        self.nw_enabled = bool(nw.get("enabled", True))
        self.nw_after = nw.get("after_minutes", 60) * 60
        self.nw_rise = nw.get("min_rise_c", 0.3)
        self.warming = {}         # zid -> {"t", "temp", "target"} since it should be warming
        self.stalled = {}         # zid -> when the not warming alert was raised

        hum = cfg.get("humidity") or {}
        self.hum_enabled = bool(hum.get("enabled", True))
        self.hum_limit = hum.get("limit", 65)
        self.hum_after = hum.get("after_minutes", 120) * 60
        self.hum_limits = {}      # zid -> own limit, set from the dashboard
        self.humidity = {}        # zid -> last reading
        self.hum_since = {}       # zid -> when it went over its limit
        self.damp = {}            # zid -> when the humidity alert was raised

        ng = cfg.get("night_check") or {}
        self.ng_enabled = bool(ng.get("enabled", True))
        self.ng_low = ng.get("low", 16)
        self.ng_high = ng.get("high", 22)
        self.ng_from = ng.get("from_hour", 20)
        self.ng_until = ng.get("until_hour", 7)
        self.ng_rooms = None      # chosen on the dashboard, None = rooms named like a bedroom
        self.ng_since = {}        # zid -> ("cold" | "hot", since)
        self.ng_done = {}         # (zid, kind) -> the night it was reported
        self.ng_now = {}          # zid -> kind, for the dashboard

        self.max_temp = cfg.get("max_temperature")
        self.max_enabled = self.max_temp is not None

        self.history = collections.defaultdict(collections.deque)  # zid -> (ts, temp)
        self.window_until = {}    # zid -> ts when a hold (window or manual) ends
        self.hold_kind = {}       # zid -> "window" | "manual"
        self.hold_start = {}      # zid -> ts when the hold began
        self.hold_min = {}        # zid -> lowest temperature seen during the hold
        self.hold_warm = {}       # zid -> ts since the room has been recovering
        self.cooldown_until = {}  # zid -> ts before which detection is ignored
        self.last_cmd = {}        # zid -> (temperature, ts), dedupes writes
        self.failed = {}          # zid -> failed write waiting for retry
        self.saved_targets = {}   # zid -> target before the away setback, restored on return
        self.away_touched = set() # zones this controller changed when the house went away
        self.zone_off_now = {}    # zid -> heating currently switched off
        self.hold_confirmed = {}  # zid -> True once our hold was seen as "off" in the state
        self.write_failures = 0

        hb = cfg.get("heartbeat") or {}
        self.backup_path = (os.path.join(os.path.dirname(state_path), "backup.json")
                            if state_path else None)
        self.backup = None        # last result written by tado-tools, None = not set up
        self.backup_check = 0
        self.backup_told = False
        self.beat_url = str(hb.get("url") or "").strip()
        self.beat_every = max(1, hb.get("every_minutes", 5)) * 60
        self.beat_due = 0
        self.beat_failed = False

        self.lock = threading.RLock()  # tick and dashboard actions never overlap
        self.mode = "auto"        # presence override: auto | home | away
        self.paused = False       # observe only, no automatic decisions
        self.snapshot = {}        # zid -> (name, cur, target, heating)
        self.last_error = None
        self.status = {}
        self.state_path = state_path
        self.overrides = {}       # switches flipped from the dashboard, persisted
        self.setting_overrides = {}  # values saved from the dashboard, persisted
        self.load_runtime()
        self.notify.lock, self.notify.on_change = self.lock, self.save_runtime
        self.history_db = None
        if state_path and sqlite3:
            try:
                self.history_db = History(os.path.join(os.path.dirname(state_path), "history.db"))
            except sqlite3.Error as e:
                log.warning("graphs are off, cannot open the history database: %s", e)
        self.refresh_status()

    # -- helpers ------------------------------------------------------------ #
    def send(self, zid, temperature, reason, now, force=False, tries=0):
        """Write once per state change; never repeat the same command within
        10 min even if the bridge state lags (saves TRV radio/battery).
        Returns True if a write was issued. A failed write is logged and
        queued for retry; it never stops the other zones."""
        last = self.last_cmd.get(zid)
        if not force and last and last[0] == temperature and now - last[1] < 600:
            return False
        try:
            self.api.set_zone(zid, temperature, reason)
        except Exception as e:
            self.write_failures += 1
            self.last_error = str(e)
            self.failed[zid] = {"t": temperature, "r": reason,
                                "due": now + RETRY_SECONDS, "tries": tries + 1}
            log.warning("zone %s (%s) write failed: %s", zid, self.name(zid), e)
            return False
        self.failed.pop(zid, None)
        self.last_cmd[zid] = (temperature, now)
        return True

    def retry_failed(self, zones, now):
        for zid, f in list(self.failed.items()):
            if zid not in zones or now < f["due"]:
                continue
            if f["tries"] >= MAX_WRITE_TRIES:
                del self.failed[zid]
                log.error("zone %s (%s): giving up after %d failed writes",
                          zid, self.name(zid), f["tries"])
                self.notify.send("error", "Heating write failed",
                                 f"{self.name(zid)}: could not set {f['t']} ({f['r']}).",
                                 tags=["warning"], priority=4)
                continue
            self.send(zid, f["t"], f["r"] if f["r"].startswith("retry") else f"retry: {f['r']}", now, force=True,
                      tries=f["tries"])

    def name(self, zid):
        return self.names.get(zid, f"Zone {zid}")

    def start_hold(self, zid, kind, seconds, cur, now):
        self.window_until[zid] = now + seconds
        self.hold_kind[zid] = kind
        self.hold_start[zid] = now
        self.hold_min[zid] = cur
        self.hold_warm.pop(zid, None)
        self.hold_confirmed.pop(zid, None)

    def end_hold(self, zid, now):
        """Forget a hold and start the quiet period. Returns its kind."""
        self.window_until.pop(zid, None)
        for d in (self.hold_start, self.hold_min, self.hold_warm, self.hold_confirmed):
            d.pop(zid, None)
        self.cooldown_until[zid] = now + self.ow_cooldown
        self.history[zid].clear()
        return self.hold_kind.pop(zid, "window")

    def release(self, zid, target, reason, now, force=False):
        """Put a room back after a hold. The house may have left or come home
        while the room was held, so the target from before the setback is
        saved or restored here just as apply_home does for the other rooms."""
        if self.home:
            saved = self.saved_targets.pop(zid, None)
            self.away_touched.discard(zid)
            value = saved if saved is not None else RESUME_SCHEDULE
        elif self.away_temp == HEATING_OFF:
            self.away_touched.add(zid)     # stays off, switched on again on return
            value = HEATING_OFF
        elif target is not None and target <= self.away_temp:
            value = RESUME_SCHEDULE        # its own target is already low enough
        else:
            if target is not None:
                self.saved_targets[zid] = target
            self.away_touched.add(zid)
            value = self.away_temp
        done = self.send(zid, value, reason, now, force=force)
        self.save_runtime()
        return done

    def recovered(self, zid, cur, now):
        """Degrees the room has warmed since its lowest point, once that looks like
        a closed window, else None. With the heating off, only a closed window
        (or the sun) makes a room warm up again."""
        if cur is None:
            return None
        low = self.hold_min.get(zid)
        if low is None or cur < low:
            self.hold_min[zid] = low = cur
        if round(cur - low, 2) < self.ow_recover:
            self.hold_warm.pop(zid, None)
            return None
        since = self.hold_warm.setdefault(zid, now)
        if now - since < RECOVER_HOLD or now - self.hold_start.get(zid, 0) < MIN_HOLD:
            return None
        return cur - low

    def away_text(self):
        return "heating off" if self.away_temp == HEATING_OFF \
            else f"heating set to {self.away_temp}°C"

    def controlled(self, zones):
        if not self.only_zones:
            return zones
        return {k: v for k, v in zones.items() if k in self.only_zones}

    def apply_switch(self, key, on):
        if key == "open_window":
            self.ow_enabled = on
        elif key == "smart_resume":
            self.ow_smart = on
        elif key == "not_warming":
            self.nw_enabled = on
        elif key == "humidity":
            self.hum_enabled = on
        elif key == "night_check":
            self.ng_enabled = on
        elif key == "max_temp":
            if self.max_temp is None:
                raise ValueError("no max_temperature set in the config")
            self.max_enabled = on
        elif key == "notify":
            if not self.notify.enabled:
                raise ValueError("ntfy is not configured")
            self.notify.muted = not on
        elif key == "hold_push":
            if not self.notify.enabled:
                raise ValueError("ntfy is not configured")
            self.notify.hold = on
        elif key == "quiet":
            if not self.notify.enabled:
                raise ValueError("ntfy is not configured")
            self.notify.quiet = on
        elif key == "live":
            self.dry_run = not on
            self.api.dry_run = not on
            self.notify.dry_run = not on
        else:
            raise ValueError("unknown switch")

    # -- dashboard settings -------------------------------------------------- #
    def available_settings(self):
        keys = list(SETTINGS)
        if not self.presence:
            keys = [k for k in keys if not k.startswith("away_")]
        if not self.arrival_enabled:
            keys = [k for k in keys if k != "arrival_minutes"]
        if not self.notify.enabled:
            keys = [k for k in keys if not k.startswith("quiet_")]
        return keys

    def get_setting(self, key):
        return {"drop_c": self.ow_drop,
                "window_minutes": self.ow_window // 60,
                "off_minutes": self.ow_off // 60,
                "cooldown_minutes": self.ow_cooldown // 60,
                "away_after_minutes": self.presence.away_after // 60 if self.presence else None,
                "away_temperature": self.away_temp,
                "max_temperature": self.max_temp,
                "arrival_minutes": self.arrival_window // 60,
                "recover_c": self.ow_recover,
                "stall_minutes": self.nw_after // 60,
                "humidity_limit": self.hum_limit,
                "humidity_minutes": self.hum_after // 60,
                "quiet_from": self.notify.quiet_from, "quiet_until": self.notify.quiet_until,
                "night_low": self.ng_low, "night_high": self.ng_high,
                "night_from": self.ng_from, "night_until": self.ng_until}[key]

    def config_setting(self, key):
        ow, pres = self.cfg.get("open_window", {}), self.cfg.get("presence", {})
        ng = self.cfg.get("night_check") or {}
        qh = (self.cfg.get("notify") or {}).get("quiet_hours") or {}
        return {"drop_c": ow.get("drop_c", 0.8),
                "window_minutes": ow.get("window_minutes", 5),
                "off_minutes": ow.get("off_minutes", 15),
                "cooldown_minutes": ow.get("cooldown_minutes", 20),
                "away_after_minutes": pres.get("away_after_minutes", 20),
                "away_temperature": pres.get("away_temperature", HEATING_OFF),
                "max_temperature": self.cfg.get("max_temperature"),
                "arrival_minutes": (self.cfg.get("arrival") or {}).get("window_minutes", 90),
                "recover_c": ow.get("recover_c", 0.3),
                "stall_minutes": (self.cfg.get("not_warming") or {}).get("after_minutes", 60),
                "humidity_limit": (self.cfg.get("humidity") or {}).get("limit", 65),
                "humidity_minutes": (self.cfg.get("humidity") or {}).get("after_minutes", 120),
                "quiet_from": qh.get("from_hour", 22), "quiet_until": qh.get("until_hour", 7),
                "night_low": ng.get("low", 16), "night_high": ng.get("high", 22),
                "night_from": ng.get("from_hour", 20), "night_until": ng.get("until_hour", 7)}[key]

    def parse_setting(self, key, raw):
        label, unit, typ, lo, hi, _ = SETTINGS[key]
        try:
            v = float(str(raw).strip())
        except ValueError:
            raise ValueError(f"{label} must be a number")
        if key == "away_temperature" and v == 0:
            return 0
        if not lo <= v <= hi:
            extra = " (or 0 for heating off)" if key == "away_temperature" else ""
            raise ValueError(f"{label} must be between {lo:g} and {hi:g} {unit}{extra}")
        return int(round(v)) if typ is int else round(v, 2)

    def apply_setting(self, key, v):
        if v is None:                      # back to "not set" (max temperature only)
            if key == "max_temperature":
                self.max_temp, self.max_enabled = None, False
            return
        if key == "drop_c":
            self.ow_drop = v
        elif key == "window_minutes":
            self.ow_window = v * 60
            self.history.clear()           # old samples span the previous window
        elif key == "off_minutes":
            self.ow_off = v * 60
        elif key == "cooldown_minutes":
            self.ow_cooldown = v * 60
        elif key == "away_after_minutes":
            if self.presence:
                self.presence.away_after = v * 60
        elif key == "away_temperature":
            self.away_temp = v
        elif key == "arrival_minutes":
            self.arrival_window = v * 60
        elif key == "recover_c":
            self.ow_recover = v
        elif key == "stall_minutes":
            self.nw_after = v * 60
        elif key == "humidity_limit":
            self.hum_limit = v
        elif key == "humidity_minutes":
            self.hum_after = v * 60
        elif key.startswith("quiet_"):
            setattr(self.notify, key, v)
        elif key.startswith("night_"):
            setattr(self, "ng_" + key[6:], v)
        elif key == "max_temperature":
            if self.max_temp is None:
                self.max_enabled = True
            self.max_temp = v

    def change_settings(self, form):
        changes = {}
        for key in self.available_settings():
            raw = form.get(key, "")
            if str(raw).strip() == "":
                continue
            v = self.parse_setting(key, raw)
            if v != self.get_setting(key):
                changes[key] = v
        limits = dict(self.hum_limits)     # one optional humidity limit per room
        for zid in self.snapshot:
            raw = form.get(f"hum_{zid}")
            if raw is None:
                continue
            if str(raw).strip() == "":
                limits.pop(zid, None)      # emptied: follow the general limit again
            else:
                limits[zid] = self.parse_humidity(raw, self.name(zid))
        rooms_changed = limits != self.hum_limits
        # unticked boxes are not sent, so the form marks that it has the room list
        chosen = None
        if form.get("night_rooms"):
            chosen = [z for z in self.snapshot if form.get(f"night_{z}")]
            if set(chosen) == set(self.night_rooms()):
                chosen = None
        if not changes and not rooms_changed and chosen is None:
            return "No changes"
        if chosen is not None:
            self.ng_rooms = chosen
            log.info("dashboard: night check rooms now %s",
                     ", ".join(self.name(z) for z in chosen) or "none")
        if rooms_changed:
            self.hum_limits = limits
            log.info("dashboard: room humidity limits now %s",
                     {self.name(z): v for z, v in limits.items()} or "all general")
        for key, v in changes.items():     # all validated, now apply
            old = self.get_setting(key)
            self.apply_setting(key, v)
            self.setting_overrides[key] = v
            log.info("dashboard: setting %s %s -> %s", key, old, v)
        self.save_runtime()
        done = [SETTINGS[k][0].lower() + f" {v:g}" for k, v in changes.items()]
        return "Saved: " + ", ".join(done + (["room humidity limits"] if rooms_changed else [])
                                    + (["night check rooms"] if chosen is not None else []))

    @staticmethod
    def parse_humidity(raw, room):
        lo, hi = HUMIDITY_RANGE
        try:
            v = int(round(float(str(raw).strip())))
        except (ValueError, OverflowError):
            raise ValueError(f"{room} humidity limit must be a number")
        if not lo <= v <= hi:
            raise ValueError(f"{room} humidity limit must be between {lo} and {hi} %")
        return v

    def reset_settings(self):
        for key in list(self.setting_overrides):
            self.apply_setting(key, self.config_setting(key))
        self.setting_overrides.clear()
        self.hum_limits = {}
        self.ng_rooms = None
        self.save_runtime()
        log.info("dashboard: settings reset to config.yaml")

    def set_switch(self, key, on):
        self.apply_switch(key, on)
        self.overrides[key] = on
        self.save_runtime()

    def save_runtime(self):
        if not self.state_path:
            return
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({**self.overrides, "saved_targets": self.saved_targets,
                           "settings": self.setting_overrides,
                           "away_touched": sorted(self.away_touched),
                           "arriving_until": self.arriving_until,
                           "arriving_by": self.arriving_by,
                           "humidity_limits": self.hum_limits,
                           "night_rooms": self.ng_rooms,
                           "pushes": self.notify.queue,
                           "holds": {z: {"until": u, "start": self.hold_start.get(z, 0),
                                         "kind": self.hold_kind.get(z, "window")}
                                     for z, u in self.window_until.items()}}, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("could not save dashboard switches (kept in memory): %s", e)

    def load_runtime(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path) as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("ignoring unreadable %s: %s", self.state_path, e)
            return
        saved = data.get("saved_targets")
        if isinstance(saved, dict):
            self.saved_targets = {str(k): float(v) for k, v in saved.items()
                                  if isinstance(v, (int, float))}
        touched = data.get("away_touched")
        if isinstance(touched, list):
            self.away_touched = {str(z) for z in touched}
        until = data.get("arriving_until")
        if isinstance(until, (int, float)) and until > time.time():
            self.arriving_until = float(until)
            self.arriving_by = str(data.get("arriving_by") or "")[:30]
        limits = data.get("humidity_limits")
        if isinstance(limits, dict):
            for zid, raw in limits.items():
                try:
                    self.hum_limits[str(zid)] = self.parse_humidity(raw, f"Zone {zid}")
                except ValueError:
                    continue
        self.notify.restore(data.get("pushes"))
        rooms = data.get("night_rooms")
        if isinstance(rooms, list):
            self.ng_rooms = [str(z) for z in rooms]
        holds = data.get("holds")
        if isinstance(holds, dict):
            for zid, h in holds.items():
                try:
                    until, start = float(h["until"]), float(h.get("start", 0))
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                self.window_until[str(zid)] = until
                self.hold_start[str(zid)] = start
                self.hold_kind[str(zid)] = "manual" if h.get("kind") == "manual" else "window"
            if self.window_until:
                log.info("restored %d heating hold(s) from before the restart",
                         len(self.window_until))
        stored = data.get("settings")
        if isinstance(stored, dict):
            for key, raw in stored.items():
                if key in SETTINGS and key in self.available_settings():
                    try:
                        v = self.parse_setting(key, raw)
                    except ValueError:
                        continue
                    self.apply_setting(key, v)
                    self.setting_overrides[key] = v
            if self.setting_overrides:
                log.info("restored dashboard settings: %s", self.setting_overrides)
        for key, on in data.items():
            if key in SWITCH_LABELS and isinstance(on, bool):
                try:
                    self.apply_switch(key, on)
                    self.overrides[key] = on
                except ValueError:
                    pass
        if self.overrides:
            log.info("restored dashboard switches: %s", self.overrides)

    def refresh_status(self):
        """Immutable snapshot for the dashboard, so page loads never block."""
        now = time.time()
        zones, night_rooms = [], self.night_rooms()
        for zid, (name, cur, target, heating) in self.snapshot.items():
            until = self.window_until.get(zid)
            zones.append({
                "id": zid, "name": name, "cur": cur, "target": target,
                "heating": heating, "off": bool(self.zone_off_now.get(zid)),
                "hold": self.hold_kind.get(zid, "window") if until else None,
                "hold_left": max(0, int(until - now)) if until else None,
                "humidity": self.humidity.get(zid), "damp": zid in self.damp,
                "hum_limit": self.hum_limits.get(zid), "stalled": zid in self.stalled,
                "night": self.ng_now.get(zid), "night_room": zid in night_rooms})
        phones = []
        if self.presence:
            phones = [{"name": n, "seen_ago": int(now - t)}
                      for n, t in self.presence.last_seen.items()]
        self.status = {
            "updated": now, "mode": self.mode, "home": self.home,
            "arriving": ({"by": self.arriving_by, "left": int(self.arriving_until - now)}
                         if self.arriving_until > now else None),
            "arrival_enabled": self.arrival_enabled,
            "detected_home": self.detected_home, "paused": self.paused,
            "dry_run": self.dry_run, "switches": {
                "open_window": self.ow_enabled,
                "smart_resume": self.ow_smart,
                "not_warming": self.nw_enabled,
                "humidity": self.hum_enabled,
                "night_check": self.ng_enabled,
                "max_temp": self.max_enabled if self.max_temp is not None else None,
                "notify": (not self.notify.muted) if self.notify.enabled else None,
                "hold_push": self.notify.hold if self.notify.enabled else None,
                "quiet": self.notify.quiet if self.notify.enabled else None,
                "live": not self.dry_run},
            "waiting": self.notify.waiting(now),
            "overrides": sorted(self.overrides), "zones": zones, "phones": phones,
            "away_after_minutes": self.presence.away_after // 60 if self.presence else None,
            "settings": {k: self.get_setting(k) for k in self.available_settings()},
            "settings_changed": sorted(self.setting_overrides),
            "history": self.history_db is not None, "backup": self.backup,
            "error": self.last_error}

    # -- presence ------------------------------------------------------------ #
    def desired_home(self, now):
        if self.presence and now >= self.next_presence:
            self.next_presence = now + self.presence_every
            self.detected_home, self.seen_now = self.presence.check()
        if self.mode == "home":
            return True
        if self.mode == "away":
            return False
        if self.detected_home:
            self.arriving_until = 0      # a phone is on the WiFi: normal presence takes over
        elif now < self.arriving_until:
            return True                  # on the way home: keep the house warm
        return self.detected_home

    def apply_home(self, home, zones, now):
        forced = self.mode != "auto"
        self.home = home
        log.info("presence changed: %s%s", "HOME" if home else "AWAY",
                 " (forced from dashboard)" if forced else "")
        for zid, z in zones.items():
            if zid in self.window_until:
                continue  # the hold logic restores to the right state later
            if home:
                # only undo what this controller did: a room someone switched off
                # (or that was left alone) must not be switched on
                touched = zid in self.away_touched or zid in self.saved_targets
                saved = self.saved_targets.pop(zid, None)
                self.away_touched.discard(zid)
                if not touched:
                    continue
                # "-1" only re-enables heating and keeps the current target, so
                # put back the target the room had before the setback
                self.send(zid, saved if saved is not None else RESUME_SCHEDULE,
                          "arrived", now)
            else:
                if zone_off(z):
                    log.info("zone %s (%s) is switched off, leaving it", zid, self.name(zid))
                    continue
                target = zone_state(z)[1]
                if self.away_temp != HEATING_OFF and target is not None:
                    if target <= self.away_temp:
                        continue  # already at or below the setback, leave it
                    self.saved_targets.setdefault(zid, target)
                self.away_touched.add(zid)
                self.send(zid, self.away_temp, "left", now)
        self.save_runtime()
        if home and forced:
            self.notify.send("home", "Heating forced to HOME",
                             "Set from the dashboard, normal schedule.",
                             tags=["house"])
        elif home and not self.detected_home:
            self.notify.send("home", f"Preheating: {self.arriving_by or 'someone'} is on the way",
                             "Heating back on its normal schedule until a phone joins the WiFi, "
                             f"or {self.arrival_window // 60} min at most.", tags=["house"])
        elif home:
            who = " and ".join(self.seen_now) or "Someone"
            self.notify.send("home", f"{who} home",
                             "Heating back on its normal schedule.",
                             tags=["house"])
        else:
            if forced:
                title, text = "Heating forced to AWAY", f"Set from the dashboard, {self.away_text()}."
            else:
                title = "Everyone out"
                text = (f"No phones seen for {self.presence.away_after // 60} min, "
                        f"{self.away_text()}.")
            # a room still on a window hold has not warmed up again since it fell
            left = [self.name(z) for z in self.window_until if self.hold_kind.get(z) == "window"]
            if left:
                title += ", window may be open"
                text += " Check " + " and ".join(left) + "."
            self.notify.send("away", title, text, tags=["window" if left else "wave"],
                             priority=4 if left else 3)

    def handle_presence(self, zones, now):
        if not self.presence and self.mode == "auto":
            return
        home = self.desired_home(now)
        if home != self.home:
            self.apply_home(home, zones, now)

    # -- open window and manual holds ----------------------------------------- #
    def handle_window(self, zid, cur, target, heating, now, off=False):
        # someone switched the heating back on during our hold: leave it alone
        if zid in self.window_until:
            if off:
                self.hold_confirmed[zid] = True
            elif off is False and self.hold_confirmed.get(zid):
                kind = self.end_hold(zid, now)
                self.save_runtime()
                log.info("zone %s (%s): heating was switched back on during the %s hold, "
                         "leaving it", zid, self.name(zid), kind)
                return
        # a hold (open window or manual) is over: put the zone back
        if zid in self.window_until:
            rise = None
            if self.ow_smart and self.hold_kind.get(zid) == "window":
                rise = self.recovered(zid, cur, now)
            if rise is None and now < self.window_until[zid]:
                return
            early = now < self.window_until[zid]
            kind = self.end_hold(zid, now)
            reason = f"window closed: +{rise:.1f}C" if early else f"{kind} hold over"
            if self.release(zid, target, reason, now):
                back = "normal schedule" if self.home else self.away_text()
                what = (f"Room is warming up again (+{rise:.1f}°C), so the window looks closed"
                        if early else
                        "Open window period over" if kind == "window" else "Manual hold over")
                self.notify.send("window_closed", f"{self.name(zid)}: heating resumed",
                                 f"{what}, back to {back}.", tags=["fire"])
            return

        if not self.ow_enabled or cur is None:
            return

        if off:
            self.history[zid].clear()  # heating already off: nothing to protect, nothing to resume
            return

        h = self.history[zid]
        h.append((now, cur))
        while h and now - h[0][0] > self.ow_window:
            h.popleft()

        if now < self.cooldown_until.get(zid, 0):
            return
        if not self.home and self.away_temp == HEATING_OFF:
            return  # already off while away

        calling = heating == 1 or (target is not None and target > cur and not off)
        if not calling or len(h) < 2:
            return

        drop = max(t for _, t in h) - cur
        if drop >= self.ow_drop:
            self.start_hold(zid, "window", self.ow_off, cur, now)
            self.save_runtime()
            mins = self.ow_window // 60
            limit = f"{self.ow_off // 60} min"
            if self.send(zid, HEATING_OFF,
                         f"open window: -{drop:.1f}C in {mins} min", now):
                self.notify.send("window_open", f"{self.name(zid)}: window open?",
                                 f"Temperature fell {drop:.1f}°C in {mins} min. "
                                 + (f"Heating off until the room recovers, {limit} at most."
                                    if self.ow_smart else f"Heating off for {limit}."),
                                 tags=["window"], priority=4)

    # -- max temperature ------------------------------------------------------ #
    def handle_away_clamp(self, zid, target, now, off=False):
        """While away, a schedule change can raise a room's target again.
        Pull it back to the setback and remember the new value to restore."""
        if (self.home or self.away_temp == HEATING_OFF or target is None or off
                or zid in self.window_until or target <= self.away_temp):
            return
        self.saved_targets[zid] = target
        self.away_touched.add(zid)
        if self.send(zid, self.away_temp, f"target {target} above away setback", now):
            self.save_runtime()

    def handle_max(self, zid, target, heating, now):
        if (not self.max_enabled or target is None or not self.home
                or zid in self.window_until):
            return
        # only clamp while the zone is actively heating, so a zone that is
        # off with a preserved target is never switched back on
        if heating == 1 and target > self.max_temp:
            if self.send(zid, self.max_temp, f"target {target} above max", now):
                self.notify.send("max_temp", f"{self.name(zid)}: limited to {self.max_temp}°C",
                                 f"Target was {target}°C.", tags=["thermometer"])

    # -- alerts (never change the heating) ------------------------------------ #
    def not_warming(self, zid, cur, target, off, now):
        """True once when a room well below its target has not warmed up in time."""
        gap = None if cur is None or target is None else round(target - cur, 2)
        w = self.warming.get(zid)
        if (not self.nw_enabled or gap is None or off or zid in self.window_until
                or gap < (STALL_GAP_END if w else STALL_GAP)):
            self.warming.pop(zid, None)
            self.stalled.pop(zid, None)
            return False
        if w is None or w["target"] != target:
            self.warming[zid] = {"t": now, "temp": cur, "target": target}
            return False
        if cur < w["temp"]:
            w["temp"] = cur                # measure the rise from the lowest point
        elif round(cur - w["temp"], 2) >= self.nw_rise:
            w.update(t=now, temp=cur)      # it is warming, keep watching from here
            self.stalled.pop(zid, None)
            return False
        if now - w["t"] < self.nw_after or zid in self.stalled:
            return False
        self.stalled[zid] = now
        return True

    def too_humid(self, zid, hum, now):
        """True once when a room has been over its humidity limit for long enough."""
        limit = self.hum_limits.get(zid, self.hum_limit)
        if not self.hum_enabled or hum is None:
            self.hum_since.pop(zid, None)
            self.damp.pop(zid, None)
            return False
        if zid in self.damp:
            if hum < limit - 3:            # clearly dry again, allow a new alert
                self.damp.pop(zid)
                self.hum_since.pop(zid, None)
            return False
        if hum >= limit:
            self.hum_since.setdefault(zid, now)
        elif hum < limit - 1:
            self.hum_since.pop(zid, None)
        if hum < limit or now - self.hum_since[zid] < self.hum_after:
            return False
        self.damp[zid] = now
        return True

    def night_rooms(self):
        if self.ng_rooms is not None:
            return self.ng_rooms
        return [z for z, row in self.snapshot.items()
                if re.search(r"bedroom|nursery|['\u2019]s room", str(row[0]), re.I)]

    def night(self, now):
        """The date this night began, or None outside the night hours."""
        t = datetime.datetime.fromtimestamp(now)
        lo, hi = self.ng_from, self.ng_until
        inside = lo <= t.hour < hi if lo < hi else (t.hour >= lo or t.hour < hi)
        if not inside:
            return None
        return (t - datetime.timedelta(days=1) if lo >= hi and t.hour < hi else t).date()

    def handle_night(self, zones, now):
        """One push per room per night when a bedroom stays too cold or too hot."""
        tonight = self.night(now) if self.ng_enabled else None
        self.ng_now = {}
        if tonight is None:
            self.ng_since.clear()
            return
        found, watched = {"cold": [], "hot": []}, self.night_rooms()
        for zid, z in zones.items():
            cur, target, _ = zone_state(z)
            kind = None
            if zid in watched and cur is not None:
                kind = "cold" if cur < self.ng_low else "hot" if cur > self.ng_high else None
            if kind is None:
                self.ng_since.pop(zid, None)
                continue
            self.ng_now[zid] = kind
            if self.ng_since.get(zid, ("",))[0] != kind:
                self.ng_since[zid] = (kind, now)
            if now - self.ng_since[zid][1] < NIGHT_AFTER or self.ng_done.get((zid, kind)) == tonight:
                continue
            self.ng_done[(zid, kind)] = tonight
            how = ("heating is off" if zone_off(z) else
                   f"target {target:g}°C" if target is not None else "no target")
            found[kind].append((zid, f"{self.name(zid)} {cur:.1f}°C, {how}"))
        for kind, rooms in found.items():
            if not rooms:
                continue
            limit = f"below {self.ng_low:g}°C" if kind == "cold" else f"above {self.ng_high:g}°C"
            self.notify.send("night", f"{self.name(rooms[0][0])}: too {kind} tonight" if len(rooms) == 1
                             else f"{len(rooms)} bedrooms too {kind} tonight",
                             "\n".join(t for _, t in rooms)
                             + f"\nIt has been {limit} for {NIGHT_AFTER // 60} min.",
                             tags=["cold_face" if kind == "cold" else "hot_face"], priority=4)

    def check_backup(self, now):
        """Read what the nightly backup (tado-tools) reported and warn when it is overdue."""
        if not self.backup_path or now < self.backup_check:
            return
        self.backup_check = now + 600
        try:
            with open(self.backup_path) as f:
                data = json.load(f)
            good = float(data.get("ok") or 0)
            late = now - (good or float(data["since"])) > BACKUP_LATE
            self.backup = {"ok": good, "late": late, "error": str(data.get("error") or "")[:200]}
        except FileNotFoundError:
            self.backup = None
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("could not read the backup result: %s", e)
            return
        if late and not self.backup_told:
            self.notify.send("backup", "Backups are not working",
                             "No backup of the heating Pi has worked for 2 days. "
                             "See the dashboard for the reason.", tags=["floppy_disk"], priority=4)
        self.backup_told = late

    def handle_alerts(self, zones, now):
        self.check_backup(now)
        self.handle_night(zones, now)
        cold, damp = [], []
        for zid, z in zones.items():
            cur, target, _ = zone_state(z)
            hum = self.humidity[zid] = zone_humidity(z)
            if self.not_warming(zid, cur, target, zone_off(z), now):
                cold.append((zid, f"{self.name(zid)} {cur:.1f}°C, target {target:g}°C"))
            if self.too_humid(zid, hum, now):
                limit = self.hum_limits.get(zid, self.hum_limit)
                damp.append((zid, f"{self.name(zid)} {hum:.0f}% (limit {limit:g}%)"))
        # rooms that trip together share one push
        if cold:
            mins = self.nw_after // 60
            hint = ("Several rooms at once points at the boiler or its pressure."
                    if len(self.stalled) > 1 else
                    "Check the radiator, the valve and for an open window.")
            self.notify.send("not_warming",
                             f"{self.name(cold[0][0])}: not warming up" if len(cold) == 1
                             else f"{len(cold)} rooms not warming up",
                             "\n".join(t for _, t in cold)
                             + f"\nLess than {self.nw_rise:g}°C gained in {mins} min. {hint}",
                             tags=["cold_face"], priority=4)
        if damp:
            self.notify.send("humidity",
                             f"{self.name(damp[0][0])}: humidity high" if len(damp) == 1
                             else f"Humidity high in {len(damp)} rooms",
                             "\n".join(t for _, t in damp)
                             + f"\nOver the limit for {self.hum_after // 60} min. "
                               "Airing the room helps prevent mould.",
                             tags=["droplet"])

    # -- dashboard actions ---------------------------------------------------- #
    def arrive(self, who, now=None):
        """An "I'm on my way" message arrived (phone location automation). Returns a message."""
        with self.lock:
            now = now or time.time()
            who = "".join(c for c in str(who) if c.isprintable())[:30].strip() or "Someone"
            if not self.arrival_enabled:
                raise ValueError("arrival preheat is not enabled")
            if self.paused:
                return "ignored, automation is paused"
            if self.mode != "auto":
                return f"ignored, presence is forced to {self.mode}"
            if self.detected_home:
                self.arriving_until = 0
                return "ignored, the house is already home"
            self.arriving_until = now + self.arrival_window
            self.arriving_by = who
            log.info("arrival message from %s: preheating for up to %d min",
                     who, self.arrival_window // 60)
            self.save_runtime()
            zones = self.controlled(self.api.zones())
            if self.desired_home(now) != self.home:
                self.apply_home(True, zones, now)
            self.refresh_status()
            return f"preheating for {who}"

    def cancel_arrival(self, now=None):
        with self.lock:
            now = now or time.time()
            if not self.arriving_until:
                return "no preheat running"
            self.arriving_until = 0
            self.arriving_by = ""
            self.save_runtime()
            log.info("preheat cancelled")
            zones = self.controlled(self.api.zones())
            if self.desired_home(now) != self.home:
                self.apply_home(self.desired_home(now), zones, now)
            self.refresh_status()
            return "preheat cancelled"

    def web_action(self, f):
        """Run one dashboard action; returns a message. ValueError = bad input."""
        a = f.get("action", "")
        with self.lock:
            now = time.time()
            failures_before = self.write_failures
            if a == "mode":
                mode = f.get("mode", "")
                if mode not in MODES:
                    raise ValueError("unknown mode")
                self.mode = mode
                log.info("dashboard: presence mode set to %s", mode)
                zones = self.controlled(self.api.zones())
                home = self.desired_home(now)
                if home != self.home:
                    self.apply_home(home, zones, now)
                msg = f"Presence mode: {mode}"
            elif a == "toggle":
                key = f.get("name", "")
                on = f.get("value") == "1"
                self.set_switch(key, on)
                msg = f"{SWITCH_LABELS[key]}: {'on' if on else 'off'}"
                log.info("dashboard: %s", msg)
            elif a == "preheat":
                msg = "Preheat: " + self.arrive("Dashboard", now)
            elif a == "preheat_cancel":
                msg = self.cancel_arrival(now)
            elif a == "settings":
                msg = self.change_settings(f)
            elif a == "settings_reset":
                self.reset_settings()
                msg = "Settings reset to config.yaml"
            elif a == "pause":
                self.paused = f.get("value") == "1"
                log.info("dashboard: automation %s",
                         "paused" if self.paused else "resumed")
                msg = "Automation paused" if self.paused else "Automation resumed"
            elif a in ("resume", "off"):
                zid = f.get("zone", "")
                if zid not in self.snapshot:
                    raise ValueError("unknown room")
                cur, target = self.snapshot[zid][1:3]
                if a == "resume":
                    self.end_hold(zid, now)
                    self.release(zid, target, "manual resume", now, force=True)
                    msg = f"{self.name(zid)}: back to schedule"
                else:
                    try:
                        mins = int(f.get("minutes", "60"))
                    except ValueError:
                        raise ValueError("minutes must be a number")
                    if not 1 <= mins <= 720:
                        raise ValueError("minutes must be 1 to 720")
                    self.history[zid].clear()
                    self.start_hold(zid, "manual", mins * 60, cur, now)
                    self.save_runtime()
                    self.send(zid, HEATING_OFF, f"manual off {mins} min", now, force=True)
                    msg = f"{self.name(zid)}: off for {mins} min"
                log.info("dashboard: %s", msg)
            else:
                raise ValueError("unknown action")
            self.refresh_status()
            if self.write_failures != failures_before:
                n = self.write_failures - failures_before
                raise RuntimeError(f"{msg}, but {n} room write(s) failed: "
                                   f"{self.last_error} (retrying)")
            return msg

    # -- loop ---------------------------------------------------------------- #
    def tick(self):
        with self.lock:
            now = time.time()
            zones = self.controlled(self.api.zones())
            self.names.update({k: v.get("name") or f"Zone {k}" for k, v in zones.items()})
            self.snapshot = {k: (self.name(k),) + zone_state(v) for k, v in zones.items()}
            self.zone_off_now = {k: zone_off(v) for k, v in zones.items()}
            if self.paused:
                self.desired_home(now)  # keep phone sightings fresh, change nothing
            else:
                self.handle_presence(zones, now)
                for zid, z in zones.items():
                    cur, target, heating = zone_state(z)
                    off = self.zone_off_now.get(zid, False)
                    self.handle_window(zid, cur, target, heating, now, off)
                    self.handle_away_clamp(zid, target, now, off)
                    self.handle_max(zid, target, heating, now)
                self.retry_failed(zones, now)
            self.handle_alerts(zones, now)
            if self.history_db:
                self.history_db.add(
                    {k: (cur, target, self.humidity.get(k), heating == 1,
                         k in self.window_until and self.hold_kind.get(k) == "window")
                     for k, (_, cur, target, heating) in self.snapshot.items()}, self.home, now)
            self.refresh_status()

    def heartbeat(self, now):
        """Tell an outside service we are alive. It raises the alarm when this stops,
        which covers what we cannot report: no power, no internet, a dead SD card."""
        if not self.beat_url or now < self.beat_due:
            return
        self.beat_due = now + self.beat_every
        try:
            requests.get(self.beat_url, timeout=5).raise_for_status()
            if self.beat_failed:
                log.info("check in service reachable again")
            self.beat_failed = False
        except Exception as e:
            if not self.beat_failed:  # the address is private, keep it out of the log
                log.warning("check in failed: %s", type(e).__name__)
            self.beat_failed = True

    def run(self):
        poll = self.cfg.get("poll_seconds", 30)
        zones = {}
        while not zones:  # wait for TadoLocal to come up after boot
            try:
                zones = self.api.zones()
                if not zones:
                    log.warning("no zones parsed; raw /zones response: %s",
                                self.api.s.get(f"{self.api.url}/zones", timeout=10).text[:2000])
            except Exception as e:
                self.last_error = str(e)
                log.warning("TadoLocal not ready: %s", e)
            with self.lock:
                self.notify.flush()
            if not zones:
                time.sleep(poll)
        names = ", ".join(v.get("name") or k for k, v in zones.items())
        log.info("found %d zones: %s", len(zones), names)
        self.notify.send("start", "Heating controller started",
                         f"{len(zones)} rooms: {names}", tags=["white_check_mark"], priority=2)

        failures = 0
        while True:
            try:
                self.tick()
                self.last_error = None
                if failures >= ERROR_ALERT_AFTER:
                    self.notify.send("error", "Heating controller recovered",
                                     "Connection to the tado bridge is back.",
                                     tags=["white_check_mark"])
                failures = 0
                self.heartbeat(time.time())  # only after a good poll
            except Exception as e:  # keep running through bridge/API blips
                failures += 1
                self.last_error = str(e)
                log.warning("tick failed (%d): %s", failures, e)
                if failures == ERROR_ALERT_AFTER:
                    self.notify.send("error", "Heating controller can't reach tado",
                                     f"{failures} failed polls in a row: {e}",
                                     tags=["warning"], priority=4)
            with self.lock:
                self.notify.flush()
                self.refresh_status()
            time.sleep(poll)


# --------------------------------------------------------------------------- #
# Web dashboard
# --------------------------------------------------------------------------- #
CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{font:16px/1.35 system-ui,-apple-system,sans-serif;margin:0;background:#14171c;color:#e6e8eb;
  -webkit-text-size-adjust:100%;touch-action:manipulation}
main{max-width:640px;margin:0 auto;padding:10px 10px 40px}
h1{font-size:20px;margin:6px 2px 8px}h2{font-size:14px;margin:0 0 10px;color:#9aa4b2;
  text-transform:uppercase;letter-spacing:.04em}
.card{background:#1d2229;border-radius:14px;padding:14px;margin:10px 0}
.banner{padding:12px 14px;border-radius:12px;margin:8px 0;font-weight:600}
.warn{background:#5c4a12}.bad{background:#6b1f1f}.ok{background:#1f4d2e}
button,select{font:inherit;min-height:46px;border-radius:10px;border:0;color:#e6e8eb;background:#2f3a48;
  padding:0 14px;cursor:pointer}
button:active{filter:brightness(1.25)}
button.on{background:#2f6fed;font-weight:600}
button.wide{width:100%}
.row button{white-space:nowrap}
form{margin:0}
.status{display:flex;align-items:center;gap:10px;margin-bottom:12px}
.big{font-size:28px;font-weight:700}
.seg{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:8px}
.seg button{width:100%;padding:0 4px}
.room{border-top:1px solid #2a323c;padding:12px 0}.room:first-of-type{border-top:0;padding-top:0}
.room:last-child{padding-bottom:0}
.rh{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.rn{font-size:18px;font-weight:600}
.temps{text-align:right;white-space:nowrap}.now{font-size:24px;font-weight:700}
.act{display:grid;grid-template-columns:1fr 1.6fr;gap:8px;margin-top:10px}
.hold{display:grid;grid-template-columns:1fr auto;gap:6px}
.hold select{width:100%}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:8px 0;
  border-top:1px solid #2a323c}.row:first-of-type{border-top:0}
.phones{margin:0 0 10px}.phones div{display:flex;justify-content:space-between;padding:3px 0}
details summary{cursor:pointer;min-height:36px;display:flex;align-items:center;color:#9aa4b2;
  font-weight:600;font-size:14px;text-transform:uppercase;letter-spacing:.04em}
details table{width:100%;border-collapse:collapse;margin-top:6px}
details td{padding:6px 0;border-top:1px solid #2a323c}details td:last-child{text-align:right}
pre{font-size:12px;overflow-x:auto;white-space:pre-wrap;margin:8px 0 0;word-break:break-word}
.muted{color:#9aa4b2;font-size:14px}.pill{padding:3px 10px;border-radius:12px;background:#2f3a48;font-size:13px}
.hot{background:#7a3b12}
.srow{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:9px 0;
  border-top:1px solid #2a323c}.srow:first-of-type{border-top:0}
.top{display:flex;justify-content:space-between;align-items:center}
.top a{font-size:15px;font-weight:600;color:#8db4ff;text-decoration:none;padding:10px 4px}
.sin{display:flex;align-items:center;gap:6px;white-space:nowrap}
input[type=password],input[type=text]{font:inherit;width:100%;min-height:48px;border-radius:10px;border:0;
  background:#2a323c;color:#e6e8eb;padding:0 12px;margin:6px 0 12px}
.login{max-width:360px;margin:12vh auto 0;padding:0 14px}
.linkbtn{background:none;min-height:36px;padding:0 4px;color:#9aa4b2;text-decoration:underline}
input[type=checkbox]{width:26px;height:26px;margin:4px 0;accent-color:#2f6fed}
input[type=number]{font:inherit;width:92px;min-height:44px;border-radius:10px;border:0;
  background:#2a323c;color:#e6e8eb;padding:0 10px;text-align:right}
"""


def _t(v):
    try:
        return f"{float(v):.1f}°C"
    except (TypeError, ValueError):
        return "?"


def _ago(sec):
    if sec < 90:
        return "just now"
    return f"{sec // 60} min ago"


def render_page(st, msg, lines):
    e = html.escape
    out = ["<!doctype html><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
           "<meta name=theme-color content='#14171c'><meta name=apple-mobile-web-app-capable content=yes>"
           f"<title>Heating</title><style>{CSS}</style><main>",
           "<h1 class=top><span>Heating</span>"
           + ("<a href=/stats>Graphs and stats</a>" if st.get("history") else "") + "</h1>"]
    if msg:
        out.append(f"<div class='banner ok'>{e(msg)}</div>")
    if st.get("dry_run"):
        out.append("<div class='banner warn'>DRY RUN: decisions are logged, nothing is changed</div>")
    if st.get("paused"):
        out.append("<div class='banner warn'>Automation PAUSED: no automatic decisions are made</div>")
    if st.get("error"):
        out.append(f"<div class='banner bad'>Problem talking to tado: {e(str(st['error']))}</div>")

    wait = st.get("waiting")
    if wait:
        out.append(f"<div class=muted style='margin:0 0 10px'>{wait['n']} push{'es' if wait['n'] > 1 else ''} "
                   f"waiting, goes out at about {wait['at']}.</div>")

    b = st.get("backup")
    if b and b["late"]:
        out.append("<div class='banner bad'>No backup has worked for 2 days."
                   + (f"<div class=muted style='color:inherit;font-weight:400'>{e(b['error'])}</div>" if b["error"] else "")
                   + "</div>")

    # --- house ---
    forced = st.get("mode") != "auto"
    house = "HOME" if st.get("home") else "AWAY"
    out.append(f"<div class=card><div class=status><span class=big>{house}</span>"
               f"<span class=muted>{'forced from here' if forced else 'from phone presence'}</span></div>")
    if forced:
        out.append(f"<div class='muted phones'>Phones say: {'home' if st.get('detected_home') else 'away'}</div>")
    if st.get("phones"):
        out.append("<div class=phones>" + "".join(
            f"<div><span>{e(p['name'])}</span><span class=muted>seen {_ago(p['seen_ago'])}</span></div>"
            for p in st["phones"]) + "</div>")
        out.append(f"<div class='muted phones'>Away after {st['away_after_minutes']} min unseen.</div>")
    arr = st.get("arriving")
    if arr:
        out.append(f"<div class='banner warn'>Preheating: {e(arr['by'])} is on the way, "
                   f"{arr['left'] // 60 + 1} min left unless a phone joins the WiFi</div>"
                   "<form method=post action=/action><input type=hidden name=action value=preheat_cancel>"
                   "<button class=wide style='margin-bottom:8px'>Cancel preheat</button></form>")
    elif st.get("arrival_enabled") and not st.get("home") and st.get("mode") == "auto":
        out.append("<form method=post action=/action><input type=hidden name=action value=preheat>"
                   "<button class=wide style='margin-bottom:8px'>Start preheat now</button></form>")
    out.append("<div class=seg>")
    for m, label in (("auto", "Auto"), ("home", "Home"), ("away", "Away")):
        cls = " class=on" if st.get("mode") == m else ""
        out.append(f"<form method=post action=/action><input type=hidden name=action value=mode>"
                   f"<input type=hidden name=mode value={m}><button{cls}>{label}</button></form>")
    paused = st.get("paused")
    out.append("</div>"
               f"<form method=post action=/action><input type=hidden name=action value=pause>"
               f"<input type=hidden name=value value={'0' if paused else '1'}>"
               f"<button class=wide>{'Resume automation' if paused else 'Pause automation'}</button></form></div>")

    # --- rooms ---
    out.append("<div class=card><h2>Rooms</h2>")
    options = (("15", "15 min"), ("30", "30 min"), ("60", "1 hour"), ("120", "2 hours"),
               ("240", "4 hours"), ("480", "8 hours"))
    for z in st.get("zones", []):
        badge = ""
        if z["hold"]:
            label = "window hold" if z["hold"] == "window" else "manual hold"
            upto = "up to " if z["hold"] == "window" and st["switches"].get("smart_resume") else ""
            badge = f" <span class='pill hot'>{label}, {upto}{z['hold_left'] // 60 + 1} min left</span>"
        if z.get("off") and not z["hold"]:
            badge = " <span class=pill>heating off</span>"
        if z.get("stalled"):
            badge += " <span class='pill hot'>not warming up</span>"
        if z.get("damp"):
            badge += " <span class='pill hot'>humidity high</span>"
        if z.get("night"):
            badge += f" <span class='pill hot'>too {z['night']} for the night</span>"
        hum = f" \u00b7 {z['humidity']:.0f}%" if z.get("humidity") is not None else ""
        flame = " \U0001F525" if z["heating"] == 1 else ""
        zid = e(z["id"])
        opts = "".join(f"<option value={v}{' selected' if v == '60' else ''}>{t}</option>" for v, t in options)
        out.append(
            f"<div class=room><div class=rh><span class=rn>{e(str(z['name']))}{flame}</span>"
            f"<span class=temps><span class=now>{_t(z['cur'])}</span><br>"
            f"<span class=muted>target {_t(z['target'])}{hum}</span></span></div>"
            f"{('<div>' + badge + '</div>') if badge else ''}"
            f"<div class=act><form method=post action=/action><input type=hidden name=action value=resume>"
            f"<input type=hidden name=zone value='{zid}'><button class=wide>Resume</button></form>"
            f"<form class=hold method=post action=/action><input type=hidden name=action value=off>"
            f"<input type=hidden name=zone value='{zid}'><select name=minutes>{opts}</select>"
            f"<button>Off</button></form></div></div>")
    out.append("</div>")

    # --- switches ---
    out.append("<div class=card><h2>Switches</h2>")
    for key, label in SWITCH_LABELS.items():
        v = st.get("switches", {}).get(key)
        if v is None:
            continue
        ask = ""
        if key == "live" and not v:
            ask = " onsubmit=\"return confirm('Switch to live control? Decisions will be sent to your heating.')\""
        out.append(
            f"<div class=row><span>{label} <span class=pill>{'ON' if v else 'OFF'}</span></span>"
            f"<form method=post action=/action{ask}><input type=hidden name=action value=toggle>"
            f"<input type=hidden name=name value={key}><input type=hidden name=value value={'0' if v else '1'}>"
            f"<button>{'Turn off' if v else 'Turn on'}</button></form></div>")
    out.append("<div class=muted style='margin-top:8px'>Saved across restarts and override config.yaml. "
               "Delete runtime.json to go back to the config values.</div></div>")

    # --- settings (editable) ---
    cfg_ = st.get("settings") or {}
    if cfg_:
        changed = set(st.get("settings_changed") or [])
        rows = []
        for key, (label, unit, typ, lo, hi, step) in SETTINGS.items():
            if key not in cfg_:
                continue
            v = cfg_[key]
            val = "" if v is None else f"{v:g}"
            ph = " placeholder='not set'" if v is None else ""
            mark = " <span class=pill>changed</span>" if key in changed else ""
            note = ""
            mn = 0 if key == "away_temperature" else lo
            rows.append(
                f"<label class=srow><span>{e(label)}{mark}{note}</span>"
                f"<span class=sin><input type=number inputmode=decimal name={key} value='{val}'{ph} "
                f"min={mn:g} max={hi:g} step={step:g}><span class=muted>{e(unit)}</span></span></label>")
        if st.get("zones"):
            rows.append("<div class=muted style='margin-top:14px'>Humidity limit per room. "
                        "Leave empty to use the general limit.</div>")
        for z in st.get("zones", []):
            own = z.get("hum_limit")
            rows.append(
                f"<label class=srow><span>{e(str(z['name']))}</span>"
                f"<span class=sin><input type=number inputmode=numeric name='hum_{e(z['id'])}' "
                f"value='{'' if own is None else f'{own:g}'}' placeholder='{cfg_['humidity_limit']:g}' "
                f"min={HUMIDITY_RANGE[0]} max={HUMIDITY_RANGE[1]} step=1>"
                "<span class=muted>%</span></span></label>")
        if st.get("zones"):
            rows.append("<div class=muted style='margin-top:14px'>Rooms in the night check</div>"
                        "<input type=hidden name=night_rooms value=1>")
        for z in st.get("zones", []):
            rows.append(f"<label class=srow><span>{e(str(z['name']))}</span>"
                        f"<input type=checkbox name='night_{e(z['id'])}' value=1"
                        f"{' checked' if z.get('night_room') else ''}></label>")
        out.append(
            "<div class=card><details><summary>Settings</summary>"
            "<form method=post action=/action><input type=hidden name=action value=settings>"
            + "".join(rows) +
            "<button class='wide on' style='margin-top:10px'>Save settings</button></form>"
            "<form method=post action=/action style='margin-top:8px'>"
            "<input type=hidden name=action value=settings_reset>"
            "<button class=wide>Reset to config.yaml</button></form>"
            "<div class=muted style='margin-top:8px'>Saved across restarts and override config.yaml. "
            "Changes apply straight away.</div></details></div>")

    # --- log ---
    out.append("<div class=card><details><summary>Log (newest last)</summary><pre>"
               + e("\n".join(lines)) + "</pre></details></div>")
    updated = time.strftime("%H:%M:%S", time.localtime(st.get("updated", time.time())))
    if b and b["ok"]:
        out.append("<div class=muted>Last backup: "
                   + time.strftime("%a %d %b, %H:%M", time.localtime(b["ok"]))
                   + (" (the latest attempt failed)" if b["error"] else "") + "</div>")
    out.append(f"<div class=muted>Updated {updated}. Refreshes every 15 s. "
               "<form method=post action=/logout style=display:inline>"
               "<button class=linkbtn>Log out</button></form></div></main>"
               "<noscript><meta http-equiv=refresh content='15;url=/'></noscript>"
               # refresh in place (no page reload) so scroll position and open sections are kept;
               # skip while typing, a menu is open or the tab is hidden
               "<script>var dirty=0;document.addEventListener('input',function(){dirty=1});"
               "function busy(){var a=document.activeElement;"
               "return dirty||document.hidden||(a&&(a.tagName=='SELECT'||a.tagName=='INPUT'))}"
               "setInterval(function(){if(busy())return;"
               "fetch('/',{credentials:'same-origin',cache:'no-store'})"
               ".then(function(r){if(r.redirected){location.href='/login';throw 0}"
               "if(!r.ok)throw 0;return r.text()})"
               ".then(function(t){if(busy())return;"
               "var n=new DOMParser().parseFromString(t,'text/html').querySelector('main'),"
               "m=document.querySelector('main');if(!n||!m)return;"
               "var o=[].map.call(m.querySelectorAll('details'),function(x){return x.open}),"
               "y=window.scrollY;m.innerHTML=n.innerHTML;"
               "[].forEach.call(m.querySelectorAll('details'),function(x,i){x.open=!!o[i]});"
               "window.scrollTo(0,y)}).catch(function(){})},15000)</script>")
    return "".join(out)


# --------------------------------------------------------------------------- #
# Graphs and stats page
# --------------------------------------------------------------------------- #
STATS_CSS = """
main{max-width:1080px}
.seg a{display:flex;align-items:center;justify-content:center;min-height:46px;border-radius:10px;
  background:#2f3a48;color:#e6e8eb;text-decoration:none}
.seg a.on{background:#2f6fed;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:14px}
.tiles b{display:block;font-size:24px;font-weight:700}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(330px,100%),1fr));gap:10px}
.grid .card{margin:0}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin:12px 2px}
.legend span{display:flex;align-items:center;gap:6px}
.chart{position:relative;margin-top:8px;touch-action:pan-y}
.chart svg{display:block;width:100%;height:auto}
.chart text{fill:#9aa4b2;font-size:11px}
.tip{position:absolute;top:0;pointer-events:none;background:#0e1014;border:1px solid #3a4452;
  border-radius:8px;padding:6px 10px;font-size:13px;white-space:nowrap;display:none;z-index:2}
.tip b{font-size:15px}
.scroll{overflow-x:auto}
table.st{width:100%;border-collapse:collapse;font-size:14px}
table.st th{color:#9aa4b2;font-weight:600;text-align:right;padding:6px 0 6px 8px;vertical-align:bottom}
table.st td{border-top:1px solid #2a323c;text-align:right;padding:9px 0 9px 8px;white-space:nowrap;
  font-variant-numeric:tabular-nums}
table.st th:first-child,table.st td:first-child{text-align:left;padding-left:0;white-space:normal}
.csv{display:inline-block;color:#8db4ff;padding:10px 2px}
"""
C_TEMP, C_HEAT, C_TARGET, C_GRID, C_HOLD = "#3987e5", "#d95926", "#9aa4b2", "#2a323c", "#46505e"
STATS_JS = """
document.querySelectorAll('.chart').forEach(function(c){
 var d=JSON.parse(c.dataset.p),svg=c.querySelector('svg'),hair=c.querySelector('.hair'),
 tip=c.querySelector('.tip'),W=svg.viewBox.baseVal.width;if(!d.length)return;
 function hide(){tip.style.display='none';if(hair)hair.style.display='none'}
 function show(ev){var r=svg.getBoundingClientRect(),x=(ev.clientX-r.left)*W/r.width,b=d[0];
  d.forEach(function(p){if(Math.abs(p[0]-x)<Math.abs(b[0]-x))b=p});
  tip.textContent='';var h=document.createElement('b');h.textContent=b[1];tip.appendChild(h);
  b.slice(2).forEach(function(t){var l=document.createElement('div');l.textContent=t;tip.appendChild(l)});
  tip.style.display='block';if(hair){hair.style.display='';hair.setAttribute('x1',b[0]);hair.setAttribute('x2',b[0])}
  var px=b[0]*r.width/W,w=tip.offsetWidth;
  tip.style.left=Math.max(0,Math.min(r.width-w,px>r.width/2?px-w-10:px+10))+'px'}
 c.addEventListener('pointerdown',show);c.addEventListener('pointermove',show);
 c.addEventListener('pointerleave',function(e){if(e.pointerType=='mouse')hide()});
 document.addEventListener('pointerdown',function(e){if(!c.contains(e.target))hide()})});
"""


def _hours(secs):
    h = secs / 3600
    return f"{h:.0f} h" if h >= 10 else f"{h:.1f} h" if h >= 1 else f"{secs / 60:.0f} min"


def _when(ts, days):
    return time.strftime({1: "%H:%M", 7: "%a %d %b, %H:%M", 30: "%a %d %b"}[days], time.localtime(ts))


def _time_ticks(start, now, days):
    """(timestamp, label) at round local times."""
    d = datetime.datetime.fromtimestamp(start).replace(hour=0, minute=0, second=0, microsecond=0)
    step = datetime.timedelta(hours=6) if days == 1 else datetime.timedelta(days=1 if days == 7 else 7)
    if days == 30:
        d -= datetime.timedelta(days=d.weekday())  # Mondays
    out = []
    while d.timestamp() <= now:
        if d.timestamp() >= start:
            out.append((d.timestamp(), d.strftime("%H:%M" if days == 1 else "%a" if days == 7 else "%d %b")))
        d += step
    return out


def _chart(inner, w, h, points, label, hair=None):
    line = (f"<line class=hair style='display:none' y1={hair[0]} y2={hair[1]} stroke='#e6e8eb' "
            "stroke-width=1 stroke-opacity=.6 />") if hair else ""
    data = html.escape(json.dumps(points, separators=(",", ":")), quote=True)
    return (f'<div class=chart data-p="{data}"><svg viewBox="0 0 {w} {h}" role=img '
            f'aria-label="{html.escape(label, quote=True)}">{inner}{line}</svg><div class=tip></div></div>')


def _room_chart(rows, days, now, lo, hi, name, full):
    W, H, left, right, top, base, strip = 344, 158, 26, 6, 8, 112, 14
    start, step = now - days * 86400, RANGES[days][1]
    x = lambda t: left + (min(max(t, start), now) - start) / (now - start) * (W - left - right)
    y = lambda v: base - (v - lo) / (hi - lo) * (base - top)
    out = []
    for r in rows:                                          # open window holds behind everything
        if r[6] and days < 30:                              # a whole day of shading would mislead
            out.append(f"<rect x={x(r[0]):.1f} y={top} width={max(1, x(r[0] + step) - x(r[0])):.1f} "
                       f"height={base - top} fill='{C_HOLD}' />")
    jump = max(1, round((hi - lo) / 4))
    for v in range(int(lo), int(hi) + 1, jump):
        out.append(f"<line x1={left} x2={W - right} y1={y(v):.1f} y2={y(v):.1f} stroke='{C_GRID}' />"
                   f"<text x={left - 5} y={y(v) + 4:.1f} text-anchor=end>{v}°</text>")
    for t, lab in _time_ticks(start, now, days):
        if x(t) < W - 20:
            out.append(f"<line x1={x(t):.1f} x2={x(t):.1f} y1={top} y2={base + 4 + strip} stroke='{C_GRID}' />"
                       f"<text x={x(t):.1f} y={H - 6} text-anchor=middle>{lab}</text>")

    def path(col):                                          # break the line where data is missing
        d, prev = [], None
        for r in rows:
            if r[col] is None:
                prev = None
                continue
            joined = prev is not None and r[0] - prev <= 2.5 * step
            d.append(f"{'L' if joined else 'M'}{x(r[0] + step / 2):.1f} {y(r[col]):.1f}")
            prev = r[0]
        return "".join(d)
    if days == 30:                                          # one point a day: show its range too
        ok = [r for r in rows if r[8] is not None]
        if len(ok) > 1:
            pts = ([f"{x(r[0] + step / 2):.1f},{y(r[9]):.1f}" for r in ok]
                   + [f"{x(r[0] + step / 2):.1f},{y(r[8]):.1f}" for r in reversed(ok)])
            out.append(f"<polygon points='{' '.join(pts)}' fill='{C_TEMP}' fill-opacity=.22 />")
    for r in rows:                                          # strip: share of time spent heating
        share = r[5] / r[4] if r[4] else 0
        if share > 0.02:
            bar = max(2, strip * min(1, share / full))
            out.append(f"<rect x={x(r[0]):.1f} y={base + 4 + strip - bar:.1f} "
                       f"width={max(1, x(r[0] + step) - x(r[0]) - (2 if days == 30 else 0)):.1f} height={bar:.1f} fill='{C_HEAT}' />")
    out.append(f"<path d='{path(2)}' fill=none stroke='{C_TARGET}' stroke-width=1.5 stroke-dasharray='4 3' />"
               f"<path d='{path(1)}' fill=none stroke='{C_TEMP}' stroke-width=2 stroke-linejoin=round "
               "stroke-linecap=round />")
    points = []
    for r in rows:
        p = [round(x(r[0] + step / 2), 1), _when(r[0], days)]
        if r[1] is not None and days == 30:
            p.append(f"Average {r[1]:.1f}°C, from {r[8]:.1f} to {r[9]:.1f}°C")
        elif r[1] is not None:
            p.append(f"{r[1]:.1f}°C, target " + (f"{r[2]:.1f}°C" if r[2] is not None else "none"))
        if r[4]:
            p.append(f"Heating {100 * r[5] / r[4]:.0f}% of the time")
        if r[3] is not None:
            p.append(f"Humidity {r[3]:.0f}%")
        if r[6]:
            p.append("Had an open window hold" if days == 30 else "Open window hold")
        points.append(p)
    return _chart("".join(out), W, H, points, f"{name}: temperature, target and heating", (top, base + 4 + strip))


def _day_chart(daily, days):
    W, H, left, right, top, base = 344, 130, 26, 6, 10, 104
    top_v = max([v for _, v in daily if v] + [1])
    jump = next(j for j in (1, 2, 3, 4, 6) if top_v / j <= 4 or j == 6)
    hi = min(24, jump * -(-top_v // jump))
    y = lambda v: base - v / hi * (base - top)
    slot = (W - left - right) / len(daily)
    out, points, v = [], [], 0
    while v <= hi:
        out.append(f"<line x1={left} x2={W - right} y1={y(v):.1f} y2={y(v):.1f} stroke='{C_GRID}' />"
                   f"<text x={left - 5} y={y(v) + 4:.1f} text-anchor=end>{v:g}</text>")
        v += jump
    for i, (d, val) in enumerate(daily):
        mid = left + slot * (i + .5)
        w = min(24, slot - 2)
        if val:
            h = base - y(val)
            r = min(4, w / 2, h)
            out.append(f"<path d='M{mid - w / 2:.1f} {base}v{r - h:.1f}q0 {-r:.1f} {r:.1f} {-r:.1f}h{w - 2 * r:.1f}"
                       f"q{r:.1f} 0 {r:.1f} {r:.1f}v{h - r:.1f}z' fill='{C_HEAT}' />")
        if days == 7 or d.weekday() == 0:
            edge = days == 30 and mid > W - 24
            out.append(f"<text x={W - 2 if edge else round(mid, 1)} y={H - 8} text-anchor={'end' if edge else 'middle'}>{d.strftime('%a' if days == 7 else '%d %b')}</text>")
        points.append([round(mid, 1), d.strftime("%a %d %b"),
                       "No data" if val is None else f"{_hours(val * 3600)} of heating"])
    return _chart("".join(out), W, H, points, "Hours of heating per day")


def render_stats(db, names, days, now):
    e = html.escape
    data = db.series(days, now)
    house = data.pop(History.HOUSE, [])
    if days == 30:  # leave out the cut off first day
        data = {z: [r for r in rows if r[0] >= now - days * 86400] or rows for z, rows in data.items()}
    order = [z for z in names if z in data] + sorted(z for z in data if z not in names)
    out = ["<!doctype html><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
           "<meta name=theme-color content='#14171c'>"
           f"<title>Heating stats</title><style>{CSS}{STATS_CSS}</style><main>"
           "<h1 class=top><span>Graphs and stats</span><a href=/>Dashboard</a></h1><div class=seg>"
           + "".join(f"<a href='/stats?days={d}'{' class=on' if d == days else ''}>{lab}</a>"
                     for d, (lab, _) in RANGES.items()) + "</div>"]
    if not order:
        out.append("<div class=card>Nothing recorded yet. The first points appear about 5 minutes after "
                   "the controller starts.</div></main>")
        return "".join(out)
    holds, warm = db.holds(days, now), db.warm_up(now)
    secs = sum(r[4] for r in house)
    heat = sum(r[5] for r in house)
    away = sum(r[4] * (1 - r[7]) for r in house)
    first = min(rows[0][0] for rows in data.values())
    out.append("<div class=card><h2>House</h2><div class=tiles>"
               f"<div><b>{_hours(heat)}</b><span class=muted>heating on, in any room</span></div>"
               f"<div><b>{100 * heat / secs if secs else 0:.0f}%</b><span class=muted>of the time</span></div>"
               f"<div><b>{_hours(away)}</b><span class=muted>house on away</span></div>"
               f"<div><b>{sum(holds.values())}</b><span class=muted>open window holds</span></div></div>")
    if first > now - days * 86400 + 2 * RANGES[days][1]:
        out.append(f"<div class=muted style='margin-top:12px'>Recording since {_when(first, 7)}.</div>")
    if days > 1:
        out.append("<h2 style='margin:18px 0 0'>Hours of heating per day</h2>"
                   "<div style='max-width:460px'>" + _day_chart(db.daily(days, now), days) + "</div>")
    out.append("</div><div class='legend muted'>"
               f"<span><svg width=20 height=8><line x1=0 x2=20 y1=4 y2=4 stroke='{C_TEMP}' stroke-width=2 /></svg>Temperature</span>"
               f"<span><svg width=20 height=8><line x1=0 x2=20 y1=4 y2=4 stroke='{C_TARGET}' stroke-width=1.5 stroke-dasharray='4 3' /></svg>Target</span>"
               f"<span><svg width=12 height=12><rect width=12 height=12 fill='{C_HEAT}' /></svg>Heating</span>"
               + (f"<span><svg width=12 height=12><rect width=12 height=12 fill='{C_TEMP}' fill-opacity=.3 /></svg>"
                  "Low to high</span>" if days == 30 else
                  f"<span><svg width=12 height=12><rect width=12 height=12 fill='{C_HOLD}' /></svg>Window hold</span>")
               + "</div>")
    vals = [v for z in order for r in data[z] for v in (r[8], r[9], r[2]) if v is not None] or [15, 22]
    lo, hi = int(min(vals)), int(max(vals)) + 1             # one scale, so rooms compare fairly
    # a day is never spent heating flat out, so scale that strip to the busiest day
    full = max([r[5] / r[4] for z in order for r in data[z] if r[4]] + [0.05]) if days == 30 else 1
    cards, table = [], []
    for z in order:
        rows, name = data[z], str(names.get(z, f"Zone {z}"))
        temps = [r[1] for r in rows if r[1] is not None]
        ends = [v for r in rows for v in (r[8], r[9]) if v is not None]
        hums = [r[3] for r in rows if r[3] is not None]
        on = sum(r[5] for r in rows)
        avg = f"{sum(temps) / len(temps):.1f}°C" if temps else "?"
        rng = f"{min(ends):.1f} to {max(ends):.1f}°C" if ends else "no readings"
        cards.append(f"<div class=card><div class=rh><span class=rn>{e(name)}</span>"
                     f"<span class=muted>{rng}</span></div>"
                     + _room_chart(rows, days, now, lo, hi, name, full)
                     + "<div class=muted style='margin-top:6px'>Time to warm 1°C: "
                     + (f"about {_hours(warm[z] * 60)}" if z in warm else "still learning") + "</div></div>")
        table.append(f"<tr><td>{e(name)}<td>{avg}<td>{_hours(on)}"
                     f"<td>{f'{sum(hums) / len(hums):.0f}%' if hums else '?'}"
                     f"<td>{holds.get(z, 0)}<td>{_hours(warm[z] * 60) if z in warm else '?'}</tr>")
    slow = ""
    if warm:
        z = max((z for z in warm), key=warm.get)
        slow = (f"<div style='margin-top:12px'>Slowest to warm: <b>{e(str(names.get(z, z)))}</b>. If the house "
                f"has cooled by 2°C, that room needs about <b>{_hours(warm[z] * 120)}</b> of preheating.</div>")
    out.append("<div class=grid>" + "".join(cards) + "</div>"
               "<div class=card><h2>By room</h2><div class=scroll><table class=st><tr><th>Room<th>Average"
               "<th>Heat<th>Humid<th>Holds<th>+1°C</tr>" + "".join(table) + "</table></div>"
               + slow + "<div class=muted style='margin-top:10px'>Holds are open window holds. +1°C is the usual "
               "time to warm by one degree over the last 14 days, shown after three good warm ups.</div>"
               f"<a class=csv href='/history.csv?days={days}'>Download {RANGES[days][0]} as CSV</a></div>"
               f"</main><script>{STATS_JS}</script>")
    return "".join(out)


def render_login(error=""):
    note = f"<div class='banner bad'>{html.escape(error)}</div>" if error else ""
    return ("<!doctype html><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Heating login</title><style>{CSS}</style>"
            "<div class=login><h1>Heating</h1>" + note +
            "<form method=post action=/login class=card>"
            "<input type=text name=username value=heating autocomplete=username "
            "style='position:absolute;left:-9999px' tabindex=-1 aria-hidden=true>"
            "<label class=muted for=pw>Password</label>"
            "<input type=password id=pw name=password autocomplete=current-password "
            "autofocus required>"
            "<button class='wide on'>Log in</button></form></div>")


SESSION_COOKIE = "tado_session"
SESSION_DAYS = 30
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 300


def make_handler(ctl, password):
    expected = password.encode()
    # stateless sessions: "expiry.signature", signed with a key derived from the password,
    # so they survive restarts and all die if the password changes
    key = hashlib.sha256(b"tado-aa-session|" + expected).digest()
    fails = {}  # client ip -> (consecutive failures, locked until)

    def sign(expiry):
        return hmac.new(key, str(expiry).encode(), hashlib.sha256).hexdigest()

    def new_token():
        expiry = int(time.time()) + SESSION_DAYS * 86400
        return f"{expiry}.{sign(expiry)}"

    def token_ok(token):
        try:
            expiry, _, sig = token.partition(".")
            return int(expiry) > time.time() and hmac.compare_digest(sig, sign(int(expiry)))
        except Exception:
            return False

    class Handler(BaseHTTPRequestHandler):
        server_version = "tado-aa-local"

        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

        def _cookie(self):
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == SESSION_COOKIE:
                    return value
            return ""

        def _authed(self):
            if token_ok(self._cookie()):
                return True
            # HTTP basic is still accepted for scripts (curl -u x:password), but never challenged,
            # so browsers get the login page instead of the native popup
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                pw = base64.b64decode(header[6:]).decode().partition(":")[2]
            except Exception:
                return False
            return hmac.compare_digest(pw.encode(), expected)

        def _reply(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _deny(self, page=False):
            if page:
                return self._reply(303, extra=[("Location", "/login")])
            self._reply(401, b"login required")

        def _set_cookie(self, value, max_age):
            return ("Set-Cookie", f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; "
                                  f"SameSite=Strict; Max-Age={max_age}")

        def _login(self):
            ip = self.client_address[0]
            count, locked = fails.get(ip, (0, 0))
            now = time.time()
            if locked > now:
                wait = int(locked - now) + 1
                return self._reply(429, render_login(f"Too many attempts. Try again in {wait} s.")
                                   .encode(), "text/html; charset=utf-8")
            length = min(int(self.headers.get("Content-Length", "0") or 0), 2048)
            form = parse_qs(self.rfile.read(length).decode(errors="replace"))
            pw = (form.get("password") or [""])[0]
            if hmac.compare_digest(pw.encode(), expected):
                fails.pop(ip, None)
                log.info("dashboard login from %s", ip)
                return self._reply(303, extra=[
                    ("Location", "/"), self._set_cookie(new_token(), SESSION_DAYS * 86400)])
            count += 1
            log.warning("dashboard login failed from %s (%d)", ip, count)
            if count >= LOGIN_MAX_FAILS:
                fails[ip] = (0, now + LOGIN_LOCK_SECONDS)
            else:
                fails[ip] = (count, 0)
            time.sleep(1)  # slow guessing down
            self._reply(401, render_login("Wrong password.").encode(), "text/html; charset=utf-8")

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/login":
                if self._authed():
                    return self._reply(303, extra=[("Location", "/")])
                return self._reply(200, render_login().encode(), "text/html; charset=utf-8")
            if not self._authed():
                return self._deny(page=u.path in ("/", "/stats"))
            if u.path == "/":
                msg = unquote(parse_qs(u.query).get("m", [""])[0])[:200]
                page = render_page(ctl.status, msg, RING.lines(150))
                self._reply(200, page.encode(), "text/html; charset=utf-8")
            elif u.path == "/api/status":
                self._reply(200, json.dumps(ctl.status).encode(), "application/json")
            elif u.path in ("/stats", "/history.csv") and ctl.history_db:
                try:
                    days = int(parse_qs(u.query).get("days", ["1"])[0])
                except ValueError:
                    days = 1
                days = days if days in RANGES else 1
                now = time.time()
                try:
                    if u.path == "/stats":
                        body = render_stats(ctl.history_db, ctl.names, days, now)
                        return self._reply(200, body.encode(), "text/html; charset=utf-8")
                    body = ctl.history_db.csv(ctl.names, days, now)
                except sqlite3.Error as ex:
                    log.warning("could not read history: %s", ex)
                    return self._reply(500, b"could not read the history database")
                self._reply(200, body.encode("utf-8-sig"), "text/csv; charset=utf-8", extra=[
                    ("Content-Disposition", f"attachment; filename=heating_{days}_days.csv")])
            elif u.path == "/log":
                self._reply(200, ("\n".join(RING.lines(300)) + "\n").encode())
            else:
                self._reply(404, b"not found")

        def do_POST(self):
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != self.headers.get("Host"):
                return self._reply(403, b"cross origin request refused")
            path = urlparse(self.path).path
            if path == "/login":
                return self._login()
            if path == "/logout":
                return self._reply(303, extra=[("Location", "/login"), self._set_cookie("", 0)])
            if not self._authed():
                return self._deny()
            if path != "/action":
                return self._reply(404, b"not found")
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 4096)
                form = {k: v[0] for k, v in
                        parse_qs(self.rfile.read(length).decode(),
                                 keep_blank_values=True).items()}
                msg = ctl.web_action(form)
            except ValueError as ex:
                msg = f"Rejected: {ex}"
            except Exception as ex:
                log.warning("dashboard action failed: %s", ex)
                msg = f"Failed: {ex}"
            self._reply(303, extra=[("Location", "/?m=" + quote(msg))])

    return Handler


def start_web(ctl, cfg):
    cfg = cfg or {}
    if not cfg.get("enabled"):
        return None
    password = str(cfg.get("password") or "")
    if not password:
        log.error("web dashboard disabled: set web.password in the config")
        return None
    try:
        httpd = ThreadingHTTPServer((cfg.get("bind", "0.0.0.0"), cfg.get("port", 8080)),
                                    make_handler(ctl, password))
    except OSError as e:
        log.error("web dashboard disabled: %s", e)
        return None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info("web dashboard on port %s", httpd.server_address[1])
    return httpd


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    with open(path) as f:
        cfg = yaml.safe_load(f)
    logging.basicConfig(level=cfg.get("log_level", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger().addHandler(RING)
    ctl = Controller(cfg, os.path.join(os.path.dirname(os.path.abspath(path)), "runtime.json"))
    start_web(ctl, cfg.get("web"))
    start_arrival(ctl, cfg.get("arrival"))
    ctl.run()


if __name__ == "__main__":
    main()
