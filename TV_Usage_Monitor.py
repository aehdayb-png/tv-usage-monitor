"""
TV Usage Monitor (GUI) - for a PlayStation gaming shop. Runs on a Windows PC.
The TVs need no software. Checks each TV every few seconds (ping or TCP port),
logs ON/OFF sessions, and shows:
  - live status, a running "On for" clock and "Last online" time per TV
  - session countdown timers with an alert when time is up
  - hours and estimated revenue per day, with a price per hour for each TV
  - warnings when a TV is on without a timer, and an optional forced sleep
    (Android TV over ADB) so a TV only stays awake while a timer is running
  - an events log (timers started/cleared, unpaid time, sleep commands)
  - a full session log you can export to CSV

Run:    pip install -r requirements.txt   (adb-shell, only needed for auto-sleep)
        python TV_Usage_Monitor.py        (Python 3.8+)
Build:  pip install pyinstaller
        pyinstaller --onefile --noconsole --name TVUsageMonitor TV_Usage_Monitor.py
Data is stored in %APPDATA%\\TVUsageMonitor (config.json, usage.db, timers.json).
"""
import csv
import email.utils
import glob
import hashlib
import hmac
import ipaddress
import json
import math
import os
import platform
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:  # optional: needed only for "put the TV to sleep" (Android TV over ADB)
    from adb_shell.adb_device import AdbDeviceTcp
    from adb_shell.auth.keygen import keygen
    from adb_shell.auth.sign_pythonrsa import PythonRSASigner
    ADB_OK = True
except Exception:  # pragma: no cover
    ADB_OK = False

APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "TVUsageMonitor")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
TIMERS_FILE = os.path.join(APP_DIR, "timers.json")
ADB_KEY = os.path.join(APP_DIR, "adbkey")
DB_FILE = os.path.join(APP_DIR, "usage.db")
FMT = "%Y-%m-%d %H:%M:%S"
FONT = "Segoe UI"
BUILD = "dev"  # replaced with the build number by the build workflow
SINGLE_PORT = 47653  # local port used to allow only one copy of the app
LOG_FILE = os.path.join(APP_DIR, "app.log")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_CFG = {"tvs": [], "check": "ping", "tcp_port": 8001, "interval": 10, "fails": 3,
               "rate": 10.0, "currency": "SAR",
               "require_timer": False, "force_sleep": False, "grace": 60,
               "tg_token": "", "tg_chat": "", "tg_alerts": True, "tg_report_time": "23:30", "hc_url": ""}
EVENT_LABELS = {
    "timer_set": "Timer started",
    "timer_extended": "Timer extended",
    "timer_cleared": "Timer cleared by staff",
    "timer_dropped": "TV went off during a timer",
    "time_up": "Timer ended",
    "no_timer": "TV on without a timer",
    "overtime": "Timer ended, TV still on",
    "sleep_sent": "TV sent to sleep",
    "sleep_failed": "Sleep command failed",
    "sleep_ignored": "TV still on after sleep commands",
    "pin_failed": "Wrong owner PIN entered",
    "payment": "Payment received",
    "app_start": "App started",
    "app_stop": "App closed",
    "monitor_offline": "Monitor was offline",
    "clock_off": "PC clock is wrong",
    "clock_changed": "PC clock was changed",
}


# ------------------------------- helpers -----------------------------------
def now_s():
    return datetime.now().strftime(FMT)


def log_error(msg):
    """Append a line to app.log (kept small) so problems are never invisible."""
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1_000_000:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{now_s()}  {msg}\n")
    except OSError:
        pass


def session_gap(prev_ts, now_ts, interval):
    """True when the checker was frozen (PC asleep) for much longer than one interval."""
    return now_ts - prev_ts > max(90, interval * 6 + 10)


def valid_host(text):
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return bool(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", text))


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe"
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def autostart_enabled():
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "TVUsageMonitor")
        return True
    except OSError:
        return False


def set_autostart(on):
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, "TVUsageMonitor", 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, "TVUsageMonitor")
                except FileNotFoundError:
                    pass
        return True
    except OSError as e:
        log_error(f"autostart: {e}")
        return False


TL_COLORS = {"ok": "#4ade80", "over": "#facc15", "none": "#f87171", "na": "#93c5fd", "short": "#d1d5db",
             "gap": "#9ca3af"}
TL_ROW_BG = {"ok": "#ecfdf3", "over": "#fefce8", "none": "#fef2f2", "na": "#eff6ff", "short": "#f3f4f6"}


def timer_minutes(detail):
    m = re.search(r"(\d+)\s*min", detail or "")
    return int(m.group(1)) if m else 0


def timer_windows(events):
    """Replay one TV's timer events [(ts, kind, minutes)] into paid windows [(start, end)]."""
    wins, cur = [], None
    for ts, kind, mins in events:
        if kind == "timer_set":
            if cur:
                wins.append(tuple(cur))
            cur = [ts, ts + timedelta(minutes=mins)]
        elif kind == "timer_extended" and cur:
            cur[1] = max(cur[1], ts) + timedelta(minutes=mins)
        elif kind in ("timer_cleared", "timer_dropped") and cur:
            cur[1] = min(cur[1], ts)
            wins.append(tuple(cur))
            cur = None
    if cur:
        wins.append(tuple(cur))
    return wins


def summarize_sessions(rows, ev_by_tv, first_timer, day_start):
    """Compare how long each TV session lasted with the time that was paid for (timers)."""
    day_end = day_start + timedelta(days=1)
    wins = {tv: timer_windows(evs) for tv, evs in ev_by_tv.items()}
    out = []
    for tv, s, e, running in rows:
        played = (e - s).total_seconds() / 60
        overlap = paid_total = 0.0
        for ws, we in wins.get(tv, []):
            o = (min(e, we) - max(s, ws)).total_seconds() / 60
            if o > 0:
                overlap += o
                paid_total += (we - ws).total_seconds() / 60
        used = first_timer is not None and s >= first_timer - timedelta(minutes=5)
        if played < 3:
            status = "short"
        elif not used:
            status = "na"        # timers were not in use yet, so nothing to compare
        elif overlap < 0.5:
            status = "none"      # TV was on, no timer was ever started
        elif played - overlap > 5:
            status = "over"      # played more than was paid
        else:
            status = "ok"
        out.append({"tv": tv, "start": s, "end": e, "running": running,
                    "s": max(s, day_start), "e": min(e, day_end), "played": played,
                    "paid_total": paid_total, "status": status, "over": max(0.0, played - overlap)})
    return out


def timeline_range(spans):
    """Hour range [lo, hi] to draw, from (start_hour, end_hour) pairs; at least 6 hours wide."""
    if not spans:
        return 8, 24
    lo = max(0, int(min(a for a, _ in spans)) - 1)
    hi = min(24, math.ceil(max(b for _, b in spans)) + 1)
    if hi - lo < 6:
        hi = min(24, lo + 6)
        lo = max(0, hi - 6)
    return lo, hi


def match_payments(data, payments):
    """Add collected money to each session. payments: [(ts, tv, amount, expected)]."""
    for d in data:
        d["collected"], d["pay_expected"] = 0.0, 0.0
    for ts, tv, amount, expected in payments:
        cands = [d for d in data if d["tv"] == tv and
                 d["start"] - timedelta(minutes=1) <= ts <= d["end"] + timedelta(minutes=5)]
        if cands:
            best = max(cands, key=lambda d: d["start"])
            best["collected"] += amount
            best["pay_expected"] += expected
    return data


def cash_gap(d, due, tol, first_pay):
    """Money still missing for a session (0 = fine, None = payments were not recorded yet)."""
    if first_pay is None or d["start"] < first_pay - timedelta(minutes=5) or d["status"] == "short":
        return None
    gap = due - d["collected"]
    return gap if gap > tol else 0.0


def status_text(d):
    st = d["status"]
    if st == "ok":
        return "Paid time covers it"
    if st == "over":
        return f"Over by {hm(d['over'] * 60)}"
    if st == "none":
        return "No timer recorded"
    if st == "short":
        return "Very short (under 3 min)"
    return "-"


def hm(sec):
    sec = int(sec)
    return f"{sec // 3600}h {sec % 3600 // 60:02d}m"


def hms(sec):
    sec = int(max(sec, 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def ago(sec):
    sec = int(max(sec, 0))
    if sec < 60:
        return "just now"
    if sec < 3600:
        return f"{sec // 60}m ago"
    if sec < 86400:
        return f"{sec // 3600}h {sec % 3600 // 60:02d}m ago"
    return f"{sec // 86400}d {sec % 86400 // 3600}h ago"


def fmt_last(dt, now):
    """'Today 10:25 (2h 05m ago)' style text for the Last online column."""
    if dt is None:
        return "Never seen"
    if dt.date() == now.date():
        day = "Today"
    elif dt.date() == now.date() - timedelta(days=1):
        day = "Yesterday"
    else:
        day = dt.strftime("%a %d %b")
    return f"{day} {dt:%H:%M}  ({ago((now - dt).total_seconds())})"


def is_up(ip, cfg):
    if not valid_host(ip):
        return False
    if cfg["check"] == "tcp":
        try:
            with socket.create_connection((ip, int(cfg["tcp_port"])), timeout=2):
                return True
        except OSError:
            return False
    win = platform.system() == "Windows"
    cmd = ["ping", "-n", "1", "-w", "1500", ip] if win else ["ping", "-c", "1", "-W", "2", ip]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=5,
                           creationflags=0x08000000 if win else 0)  # no console flash
        out = r.stdout.decode("latin-1")  # never fails, whatever the Windows language
        # a real reply: "TTL=" (English) or "<target ip>:" in the reply line (any language);
        # "host unreachable" replies come from the gateway's address, not the target's
        return "TTL=" in out.upper() or (r.returncode == 0 and f"{ip}:" in out)
    except Exception:
        return False


def load_signer():
    if not os.path.exists(ADB_KEY):
        keygen(ADB_KEY)
    with open(ADB_KEY) as f:
        priv = f.read()
    with open(ADB_KEY + ".pub") as f:
        pub = f.read()
    return PythonRSASigner(pub, priv)


def adb_send(ip, port, keycode=None):
    """Connect to an Android TV over ADB and optionally press a key. Returns (ok, message)."""
    if not ADB_OK:
        return False, "ADB component missing (run: pip install adb-shell)"
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        dev = AdbDeviceTcp(ip, int(port), default_transport_timeout_s=9.0)
        dev.connect(rsa_keys=[load_signer()], auth_timeout_s=30.0)
        try:
            if keycode is not None:
                try:
                    dev.shell(f"input keyevent {int(keycode)}", timeout_s=6.0)
                except Exception as e:  # the TV often drops the link as it falls asleep
                    return True, f"sent (no reply: {type(e).__name__})"
        finally:
            try:
                dev.close()
            except Exception:
                pass
        return True, "OK"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


TG_BASE = "https://api.telegram.org"


class TgError(Exception):
    def __init__(self, msg, fatal=False):
        super().__init__(msg)
        self.fatal = fatal  # True = settings are wrong, retrying will not help


def tg_api(token, method, params=None, timeout=10):
    """Call the Telegram bot API. Errors never contain the token."""
    url = f"{TG_BASE}/bot{token}/{method}"
    try:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(params or {}).encode())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        why = {401: "the bot token is wrong", 400: "the chat ID is wrong or you never wrote to the bot",
               403: "the bot was blocked or never started", 404: "the bot token is wrong"}.get(e.code, f"error {e.code}")
        raise TgError(f"Telegram refused: {why}", fatal=e.code in (400, 401, 403, 404)) from None
    except Exception:
        raise TgError("no connection to Telegram") from None


class Notifier(threading.Thread):
    """Sends Telegram messages in the background (retries when the internet is down) and
    pings an optional health-check URL every minute so the owner is told if the shop PC stops."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.q, self.error, self.last_ping, self.retry_at = app, queue.Queue(), "", 0.0, 0.0

    def send(self, text):
        self.q.put(text)

    def run(self):
        pending = []
        while True:
            try:
                pending.append(self.q.get(timeout=5))
                pending = pending[-50:]
            except queue.Empty:
                pass
            try:
                cfg, now = self.app.cfg, time.time()
                url = (cfg.get("hc_url") or "").strip()
                if url.startswith("http") and now - self.last_ping >= 60:
                    self.last_ping = now
                    try:
                        urllib.request.urlopen(url, timeout=10).close()
                    except Exception:
                        pass
                tok, chat = (cfg.get("tg_token") or "").strip(), str(cfg.get("tg_chat") or "").strip()
                if not (tok and chat):
                    pending.clear()
                    self.error = ""
                    continue
                while pending and now >= self.retry_at:
                    try:
                        tg_api(tok, "sendMessage", {"chat_id": chat, "text": pending[0]})
                        pending.pop(0)
                        self.error = ""
                    except TgError as e:
                        self.error = str(e)
                        if e.fatal:
                            pending.pop(0)  # settings are wrong: drop it instead of retrying forever
                        else:
                            self.retry_at = now + 30
                        break
            except Exception:
                log_error(f"notifier: {traceback.format_exc()}")


def fmt_money(x, cur):
    return f"{x:.2f} {cur}"


class Store:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.run("""CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, tv TEXT,
            start TEXT, end TEXT, last_seen TEXT)""")
        self.run("""CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, tv TEXT, kind TEXT, detail TEXT)""")
        self.run("""CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, tv TEXT, amount REAL, expected REAL, minutes INTEGER)""")
        self.run("CREATE INDEX IF NOT EXISTS idx_sessions_start ON sessions(start)")
        self.run("CREATE INDEX IF NOT EXISTS idx_payments_ts ON payments(ts)")
        self.run("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        self.run("""CREATE TABLE IF NOT EXISTS gaps(
            id INTEGER PRIMARY KEY AUTOINCREMENT, start TEXT, end TEXT, reason TEXT)""")

    def get_meta(self, k):
        r = self.run("SELECT v FROM meta WHERE k=?", (k,), fetch=True)
        return r[0][0] if r else None

    def set_meta(self, k, v):
        self.run("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))

    def run(self, sql, args=(), fetch=False):
        with self.lock:
            con = sqlite3.connect(self.path)
            try:
                cur = con.execute(sql, args)
                rows = cur.fetchall() if fetch else cur.lastrowid
                con.commit()
                return rows
            finally:
                con.close()


class Watcher(threading.Thread):
    """Checks one TV repeatedly and writes sessions to the database."""

    def __init__(self, app, name, ip):
        super().__init__(daemon=True)
        self.app, self.name, self.ip = app, name, ip
        self.stop_evt = threading.Event()
        self.on, self.since = False, None
        self.checked = False  # becomes True after the first check finished

    def run(self):
        fails, sid, last_loop = 0, None, time.time()
        store = self.app.store
        while not self.stop_evt.is_set():
            try:
                cfg = self.app.cfg
                up = is_up(self.ip, cfg)
                now_ts = time.time()
                if sid is not None and session_gap(last_loop, now_ts, max(1, int(cfg["interval"]))):
                    # the PC was asleep or frozen: end the session when the TV was last seen
                    store.run("UPDATE sessions SET end=last_seen WHERE id=?", (sid,))
                    sid, fails = None, 0
                    self.on, self.since = False, now_s()
                last_loop = now_ts
                t = now_s()
                if up:
                    fails = 0
                    if sid is None:
                        sid = store.run("INSERT INTO sessions(tv,start,last_seen) VALUES(?,?,?)",
                                        (self.name, t, t))
                        self.on, self.since = True, t
                    else:
                        store.run("UPDATE sessions SET last_seen=? WHERE id=?", (t, sid))
                else:
                    fails += 1
                    if sid is not None and fails >= int(cfg["fails"]):
                        store.run("UPDATE sessions SET end=last_seen WHERE id=?", (sid,))
                        sid = None
                        self.on, self.since = False, t
                self.checked = True
            except Exception:
                log_error(f"watcher {self.name}: {traceback.format_exc()}")
            self.stop_evt.wait(max(1, int(self.app.cfg.get("interval", 10))))
        if sid is not None:  # stopped by user / app closing
            try:
                store.run("UPDATE sessions SET end=last_seen WHERE id=?", (sid,))
            except Exception:
                log_error(f"watcher {self.name} (closing): {traceback.format_exc()}")


# --------------------------------- GUI -------------------------------------
class App:
    def __init__(self, root):
        os.makedirs(APP_DIR, exist_ok=True)
        self.root = root
        self.cfg = self.load_cfg()
        self.store = Store(DB_FILE)
        self.store.run("UPDATE sessions SET end=last_seen WHERE end IS NULL")  # close stale
        self.notifier = Notifier(self)
        self.notifier.start()
        self.clock_bad = None     # seconds the PC clock is off by, when it is wrong
        self.last_wall = time.time()
        self.tl_gaps = []
        self.attn_sig = None
        self.check_previous_run()
        self.log_event("-", "app_start", f"build {BUILD}")
        self.watchers = {}
        self.timers = self.load_timers()  # tv name -> datetime when its paid time ends
        self.alerted = set()      # timers that already showed their alert
        self.violation = {}       # tv name -> info about "on without a timer"
        self.sleeping = set()     # TVs with a sleep command in progress
        self.per_day_cache = {}
        self.pay_day_cache = {}   # date -> money recorded that day
        self.last_online = {}     # tv name -> datetime it was last seen ON
        self.daily_cols = None
        self.tick_n = 0

        root.title(f"TV Usage Monitor (build {BUILD})")
        root.geometry("1150x660")
        root.minsize(950, 520)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.setup_style()
        self.mode = "staff"
        self.last_activity = time.time()
        self.tile_sig = None
        self.pin_fails = 0
        self.pin_locked_until = 0.0
        self.backup_day = None
        self.tl_day = datetime.now().date()
        self.tl_sig = None
        self.tl_data, self.tl_names, self.tl_sel = [], [], None
        self.owner_frame = ttk.Frame(root)
        self.build_ui()
        self.build_staff()
        self.staff_frame.pack(fill="both", expand=True)
        for ev in ("<Motion>", "<Key>", "<Button>"):
            root.bind_all(ev, self.mark_active, add="+")
        root.bind("<Escape>", lambda e: root.attributes("-fullscreen", False))
        for tv in self.cfg["tvs"]:
            self.start_watcher(tv["name"], tv["ip"])
        self.tick()

    # ---- config / timers / pricing ----
    def load_cfg(self):
        cfg = dict(DEFAULT_CFG)
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except (OSError, ValueError):
            pass
        return cfg

    def save_cfg(self):
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=2)

    def load_timers(self):
        try:
            with open(TIMERS_FILE, encoding="utf-8") as f:
                return {k: datetime.strptime(v, FMT) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            return {}

    def save_timers(self):
        try:
            with open(TIMERS_FILE, "w", encoding="utf-8") as f:
                json.dump({k: v.strftime(FMT) for k, v in self.timers.items()}, f)
        except OSError:
            pass

    def log_event(self, tv, kind, detail=""):
        self.store.run("INSERT INTO events(ts,tv,kind,detail) VALUES(?,?,?,?)",
                       (now_s(), tv, kind, detail))

    def rate_for(self, name):
        for tv in self.cfg["tvs"]:
            if tv["name"] == name and tv.get("rate") is not None:
                return float(tv["rate"])
        return float(self.cfg["rate"])

    def amount(self, seconds, name):
        return seconds / 3600 * self.rate_for(name)

    def money(self, seconds, name):
        return f"{self.amount(seconds, name):.2f} {self.cfg['currency']}"

    def tv_by_name(self, name):
        return next((t for t in self.cfg["tvs"] if t["name"] == name), None)

    # ---- background helper ----
    def run_async(self, fn, done):
        """Run fn() in a thread; call done(result) on the Tk thread when finished."""
        box = {}

        def work():
            try:
                box["r"] = fn()
            except Exception as e:
                box["r"] = (False, f"{type(e).__name__}: {e}")

        t = threading.Thread(target=work, daemon=True)
        t.start()

        def poll():
            if t.is_alive():
                self.root.after(150, poll)
            else:
                done(box["r"])

        poll()

    # ---- watchers ----
    def start_watcher(self, name, ip):
        w = Watcher(self, name, ip)
        self.watchers[name] = w
        w.start()

    def stop_watcher(self, name, keep_timer=False):
        w = self.watchers.pop(name, None)
        self.violation.pop(name, None)
        if not keep_timer:  # keep it when the app closes, so timers survive a restart
            self.timers.pop(name, None)
            self.alerted.discard(name)
            self.save_timers()
        if w:
            w.stop_evt.set()
            w.join(timeout=8)

    # ---- layout ----
    def setup_style(self):
        self.root.option_add("*Font", (FONT, 10))
        st = ttk.Style()
        st.configure("Treeview", rowheight=34, font=(FONT, 11))
        st.configure("Treeview.Heading", font=(FONT, 10, "bold"), padding=6)
        st.configure("TButton", padding=(10, 6), font=(FONT, 10))
        st.configure("TNotebook.Tab", padding=(16, 8), font=(FONT, 10, "bold"))

    def card(self, parent, title):
        fr = tk.Frame(parent, bg="white", highlightbackground="#d5d5d5", highlightthickness=1,
                      padx=18, pady=10)
        tk.Label(fr, text=title, bg="white", fg="#666666", font=(FONT, 10)).pack(anchor="w")
        var = tk.StringVar(value="-")
        tk.Label(fr, textvariable=var, bg="white", fg="#111111", font=(FONT, 22, "bold")).pack(anchor="w")
        fr.pack(side="left", fill="x", expand=True, padx=5)
        return var

    def build_ui(self):
        bar = ttk.Frame(self.owner_frame, padding=(10, 10, 10, 4))
        bar.pack(fill="x")

        def group(buttons):
            for text, cmd in buttons:
                ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))
            ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8, pady=2)

        group([("+  Add TV", self.add_tv), ("Edit", self.edit_tv), ("Remove", self.remove_tv)])
        group([("Set timer", self.set_timer), ("Clear timer", self.clear_timer),
               ("Sleep now", self.sleep_now)])
        group([("Pricing", self.pricing), ("Settings", self.settings), ("Sleep setup", self.sleep_setup)])
        ttk.Button(bar, text="Export CSV", command=self.export_csv).pack(side="left")
        ttk.Button(bar, text="Lock", command=self.show_staff).pack(side="right")

        self.attn_frame = ttk.Frame(self.owner_frame)
        self.attn_frame.pack(fill="x", padx=12, pady=(2, 0))
        cards = ttk.Frame(self.owner_frame, padding=(5, 6))
        cards.pack(fill="x", padx=5)
        self.hours_var = self.card(cards, "Today's hours (all TVs)")
        self.rev_var = self.card(cards, "Estimated revenue today")
        self.cash_var = self.card(cards, "Money recorded today")
        self.on_var = self.card(cards, "TVs ON now")

        self.tabs = ttk.Notebook(self.owner_frame)
        self.tabs.pack(fill="both", expand=True, padx=10, pady=(6, 8))

        live = ttk.Frame(self.tabs)
        self.tabs.add(live, text="  Live status  ")
        self.live = self.make_tree(live, ("TV", "Status", "On for", "Last online", "Today",
                                          "Est. revenue", "Price/hr", "Timer", "Auto-sleep"),
                                   (130, 80, 90, 210, 90, 110, 100, 170, 90))
        self.live.tag_configure("on", foreground="#0a7d0a")
        self.live.tag_configure("off", foreground="#777777")
        self.live.tag_configure("warn", foreground="#8a5200", background="#fff0d0")
        self.live.tag_configure("over", foreground="#b00000", background="#ffe0e0")
        self.live.bind("<Double-1>", self.on_double_click)
        self.live.bind("<Button-3>", self.popup_menu)
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Set timer...", command=self.set_timer)
        self.menu.add_command(label="Clear timer", command=self.clear_timer)
        self.menu.add_command(label="Put TV to sleep now", command=self.sleep_now)
        self.menu.add_separator()
        self.menu.add_command(label="Sleep setup...", command=self.sleep_setup)
        self.menu.add_command(label="Edit...", command=self.edit_tv)
        self.menu.add_command(label="Remove...", command=self.remove_tv)
        self.empty_lbl = ttk.Label(self.live, justify="center", foreground="#777777",
                                   font=(FONT, 13),
                                   text="No TVs yet.\n\nClick  \"+  Add TV\"  above, enter a name and the\n"
                                        "TV's IP address, then press  \"Test now\".")

        tl = ttk.Frame(self.tabs)
        self.tabs.add(tl, text="  Day timeline  ")
        nav = ttk.Frame(tl)
        nav.pack(fill="x", pady=(8, 4))
        ttk.Button(nav, text="\u25c0", width=3, command=lambda: self.tl_move(-1)).pack(side="left", padx=(8, 4))
        self.tl_title = tk.StringVar()
        ttk.Label(nav, textvariable=self.tl_title, font=(FONT, 12, "bold"), width=30,
                  anchor="center").pack(side="left")
        ttk.Button(nav, text="\u25b6", width=3, command=lambda: self.tl_move(1)).pack(side="left", padx=4)
        ttk.Button(nav, text="Today", command=lambda: self.tl_move(0)).pack(side="left", padx=8)
        for color, text in (("ok", "Paid time covers it"), ("over", "Played longer than paid"),
                            ("none", "No timer recorded"), ("gap", "Monitor offline")):
            tk.Label(nav, bg=TL_COLORS[color], width=2, relief="solid", bd=1).pack(side="left", padx=(16, 4))
            ttk.Label(nav, text=text).pack(side="left")
        self.tl_canvas = tk.Canvas(tl, bg="white", height=160, highlightthickness=1,
                                   highlightbackground="#d5d5d5")
        self.tl_canvas.pack(fill="x", padx=8)
        self.tl_canvas.bind("<Configure>", lambda e: self.refresh_timeline(force=True))
        self.tl_sum = tk.StringVar()
        ttk.Label(tl, textvariable=self.tl_sum, font=(FONT, 11, "bold"), padding=(10, 6, 10, 0)).pack(fill="x")
        self.tl_info = tk.StringVar(value="Click a bar (or a session below) to see its details.")
        ttk.Label(tl, textvariable=self.tl_info, padding=(10, 6)).pack(fill="x")
        holder = ttk.Frame(tl)
        holder.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        cols = ("Time", "Played", "Timer paid", "Status", "Est. revenue", "Money received")
        self.tl_tree = ttk.Treeview(holder, columns=cols, show="tree headings", selectmode="browse")
        self.tl_tree.heading("#0", text="TV / session")
        self.tl_tree.column("#0", width=300)
        for c, w in zip(cols, (140, 80, 90, 170, 100, 150)):
            self.tl_tree.heading(c, text=c)
            self.tl_tree.column(c, width=w, anchor="center")
        sbar = ttk.Scrollbar(holder, orient="vertical", command=self.tl_tree.yview)
        self.tl_tree.configure(yscrollcommand=sbar.set)
        sbar.pack(side="right", fill="y")
        self.tl_tree.pack(fill="both", expand=True)
        for st, bg in TL_ROW_BG.items():
            self.tl_tree.tag_configure(st, background=bg)
        self.tl_tree.bind("<<TreeviewSelect>>", self.tl_on_select)
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self.refresh_timeline(force=True))

        daily = ttk.Frame(self.tabs)
        self.tabs.add(daily, text="  Hours per day  ")
        top = ttk.Frame(daily)
        top.pack(fill="x", pady=(8, 4))
        ttk.Label(top, text="Show last:").pack(side="left", padx=(8, 6))
        self.range_var = tk.StringVar(value="30 days")
        rng = ttk.Combobox(top, textvariable=self.range_var, width=10, state="readonly",
                           values=("7 days", "30 days", "90 days", "365 days"))
        rng.pack(side="left")
        rng.bind("<<ComboboxSelected>>", lambda e: self.refresh_daily())
        self.daily_holder = ttk.Frame(daily)
        self.daily_holder.pack(fill="both", expand=True)
        self.daily = None

        sess = ttk.Frame(self.tabs)
        self.tabs.add(sess, text="  Sessions log  ")
        self.sess = self.make_tree(sess, ("TV", "Day", "Start", "End", "Duration"),
                                   (150, 110, 170, 170, 110))

        ev = ttk.Frame(self.tabs)
        self.tabs.add(ev, text="  Events  ")
        self.events = self.make_tree(ev, ("Time", "TV", "Event", "Details"), (170, 130, 240, 400))

        self.status_var = tk.StringVar()
        ttk.Label(self.owner_frame, textvariable=self.status_var, relief="sunken", anchor="w",
                  padding=(8, 3)).pack(fill="x", side="bottom")

    def make_tree(self, parent, cols, widths):
        tree = ttk.Treeview(parent, columns=cols, show="headings", selectmode="browse")
        for c, w in zip(cols, widths):
            tree.heading(c, text=c)
            tree.column(c, width=w, anchor="center")
        sb = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        return tree

    def popup_menu(self, e):
        iid = self.live.identify_row(e.y)
        if iid:
            self.live.selection_set(iid)
            self.menu.tk_popup(e.x_root, e.y_root)

    def on_double_click(self, e):
        if self.live.identify_row(e.y):
            self.set_timer()

    # ---- data ----
    def intervals(self, days=None):
        sql, args = "SELECT tv,start,COALESCE(end,last_seen),end IS NULL FROM sessions", ()
        if days:
            sql += " WHERE COALESCE(end,last_seen) >= ?"
            args = ((datetime.now() - timedelta(days=days)).strftime(FMT),)
        rows = self.store.run(sql + " ORDER BY start", args, fetch=True)
        return [(r[0], datetime.strptime(r[1], FMT), datetime.strptime(r[2], FMT), bool(r[3]))
                for r in rows]

    @staticmethod
    def per_day(ivs):
        out = {}
        for tv, s, e, _ in ivs:
            cur = s
            while cur < e:
                nxt = min(e, datetime.combine(cur.date() + timedelta(days=1), datetime.min.time()))
                out[(tv, cur.date())] = out.get((tv, cur.date()), 0) + (nxt - cur).total_seconds()
                cur = nxt
        return out

    # ---- refresh loop (every second) ----
    def tick(self):
        self.root.after(1000, self.tick)  # schedule first so a dialog can't stop the loop
        try:
            self.watch_wall_clock()
            if self.tick_n % 1800 == 3:
                self.check_clock()
        except Exception:
            log_error(f"tick watch: {traceback.format_exc()}")
        if self.tick_n % 5 == 0:          # heavier refresh every 5 seconds
            ivs = self.intervals(days=400)
            self.per_day_cache = self.per_day(ivs)
            self.last_online = {r[0]: datetime.strptime(r[1], FMT) for r in self.store.run(
                "SELECT tv, MAX(COALESCE(end,last_seen)) FROM sessions GROUP BY tv", fetch=True) if r[1]}
            self.pay_day_cache = {datetime.strptime(r[0], "%Y-%m-%d").date(): r[1] for r in self.store.run(
                "SELECT substr(ts,1,10), SUM(amount) FROM payments GROUP BY 1", fetch=True)}
            self.refresh_daily()
            self.refresh_sessions(ivs)
            self.refresh_events()
            self.backup_if_needed()
            try:
                self.store.set_meta("heartbeat", now_s())
                self.maybe_send_report()
                if self.mode == "owner":
                    self.refresh_attention()
            except Exception:
                log_error(f"tick report: {traceback.format_exc()}")
            self.refresh_timeline()
        self.tick_n += 1
        self.check_timers()
        self.enforce()
        self.refresh_live()
        self.refresh_summary()
        self.update_tiles()
        if self.mode == "owner" and time.time() - self.last_activity > 300:  # auto-lock after 5 min
            self.show_staff()

    def refresh_summary(self):
        today = datetime.now().date()
        secs = sum(v for (tv, d), v in self.per_day_cache.items() if d == today)
        rev = sum(self.amount(v, tv) for (tv, d), v in self.per_day_cache.items() if d == today)
        on = sum(1 for w in self.watchers.values() if w.on)
        self.hours_var.set(hm(secs))
        self.rev_var.set(f"{rev:.2f} {self.cfg['currency']}")
        self.on_var.set(f"{on} of {len(self.watchers)}")
        self.cash_var.set(f"{self.pay_day_cache.get(today, 0):.2f} {self.cfg['currency']}")
        self.status_var.set(f"Checking every {self.cfg['interval']}s via {self.cfg['check']}   |   "
                            f"{datetime.now():%A %Y-%m-%d  %H:%M:%S}")

    def refresh_live(self):
        now = datetime.now()
        today = now.date()
        names = [tv["name"] for tv in self.cfg["tvs"]]
        for iid in self.live.get_children():
            if iid not in names:
                self.live.delete(iid)
        if names:
            self.empty_lbl.place_forget()
        else:
            self.empty_lbl.place(relx=0.5, rely=0.4, anchor="center")
        for tv in self.cfg["tvs"]:
            name = tv["name"]
            w = self.watchers.get(name)
            on = bool(w and w.on)
            on_for = hms((now - datetime.strptime(w.since, FMT)).total_seconds()) if on and w.since else "-"
            last = "Now" if on else fmt_last(self.last_online.get(name), now)
            secs = self.per_day_cache.get((name, today), 0)
            timer, tag = "-", ("on" if on else "off")
            if name in self.timers:
                left = (self.timers[name] - now).total_seconds()
                if left > 0:
                    timer = f"{hms(left)} left"
                else:
                    timer, tag = f"TIME UP  +{hms(-left)}", "over"
            elif on and self.cfg["require_timer"]:
                timer, tag = "NO TIMER", "warn"
            sleep = "ready" if tv.get("sleep_key") is not None else "-"
            vals = (name, "● ON" if on else "○ OFF", on_for, last, hm(secs),
                    self.money(secs, name), f"{self.rate_for(name):g} {self.cfg['currency']}",
                    timer, sleep)
            if self.live.exists(name):
                self.live.item(name, values=vals, tags=(tag,))
            else:
                self.live.insert("", "end", iid=name, values=vals, tags=(tag,))

    # ---- day timeline: one row per TV, one bar per ON period ----
    def tl_move(self, delta):
        today = datetime.now().date()
        self.tl_day = today if delta == 0 else min(today, self.tl_day + timedelta(days=delta))
        self.tl_sel = None
        self.refresh_timeline(force=True)

    def build_timeline(self, day_start):
        day_end = day_start + timedelta(days=1)
        fs = lambda d: d.strftime(FMT)
        rows = self.store.run(
            "SELECT tv,start,COALESCE(end,last_seen),end IS NULL FROM sessions "
            "WHERE start < ? AND COALESCE(end,last_seen) > ? ORDER BY start",
            (fs(day_end), fs(day_start)), fetch=True)
        sessions = [(r[0], datetime.strptime(r[1], FMT), datetime.strptime(r[2], FMT), bool(r[3]))
                    for r in rows]
        evs = self.store.run(
            "SELECT ts,tv,kind,detail FROM events WHERE kind IN "
            "('timer_set','timer_extended','timer_cleared','timer_dropped') AND ts >= ? AND ts < ? ORDER BY id",
            (fs(day_start - timedelta(days=1)), fs(day_end + timedelta(hours=1))), fetch=True)
        by_tv = {}
        for ts, tv, kind, detail in evs:
            by_tv.setdefault(tv, []).append((datetime.strptime(ts, FMT), kind, timer_minutes(detail)))
        first = self.store.run("SELECT MIN(ts) FROM events WHERE kind='timer_set'", fetch=True)[0][0]
        first_dt = datetime.strptime(first, FMT) if first else None
        data = summarize_sessions(sessions, by_tv, first_dt, day_start)
        pays = self.store.run(
            "SELECT ts,tv,amount,expected FROM payments WHERE ts >= ? AND ts < ? ORDER BY id",
            (fs(day_start - timedelta(days=1)), fs(day_end + timedelta(hours=1))), fetch=True)
        match_payments(data, [(datetime.strptime(a, FMT), b, c, e) for a, b, c, e in pays])
        fp = self.store.run("SELECT MIN(ts) FROM payments", fetch=True)[0][0]
        first_pay = datetime.strptime(fp, FMT) if fp else None
        for d in data:
            d["gap"] = cash_gap(d, self.amount(d["played"] * 60, d["tv"]), self.amount(300, d["tv"]), first_pay)
        order = {t["name"]: i for i, t in enumerate(self.cfg["tvs"])}
        data.sort(key=lambda d: (order.get(d["tv"], 999), d["start"]))
        return data

    def refresh_timeline(self, force=False):
        if self.mode != "owner":
            return
        try:
            if self.tabs.index(self.tabs.select()) != 1:
                return
        except tk.TclError:
            return
        day_start = datetime.combine(self.tl_day, datetime.min.time())
        data = self.build_timeline(day_start)
        names = [t["name"] for t in self.cfg["tvs"]]
        for d in data:
            if d["tv"] not in names:
                names.append(d["tv"])
        self.tl_gaps = self.gaps_for(day_start)
        self.tl_sum.set(self.day_summary(self.tl_day, data))
        sig = (self.tl_day, self.tl_canvas.winfo_width(), tuple(names), self.tl_sel,
               tuple((d["tv"], d["start"], d["end"], d["status"], d["paid_total"], d["collected"], d["gap"])
                     for d in data), self.tl_sum.get(),
               tuple((a, b) for a, b, _ in self.tl_gaps))
        if sig == self.tl_sig and not force:
            return
        self.tl_sig, self.tl_data, self.tl_names = sig, data, names
        today = datetime.now().date()
        self.tl_title.set(f"{self.tl_day:%A %d %B %Y}" + ("  (today)" if self.tl_day == today else ""))
        self.tl_draw()
        self.tl_fill_tree()

    def day_summary(self, day, data):
        a = datetime.combine(day, datetime.min.time()).strftime(FMT)
        b = datetime.combine(day + timedelta(days=1), datetime.min.time()).strftime(FMT)
        got = self.store.run("SELECT COALESCE(SUM(amount),0), COUNT(*) FROM payments WHERE ts>=? AND ts<?",
                             (a, b), fetch=True)[0]
        cur = self.cfg["currency"]
        est = sum(self.amount((d["e"] - d["s"]).total_seconds(), d["tv"]) for d in data)
        missing = sum(d["gap"] or 0 for d in data)
        txt = f"Day total:  TV time worth {est:.2f} {cur}   |   money recorded {got[0]:.2f} {cur} ({got[1]} payments)"
        if missing > 0:
            txt += f"   |   NOT PAID FOR: {missing:.2f} {cur}"
        off = sum((b - a).total_seconds() for a, b, _ in self.gaps_for(datetime.combine(day, datetime.min.time())))
        if off >= 60:
            txt += f"   |   MONITOR OFFLINE: {hm(off)}"
        return txt

    def tl_draw(self):
        c = self.tl_canvas
        c.delete("all")
        width = max(c.winfo_width(), 700)
        names, data = self.tl_names, self.tl_data
        day_start = datetime.combine(self.tl_day, datetime.min.time())
        hours = lambda dt: (dt - day_start).total_seconds() / 3600
        lo, hi = timeline_range([(hours(d["s"]), hours(d["e"])) for d in data])
        left, right, top, row_h = 150, 20, 30, 38
        rows = max(1, len(names))
        c.configure(height=top + row_h * rows + 12)
        span_px = width - left - right
        x = lambda h: left + (h - lo) / (hi - lo) * span_px
        step = 1 if hi - lo <= 14 else 2
        for h in range(lo, hi + 1):
            gx = x(h)
            c.create_line(gx, top - 6, gx, top + row_h * rows, fill="#eef0f3")
            if (h - lo) % step == 0:
                c.create_text(gx, top - 16, text=f"{h % 24:02d}:00", fill="#6b7280", font=(FONT, 9))
        for ga, gb, why in self.tl_gaps:  # times the monitor was not running
            gx1, gx2 = x(max(lo, min(hi, hours(ga)))), x(max(lo, min(hi, hours(gb))))
            if gx2 - gx1 >= 1:
                c.create_rectangle(gx1, top - 6, gx2, top + row_h * rows, fill="#9ca3af", stipple="gray50",
                                   outline="")
                if gx2 - gx1 > 60:
                    c.create_text((gx1 + gx2) / 2, top + row_h * rows - 8, text="monitor offline",
                                  fill="#374151", font=(FONT, 8, "bold"))
        counts = {}
        for d in data:
            counts[d["tv"]] = counts.get(d["tv"], 0) + 1
        for i, name in enumerate(names):
            mid = top + i * row_h + row_h / 2
            c.create_line(left, mid, width - right, mid, fill="#e5e7eb")
            c.create_text(10, mid - 7, text=name, anchor="w", font=(FONT, 11, "bold"), fill="#111827")
            n = counts.get(name, 0)
            c.create_text(10, mid + 9, text=f"{n} session{'s' if n != 1 else ''}", anchor="w",
                          font=(FONT, 9), fill="#6b7280")
        row_of = {n: i for i, n in enumerate(names)}
        for idx, d in enumerate(data):
            y = top + row_of[d["tv"]] * row_h
            x1 = x(hours(d["s"]))
            x2 = max(x1 + 4, x(hours(d["e"])))
            tag, picked = f"bar{idx}", idx == self.tl_sel
            kw = {"dash": (4, 2)} if d["running"] and not picked else {}
            c.create_rectangle(x1, y + 6, x2, y + row_h - 6, fill=TL_COLORS[d["status"]],
                               outline="#111827" if picked else "#6b7280", width=3 if picked else 1,
                               tags=(tag,), **kw)
            if x2 - x1 > 95:
                end_txt = "now" if d["running"] else f"{d['end']:%H:%M}"
                c.create_text((x1 + x2) / 2, y + row_h / 2, text=f"{d['start']:%H:%M} - {end_txt}",
                              font=(FONT, 9, "bold"), fill="#111827", tags=(tag,))
            c.tag_bind(tag, "<Button-1>", lambda e, k=idx: self.tl_select(k))
        if self.tl_day == datetime.now().date():
            nh = hours(datetime.now())
            if lo <= nh <= hi:
                c.create_line(x(nh), top - 6, x(nh), top + row_h * rows, fill="#dc2626", width=2)

    def tl_fill_tree(self):
        t = self.tl_tree
        kids = t.get_children()
        if kids:
            t.delete(*kids)
        if not self.tl_data:
            t.insert("", "end", text="No sessions on this day", values=("", "", "", "", "", ""))
            return
        by_tv = {}
        for idx, d in enumerate(self.tl_data):
            by_tv.setdefault(d["tv"], []).append((idx, d))
        for name in self.tl_names:
            items = by_tv.get(name)
            if not items:
                continue
            total = sum(d["played"] for _, d in items) * 60
            parent = t.insert("", "end", iid=f"tv:{name}", open=True,
                              text=f"{name}  -  {len(items)} session{'s' if len(items) != 1 else ''}, "
                                   f"{hm(total)} total",
                              values=("", "", "", "", self.money(total, name),
                                      f"{sum(d['collected'] for _, d in items):.2f} {self.cfg['currency']}"))
            for j, (idx, d) in enumerate(items, 1):
                end_txt = "running" if d["running"] else f"{d['end']:%H:%M}"
                t.insert(parent, "end", iid=f"s{idx}", text=f"      Session {j}", tags=(d["status"],),
                         values=(f"{d['start']:%H:%M} - {end_txt}", hm(d["played"] * 60),
                                 f"{d['paid_total']:.0f} min" if d["paid_total"] else "-",
                                 status_text(d), self.money(d["played"] * 60, name), self.cash_text(d)))
        if self.tl_sel is not None and t.exists(f"s{self.tl_sel}"):
            t.selection_set(f"s{self.tl_sel}")

    def cash_text(self, d):
        cur = self.cfg["currency"]
        if d["gap"] is None:
            return "-"
        if d["gap"] > 0:
            return f"{d['collected']:.2f} - MISSING {d['gap']:.2f}"
        return f"{d['collected']:.2f} {cur}"

    def tl_on_select(self, _e=None):
        sel = self.tl_tree.selection()
        if sel and sel[0].startswith("s") and sel[0][1:].isdigit() and int(sel[0][1:]) != self.tl_sel:
            self.tl_select(int(sel[0][1:]))

    def tl_select(self, idx):
        if idx >= len(self.tl_data):
            return
        d = self.tl_data[idx]
        end_txt = "still running" if d["running"] else f"{d['end']:%H:%M}"
        paid = f"timer {d['paid_total']:.0f} min" if d["paid_total"] else "no timer"
        note = "   (started the day before)" if d["start"] < d["s"] else ""
        self.tl_info.set(f"{d['tv']}:  {d['start']:%H:%M} to {end_txt}{note}   |   played "
                         f"{hm(d['played'] * 60)}   |   {paid}   |   est. {self.money(d['played'] * 60, d['tv'])}"
                         f"   |   {status_text(d)}   |   money received: {self.cash_text(d)}")
        self.tl_sel = idx
        self.refresh_timeline(force=True)

    def refresh_daily(self):
        names = [tv["name"] for tv in self.cfg["tvs"]]
        cols = ["Date", "Day"] + names + ["Total", "Est. revenue", "Money recorded"]
        if self.daily is None or self.daily_cols != cols:  # rebuild when TV list changes
            for w in self.daily_holder.winfo_children():
                w.destroy()
            self.daily = self.make_tree(self.daily_holder, cols, [110, 110] + [110] * len(names) + [110, 130, 130])
            self.daily_cols = cols
        tot_s, tot_r = {}, {}
        for (tv, d), v in self.per_day_cache.items():  # totals include removed TVs' history
            tot_s[d] = tot_s.get(d, 0) + v
            tot_r[d] = tot_r.get(d, 0) + self.amount(v, tv)
        today = datetime.now().date()
        rows = []
        for i in range(int(self.range_var.get().split()[0])):
            d = today - timedelta(days=i)
            secs = [self.per_day_cache.get((n, d), 0) for n in names]
            rows.append([d.isoformat(), d.strftime("%A")] + [hm(x) if x else "-" for x in secs] +
                        [hm(tot_s[d]) if d in tot_s else "-",
                         f"{tot_r[d]:.2f} {self.cfg['currency']}" if d in tot_r else "-",
                         f"{self.pay_day_cache[d]:.2f} {self.cfg['currency']}" if d in self.pay_day_cache else "-"])
        self.fill_tree(self.daily, rows)

    @staticmethod
    def fill_tree(tree, rows):
        """Replace the rows only when they changed, and keep the scroll position."""
        sig = tuple(tuple(r) for r in rows)
        if getattr(tree, "_sig", None) == sig:
            return
        tree._sig = sig
        top = tree.yview()[0]
        kids = tree.get_children()
        if kids:
            tree.delete(*kids)
        for r in rows:
            tree.insert("", "end", values=r)
        tree.yview_moveto(top)

    def refresh_sessions(self, ivs):
        self.fill_tree(self.sess, [
            (tv, s.strftime("%A"), s.strftime(FMT), "running" if running else e.strftime(FMT),
             hm((e - s).total_seconds())) for tv, s, e, running in reversed(ivs[-500:])])

    def refresh_events(self):
        rows = self.store.run("SELECT ts,tv,kind,detail FROM events ORDER BY id DESC LIMIT 300", fetch=True)
        self.fill_tree(self.events, [(ts, tv, EVENT_LABELS.get(kind, kind), detail)
                                     for ts, tv, kind, detail in rows])

    # ---- monitoring the monitor: offline gaps, clock, phone alerts ----
    def notify(self, text, alert=False):
        c = self.cfg
        if not (c.get("tg_token") and c.get("tg_chat")):
            return
        if alert and not c.get("tg_alerts", True):
            return
        self.notifier.send(f"[{datetime.now():%a %H:%M}] {text}")

    def notify_now(self, text):
        """Send right away (used when the app is closing); never raises."""
        c = self.cfg
        if c.get("tg_token") and c.get("tg_chat") and c.get("tg_alerts", True):
            try:
                tg_api(c["tg_token"].strip(), "sendMessage",
                       {"chat_id": str(c["tg_chat"]).strip(), "text": f"[{datetime.now():%a %H:%M}] {text}"},
                       timeout=4)
            except Exception:
                pass

    def add_gap(self, start, end, reason):
        secs = (end - start).total_seconds()
        self.store.run("INSERT INTO gaps(start,end,reason) VALUES(?,?,?)",
                       (start.strftime(FMT), end.strftime(FMT), reason))
        self.log_event("-", "monitor_offline",
                       f"{start:%a %H:%M} to {end:%a %H:%M} ({hm(secs)}) - {reason}")
        self.notify(f"The monitor was OFFLINE for {hm(secs)} ({start:%H:%M} to {end:%H:%M}): {reason}. "
                    "TV use in that time was not recorded.", alert=True)

    def check_previous_run(self):
        """If the last run ended long ago, record the time nothing was monitored."""
        hb = self.store.get_meta("heartbeat")
        if not hb:
            return
        try:
            last = datetime.strptime(hb, FMT)
        except ValueError:
            return
        now = datetime.now()
        if (now - last).total_seconds() < 120:
            return
        stop = self.store.run("SELECT ts FROM events WHERE kind='app_stop' ORDER BY id DESC LIMIT 1", fetch=True)
        closed = bool(stop) and datetime.strptime(stop[0][0], FMT) >= last - timedelta(seconds=15)
        self.add_gap(last, now, "the app was closed" if closed else "the PC was switched off or the app crashed")

    def watch_wall_clock(self):
        wall = time.time()
        if wall - self.last_wall > 90:
            self.add_gap(datetime.fromtimestamp(self.last_wall), datetime.fromtimestamp(wall),
                         "the PC was asleep or frozen")
        elif wall < self.last_wall - 5:
            back = self.last_wall - wall
            self.log_event("-", "clock_changed", f"PC clock was moved back by {hm(back)}")
            self.notify(f"The PC clock was moved BACK by {hm(back)}. Times may be wrong.", alert=True)
        self.last_wall = wall

    def check_clock(self):
        """Compare the PC clock with internet time (HTTP Date header); skipped when offline."""
        def fetch():
            req = urllib.request.Request("https://www.google.com", method="HEAD")
            with urllib.request.urlopen(req, timeout=6) as r:
                dt = email.utils.parsedate_to_datetime(r.headers["Date"])
            return True, (datetime.now(timezone.utc) - dt).total_seconds()

        def done(res):
            if not res[0]:
                return
            off = res[1]
            if abs(off) > 60:
                first = self.clock_bad is None
                self.clock_bad = off
                if first:
                    txt = f"PC clock is {hm(abs(off))} {'ahead' if off > 0 else 'behind'} real time"
                    self.log_event("-", "clock_off", txt)
                    self.notify(txt + ". All times in the app may be wrong.", alert=True)
            else:
                self.clock_bad = None

        self.run_async(fetch, done)

    def gaps_for(self, day_start):
        day_end = day_start + timedelta(days=1)
        rows = self.store.run("SELECT start,end,reason FROM gaps WHERE start < ? AND end > ? ORDER BY start",
                              (day_end.strftime(FMT), day_start.strftime(FMT)), fetch=True)
        return [(max(datetime.strptime(a, FMT), day_start), min(datetime.strptime(b, FMT), day_end), r)
                for a, b, r in rows]

    def build_report(self, day):
        cur = self.cfg["currency"]
        ds = datetime.combine(day, datetime.min.time())
        de = ds + timedelta(days=1)
        fs = lambda d: d.strftime(FMT)
        data = self.build_timeline(ds)
        secs = {}
        for d in data:
            secs[d["tv"]] = secs.get(d["tv"], 0) + (d["e"] - d["s"]).total_seconds()
        names = [t["name"] for t in self.cfg["tvs"]]
        lines = [f"Daily report - {day:%A %d %B %Y}", ""]
        est = 0.0
        for n in names + [n for n in secs if n not in names]:
            v = secs.get(n, 0)
            a = self.amount(v, n)
            est += a
            lines.append(f"{n}: {hm(v)} - {fmt_money(a, cur)}" if v else f"{n}: not used")
        lines += ["", f"Total: {hm(sum(secs.values()))}, worth {fmt_money(est, cur)}"]
        got = self.store.run("SELECT COALESCE(SUM(amount),0), COUNT(*) FROM payments WHERE ts>=? AND ts<?",
                             (fs(ds), fs(de)), fetch=True)[0]
        lines.append(f"Money recorded: {fmt_money(got[0], cur)} ({got[1]} payments)")
        missing = sum(d["gap"] or 0 for d in data)
        if missing > 0:
            lines.append(f"NOT PAID FOR: {fmt_money(missing, cur)} (see Day timeline)")
        none_n = sum(1 for d in data if d["status"] == "none")
        over_n = sum(1 for d in data if d["status"] == "over")
        if none_n:
            lines.append(f"Sessions with no timer: {none_n}")
        if over_n:
            lines.append(f"Sessions played longer than paid: {over_n}")
        early = self.store.run("SELECT COUNT(*) FROM events WHERE kind='timer_cleared' AND ts>=? AND ts<?",
                               (fs(ds), fs(de)), fetch=True)[0][0]
        if early:
            lines.append(f"Timers stopped early by staff: {early}")
        off = sum((b - a).total_seconds() for a, b, _ in self.gaps_for(ds))
        if off >= 60:
            lines.append(f"Monitor offline: {hm(off)}")
        if self.clock_bad is not None:
            lines.append("WARNING: the PC clock is wrong")
        on = [n for n, w in self.watchers.items() if w.on]
        if on:
            lines.append("On now: " + ", ".join(on))
        return "\n".join(lines)

    def maybe_send_report(self):
        c = self.cfg
        if not (c.get("tg_token") and c.get("tg_chat")):
            return
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(c.get("tg_report_time", "")))
        now = datetime.now()
        if not m or (now.hour, now.minute) < (int(m.group(1)), int(m.group(2))):
            return
        key = now.strftime("%Y-%m-%d")
        if self.store.get_meta("tg_report_day") == key:
            return
        self.store.set_meta("tg_report_day", key)
        self.notify(self.build_report(now.date()))

    def attention_items(self):
        """Things the owner should look at, most urgent first: (level, text)."""
        cur = self.cfg["currency"]
        now = datetime.now()
        ds = datetime.combine(now.date(), datetime.min.time())
        de = ds + timedelta(days=1)
        fs = lambda d: d.strftime(FMT)
        items = []
        for name, v in self.violation.items():
            if v.get("logged"):
                items.append(("bad", f"{name} is ON with no running timer ({hm((now - v['since']).total_seconds())})"))
        if self.clock_bad is not None:
            items.append(("bad", f"The PC clock is {hm(abs(self.clock_bad))} off - all times may be wrong"))
        data = self.build_timeline(ds)
        missing = sum(d["gap"] or 0 for d in data)
        if missing > 0:
            items.append(("bad", f"Played time not paid for today: {fmt_money(missing, cur)} (see Day timeline)"))
        none_n = sum(1 for d in data if d["status"] == "none")
        if none_n:
            items.append(("warn", f"TV was on with no timer in {none_n} session{'s' if none_n != 1 else ''} today"))
        off = sum((b - a).total_seconds() for a, b, _ in self.gaps_for(ds))
        if off >= 120:
            items.append(("warn", f"The monitor was offline for {hm(off)} today - nothing was recorded then"))
        ign = self.store.run("SELECT COUNT(*) FROM events WHERE kind='sleep_ignored' AND ts>=? AND ts<?",
                             (fs(ds), fs(de)), fetch=True)[0][0]
        if ign:
            items.append(("warn", "A TV ignored the sleep command today - check Sleep setup"))
        early = self.store.run("SELECT COUNT(*) FROM events WHERE kind='timer_cleared' AND ts>=? AND ts<?",
                               (fs(ds), fs(de)), fetch=True)[0][0]
        if early:
            items.append(("info", f"Staff stopped {early} timer{'s' if early != 1 else ''} early today (see Events)"))
        if not (self.cfg.get("tg_token") and self.cfg.get("tg_chat")):
            items.append(("info", "Phone alerts are not set up - you get no reports while away (Settings)"))
        elif self.notifier.error:
            items.append(("warn", f"Phone alerts are failing: {self.notifier.error}"))
        return items

    def refresh_attention(self):
        items = self.attention_items() or [("good", "All good - nothing needs your attention")]
        if items == self.attn_sig:
            return
        self.attn_sig = items
        for w in self.attn_frame.winfo_children():
            w.destroy()
        colors = {"bad": ("#fee2e2", "#991b1b"), "warn": ("#fef3c7", "#92400e"),
                  "info": ("#e0f2fe", "#075985"), "good": ("#dcfce7", "#166534")}
        for level, text in items:
            bg, fg = colors[level]
            tk.Label(self.attn_frame, text=("\u26a0  " if level in ("bad", "warn") else "") + text, bg=bg, fg=fg,
                     anchor="w", font=(FONT, 10, "bold"), padx=10, pady=3).pack(fill="x", pady=1)

    def backup_if_needed(self):
        """Once a day: copy the database (and settings) to a backups folder, keep 14 days."""
        day = datetime.now().strftime("%Y%m%d")
        if self.backup_day == day:
            return
        self.backup_day = day
        try:
            folder = os.path.join(APP_DIR, "backups")
            os.makedirs(folder, exist_ok=True)
            dst = os.path.join(folder, f"usage-{day}.db")
            if not os.path.exists(dst):
                with self.store.lock:
                    src, out = sqlite3.connect(DB_FILE), sqlite3.connect(dst)
                    try:
                        src.backup(out)
                    finally:
                        out.close()
                        src.close()
                if os.path.exists(CONFIG_FILE):
                    shutil.copy2(CONFIG_FILE, os.path.join(folder, f"config-{day}.json"))
            for pattern in ("usage-*.db", "config-*.json"):
                for old in sorted(glob.glob(os.path.join(folder, pattern)))[:-14]:
                    os.remove(old)
        except Exception:
            log_error(f"backup: {traceback.format_exc()}")

    # ---- timers and enforcement ----
    def check_timers(self):
        now = datetime.now()
        for name, end in list(self.timers.items()):
            w = self.watchers.get(name)
            if w is None:
                self.timers.pop(name)
                self.save_timers()
            elif not w.checked:
                continue  # wait for the first check after start-up
            elif not w.on:  # TV turned off -> session over, drop its timer
                left = (end - now).total_seconds()
                if left > 60:
                    self.log_event(name, "timer_dropped", f"TV went OFF with {hm(left)} left on the timer")
                self.timers.pop(name)
                self.alerted.discard(name)
                self.save_timers()
            elif now >= end and name not in self.alerted:
                self.alerted.add(name)
                self.log_event(name, "time_up", "")
                self.root.after(50, lambda n=name: self.alert(n))

    def enforce(self):
        """A TV should only be on while a timer runs; warn, log, and optionally sleep it."""
        if not (self.cfg["require_timer"] or self.cfg["force_sleep"]):
            self.violation.clear()
            return
        now = datetime.now()
        grace = max(5, int(self.cfg["grace"]))
        for tv in self.cfg["tvs"]:
            name = tv["name"]
            w = self.watchers.get(name)
            if not (w and w.on and w.checked and w.since):
                self.violation.pop(name, None)
                continue
            end = self.timers.get(name)
            if end and now < end:
                self.violation.pop(name, None)
                continue
            since = datetime.strptime(w.since, FMT)
            if end:
                since = max(since, end)
            v = self.violation.setdefault(name, {"since": since, "logged": False, "last_try": None,
                                                 "tries": 0, "gave_up": False})
            waited = (now - v["since"]).total_seconds()
            if waited < grace:
                continue
            if not v["logged"]:
                v["logged"] = True
                self.log_event(name, "overtime" if end else "no_timer",
                               f"{hm(waited)} without a running timer")
                self.notify(f"{name}: the paid time ended but the TV is still ON ({hm(waited)})" if end else
                            f"{name}: the TV is ON and nobody started a timer ({hm(waited)})", alert=True)
            if (self.cfg["force_sleep"] and tv.get("sleep_key") is not None
                    and name not in self.sleeping):
                if v["tries"] < 3:
                    if v["last_try"] is None or (now - v["last_try"]).total_seconds() >= grace:
                        v["last_try"], v["tries"] = now, v["tries"] + 1
                        self.sleep_tv(tv, f"no running timer (try {v['tries']} of 3)")
                elif not v["gave_up"] and (now - v["last_try"]).total_seconds() >= grace:
                    v["gave_up"] = True
                    self.log_event(name, "sleep_ignored",
                                   "still reported ON after 3 sleep commands - check Sleep setup")
                    self.notify(f"{name}: still ON after 3 sleep commands.", alert=True)

    def alert(self, name):
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except ImportError:
            self.root.bell()
        messagebox.showwarning("Time is up", f"Time is up for {name}!", parent=self.root)

    def sleep_tv(self, tv, reason):
        name = tv["name"]
        if name in self.sleeping:
            return
        self.sleeping.add(name)
        ip, port, key = tv["ip"], tv.get("adb_port", 5555), tv["sleep_key"]

        def done(res):
            self.sleeping.discard(name)
            self.log_event(name, "sleep_sent" if res[0] else "sleep_failed", f"{reason}: {res[1]}")

        self.run_async(lambda: adb_send(ip, port, key), done)

    def sleep_now(self):
        name = self.selected()
        if not name:
            return
        tv = self.tv_by_name(name)
        if tv.get("sleep_key") is None:
            messagebox.showinfo("Sleep now", f"Auto-sleep is not set up for {name}.\n"
                                "Select it and click \"Sleep setup\" first.")
            return
        self.sleep_tv(tv, "sent by staff")
        messagebox.showinfo("Sleep now", f"Sleep command sent to {name}.")

    def timer_dialog(self, name):
        d = tk.Toplevel(self.root)
        d.title(f"Timer - {name}")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        res, custom = {}, tk.StringVar()
        f = ttk.Frame(d, padding=18)
        f.pack()
        ttk.Label(f, text=f"How long did the customer pay for?\n{name}", font=(FONT, 12, "bold"),
                  justify="center").grid(row=0, column=0, columnspan=4, pady=(0, 12))

        def choose(m):
            res["m"] = m
            d.destroy()

        for c, m in enumerate((30, 60, 90, 120)):
            price = self.money(m * 60, name)
            ttk.Button(f, text=f"{m} min\n{price}", width=12,
                       command=lambda m=m: choose(m)).grid(row=1, column=c, padx=4, pady=4)
        row = ttk.Frame(f)
        row.grid(row=2, column=0, columnspan=4, pady=(14, 0))
        ttk.Label(row, text="Custom minutes:").pack(side="left", padx=(0, 6))
        e = ttk.Entry(row, textvariable=custom, width=8)
        e.pack(side="left")
        msg = ttk.Label(f, foreground="#c00000")
        msg.grid(row=3, column=0, columnspan=4)

        def start_custom(_=None):
            try:
                m = int(custom.get())
                if not 1 <= m <= 1440:
                    raise ValueError
            except ValueError:
                msg.config(text="Enter minutes between 1 and 1440")
                return
            choose(m)

        ttk.Button(row, text="Start", command=start_custom).pack(side="left", padx=6)
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="left")
        e.bind("<Return>", start_custom)
        d.bind("<Escape>", lambda _e: d.destroy())
        e.focus_set()
        self.root.wait_window(d)
        return res.get("m")

    def set_timer(self):
        name = self.selected()
        if not name:
            return
        w = self.watchers.get(name)
        if not (w and w.on):
            messagebox.showinfo("Set timer", f"{name} is OFF.\nSet the timer after the TV is turned on.")
            return
        mins = self.timer_dialog(name)
        if mins:
            self.start_timer(name, mins)

    def start_timer(self, name, mins):
        w = self.watchers.get(name)
        if not (w and w.on):
            messagebox.showinfo("Timer", f"{name} is OFF.\nTurn the TV on first.", parent=self.root)
            return
        paid = self.ask_payment(name, mins)
        if paid is None:
            return
        self.timers[name] = datetime.now() + timedelta(minutes=mins)
        self.alerted.discard(name)
        self.violation.pop(name, None)
        self.save_timers()
        self.log_event(name, "timer_set", f"{mins} min")
        self.record_payment(name, mins, paid)

    def extend_timer(self, name, mins):
        paid = self.ask_payment(name, mins)
        if paid is None:
            return
        now = datetime.now()
        end = self.timers.get(name)
        self.timers[name] = (end if end and end > now else now) + timedelta(minutes=mins)
        self.alerted.discard(name)
        self.violation.pop(name, None)
        self.save_timers()
        self.log_event(name, "timer_extended", f"+{mins} min")
        self.record_payment(name, mins, paid)

    def record_payment(self, name, mins, paid):
        price = self.amount(mins * 60, name)
        self.store.run("INSERT INTO payments(ts,tv,amount,expected,minutes) VALUES(?,?,?,?,?)",
                       (now_s(), name, paid, price, mins))
        cur = self.cfg["currency"]
        note = "" if abs(paid - price) < 0.005 else f" (price was {price:.2f})"
        self.log_event(name, "payment", f"{paid:.2f} {cur} for {mins} min{note}")
        if paid < price - 0.005:
            self.notify(f"{name}: staff recorded {paid:.2f} {cur} for {mins} min, the price is {price:.2f} {cur}.",
                        alert=True)

    def ask_payment(self, name, mins):
        """Ask the staff how much money was received. Returns the amount, or None if cancelled."""
        price = self.amount(mins * 60, name)
        cur = self.cfg["currency"]
        d = tk.Toplevel(self.root)
        d.title("Payment")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        res = {}
        f = ttk.Frame(d, padding=22)
        f.pack()
        ttk.Label(f, justify="center", font=(FONT, 13, "bold"),
                  text=f"{name}  -  {mins} min\nTake  {price:.2f} {cur}  from the customer").pack(pady=(0, 10))
        ttk.Label(f, text="Money received:").pack()
        var = tk.StringVar(value=f"{price:g}")
        e = ttk.Entry(f, textvariable=var, width=10, justify="center", font=(FONT, 16, "bold"))
        e.pack(pady=6)
        e.focus_set()
        e.select_range(0, "end")
        err = ttk.Label(f, foreground="#b91c1c")
        err.pack()

        def ok(_=None):
            try:
                v = float(var.get().replace(",", "."))
                if v < 0 or v > 100000:
                    raise ValueError
            except ValueError:
                err.configure(text="Type the amount, for example 10")
                return
            res["v"] = v
            d.destroy()

        row = ttk.Frame(f)
        row.pack(pady=(10, 0))
        ttk.Button(row, text="Money received - start", command=ok).pack(side="left", padx=4)
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<Escape>", lambda _e: d.destroy())
        self.root.wait_window(d)
        return res.get("v")

    def do_clear(self, name, reason=""):
        if name in self.timers:
            left = (self.timers.pop(name) - datetime.now()).total_seconds()
            self.alerted.discard(name)
            self.save_timers()
            detail = f"{hm(left)} were left" if left > 0 else "after the time had ended"
            self.log_event(name, "timer_cleared", detail + (f" - {reason}" if reason else ""))
            if left > 600:
                self.notify(f"{name}: staff stopped the timer with {hm(left)} left"
                            f"{' (' + reason + ')' if reason else ''}.", alert=True)

    def clear_timer(self):
        name = self.selected()
        if name:
            self.do_clear(name)

    def reason_dialog(self, name, left):
        d = tk.Toplevel(self.root)
        d.title("Stop timer")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        res = {}
        f = ttk.Frame(d, padding=20)
        f.pack()
        ttk.Label(f, justify="center", font=(FONT, 11, "bold"),
                  text=f"Stop the timer for {name}?\n{hm(left)} of paid time is still left.\n"
                       "Why are you stopping it?").pack(pady=(0, 12))

        def pick(text):
            res["r"] = text
            d.destroy()

        for text in ("Customer left early", "Entered by mistake", "Refund / other"):
            ttk.Button(f, text=text, width=28, command=lambda t=text: pick(t)).pack(pady=3)
        ttk.Button(f, text="Cancel (keep the timer)", width=28, command=d.destroy).pack(pady=(10, 0))
        d.bind("<Escape>", lambda _e: d.destroy())
        self.root.wait_window(d)
        return res.get("r")

    def stop_timer(self, name):
        end = self.timers.get(name)
        if not end:
            return
        left = (end - datetime.now()).total_seconds()
        if left > 60:
            reason = self.reason_dialog(name, left)
            if reason:
                self.do_clear(name, reason)
        elif messagebox.askyesno("Stop timer", f"Stop the timer for {name}?", parent=self.root):
            self.do_clear(name)

    def start_custom(self, name):
        mins = self.timer_dialog(name)
        if mins:
            self.start_timer(name, mins)

    # ---- dialogs / actions ----
    def tv_dialog(self, title, name="", ip="", rate=None, editing=False):
        d = tk.Toplevel(self.root)
        d.title(title)
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        n, i = tk.StringVar(value=name), tk.StringVar(value=ip)
        r = tk.StringVar(value="" if rate is None else f"{rate:g}")
        msg, res = tk.StringVar(), {}
        f = ttk.Frame(d, padding=16)
        f.pack()
        for row, (label, var) in enumerate((("Name", n), ("IP address", i),
                                            (f"Price per hour ({self.cfg['currency']})", r))):
            ttk.Label(f, text=label).grid(row=row, column=0, sticky="w", pady=5, padx=(0, 12))
            ttk.Entry(f, textvariable=var, width=26).grid(row=row, column=1, pady=5)
        ttk.Label(f, text=f"Leave the price empty to use the default ({float(self.cfg['rate']):g}).",
                  foreground="#777777").grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Label(f, textvariable=msg, foreground="#555555").grid(row=4, column=0, columnspan=2, pady=6)

        def test():
            msg.set("Testing...")
            d.update_idletasks()
            msg.set("Replies now (looks ON)" if is_up(i.get().strip(), self.cfg)
                    else "No reply (looks OFF)")

        def ok(_=None):
            nm, ipv, rt = n.get().strip(), i.get().strip(), r.get().strip()
            if not nm or not ipv:
                msg.set("Enter a name and an IP address")
                return
            if not valid_host(ipv):
                msg.set("That is not a valid IP address (example: 192.168.1.50)")
                return
            if any(t["ip"] == ipv and t["name"] != name for t in self.cfg["tvs"]):
                msg.set("Another TV already uses that IP address")
                return
            if nm in [t["name"] for t in self.cfg["tvs"]] and not (editing and nm == name):
                msg.set("That name already exists")
                return
            try:
                price = float(rt) if rt else None
                if price is not None and price < 0:
                    raise ValueError
            except ValueError:
                msg.set("Price must be a number")
                return
            res["v"] = (nm, ipv, price)
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=5, column=0, columnspan=2, pady=(6, 0))
        ttk.Button(b, text="Test now", command=test).pack(side="left", padx=4)
        ttk.Button(b, text="Save", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<Escape>", lambda _e: d.destroy())
        self.root.wait_window(d)
        return res.get("v")

    def selected(self):
        sel = self.live.selection()
        if not sel:
            messagebox.showinfo("TV Usage Monitor", "Click a TV in the Live status tab first.")
            self.tabs.select(0)
            return None
        return sel[0]

    def add_tv(self):
        v = self.tv_dialog("Add TV")
        if v:
            tv = {"name": v[0], "ip": v[1]}
            if v[2] is not None:
                tv["rate"] = v[2]
            self.cfg["tvs"].append(tv)
            self.save_cfg()
            self.start_watcher(v[0], v[1])
            self.tabs.select(0)
            self.refresh_live()

    def edit_tv(self):
        old = self.selected()
        if not old:
            return
        tv = self.tv_by_name(old)
        v = self.tv_dialog("Edit TV", tv["name"], tv["ip"], tv.get("rate"), editing=True)
        if v:
            timer = self.timers.get(old)
            self.stop_watcher(old)
            if v[0] != old:  # keep history under the new name
                self.store.run("UPDATE sessions SET tv=? WHERE tv=?", (v[0], old))
                self.store.run("UPDATE events SET tv=? WHERE tv=?", (v[0], old))
                self.live.delete(old)
            if v[1] != tv["ip"]:
                tv.pop("sleep_key", None)  # auto-sleep must be set up again for a new IP
            tv["name"], tv["ip"] = v[0], v[1]
            if v[2] is None:
                tv.pop("rate", None)
            else:
                tv["rate"] = v[2]
            if timer:  # a running timer survives editing the TV
                self.timers[v[0]] = timer
                self.save_timers()
            self.save_cfg()
            self.start_watcher(v[0], v[1])

    def remove_tv(self):
        name = self.selected()
        if name and messagebox.askyesno("Remove TV", f"Stop monitoring '{name}'?\n"
                                        "Its past usage history is kept."):
            self.stop_watcher(name)
            self.cfg["tvs"] = [t for t in self.cfg["tvs"] if t["name"] != name]
            self.save_cfg()

    def sleep_setup(self):
        name = self.selected()
        if not name:
            return
        tv = self.tv_by_name(name)
        if not ADB_OK:
            messagebox.showerror("Sleep setup", "The ADB component is missing.\n"
                                 "If you run from source, install it with:  pip install adb-shell")
            return
        d = tk.Toplevel(self.root)
        d.title(f"Sleep setup - {name}")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        f = ttk.Frame(d, padding=18)
        f.pack()
        ttk.Label(f, justify="left", wraplength=470, text=(
            "This lets the app put an Android TV to sleep.\n\n"
            "On the TV (one time):\n"
            "  1. Settings > About > tap \"Build number\" 7 times.\n"
            "  2. Settings > Developer options > turn on USB debugging\n"
            "     (or Network debugging).\n\n"
            "Then press the buttons below in order. Keep the TV on and the\n"
            "remote in your hand.")).grid(row=0, column=0, columnspan=3, sticky="w")
        port = tk.StringVar(value=str(tv.get("adb_port", 5555)))
        ttk.Label(f, text="ADB port").grid(row=1, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(f, textvariable=port, width=8).grid(row=1, column=1, sticky="w", pady=(10, 0))
        status = tk.StringVar(value="Currently: " + ("auto-sleep is set up." if tv.get("sleep_key") is not None
                                                      else "not set up."))
        ttk.Label(f, textvariable=status, wraplength=470, justify="left",
                  foreground="#0b5394").grid(row=2, column=0, columnspan=3, sticky="w", pady=12)
        chosen, info = {"key": None}, {}
        ip = tv["ip"]

        def get_port():
            try:
                return int(port.get())
            except ValueError:
                status.set("The port must be a number (usually 5555).")
                return None

        def do_connect():
            p = get_port()
            if p is None:
                return
            status.set("Connecting... if a popup appears on the TV, choose \"Always allow\" and press OK.")
            self.run_async(lambda: adb_send(ip, p), lambda r: status.set(
                "Connected. Now press \"2. Test sleep\"." if r[0] else
                f"Could not connect: {r[1]}\nCheck the IP, that debugging is on, and accept the popup on the TV."))

        def analyze():
            p = int(port.get())
            status.set("Checking how the sleeping TV looks on the network (about 10 seconds)...")

            def work():
                time.sleep(10)
                ping_up = is_up(ip, dict(self.cfg, check="ping"))
                tcp_up = is_up(ip, dict(self.cfg, check="tcp", tcp_port=p))
                return True, (ping_up, tcp_up)

            def after(r):
                ping_up, tcp_up = r[1]
                info["ping"], info["tcp"] = ping_up, tcp_up
                if not ping_up:
                    note = "While asleep the TV stops answering ping, so normal detection works."
                elif not tcp_up:
                    note = (f"While asleep the TV still answers ping but not port {p}. "
                            f"Detection by TCP port {p} will show it as OFF (Save will offer to switch).")
                else:
                    note = ("While asleep this TV still answers ping and the ADB port, so the app cannot "
                            "tell asleep from on. Auto-sleep still works, but hours may be over-counted.")
                status.set(note + "\nWake the TV with the remote, then press Save.")
                save_btn.state(["!disabled"])

            self.run_async(work, after)

        def do_test(key):
            p = get_port()
            if p is None:
                return
            status.set("Sending the command...")

            def after(r):
                if not r[0]:
                    status.set(f"Failed: {r[1]}")
                    return
                if messagebox.askyesno("Test", "Did the TV go to sleep?", parent=d):
                    chosen["key"] = key
                    analyze()
                else:
                    status.set("Wake the TV with the remote and try the other test button.")

            self.run_async(lambda: adb_send(ip, p, key), after)

        def save():
            tv["sleep_key"], tv["adb_port"] = chosen["key"], int(port.get())
            if (info.get("ping") and info.get("tcp") is False
                    and (self.cfg["check"] != "tcp" or int(self.cfg["tcp_port"]) != tv["adb_port"])):
                if messagebox.askyesno("Detection", f"Use TCP port {tv['adb_port']} to detect ON/OFF?\n"
                                       "(Applies to all TVs, so say No if other TVs are not Android.)",
                                       parent=d):
                    self.cfg.update(check="tcp", tcp_port=tv["adb_port"])
            self.save_cfg()
            d.destroy()

        def remove():
            tv.pop("sleep_key", None)
            self.save_cfg()
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=3, column=0, columnspan=3)
        ttk.Button(b, text="1. Connect", command=do_connect).pack(side="left", padx=3)
        ttk.Button(b, text="2. Test sleep", command=lambda: do_test(223)).pack(side="left", padx=3)
        ttk.Button(b, text="Test power key", command=lambda: do_test(26)).pack(side="left", padx=3)
        b2 = ttk.Frame(f)
        b2.grid(row=4, column=0, columnspan=3, pady=(12, 0))
        save_btn = ttk.Button(b2, text="Save", command=save)
        save_btn.state(["disabled"])
        save_btn.pack(side="left", padx=3)
        ttk.Button(b2, text="Remove auto-sleep", command=remove).pack(side="left", padx=3)
        ttk.Button(b2, text="Close", command=d.destroy).pack(side="left", padx=3)
        d.bind("<Escape>", lambda _e: d.destroy())

    def pricing(self):
        d = tk.Toplevel(self.root)
        d.title("Pricing")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        f = ttk.Frame(d, padding=18)
        f.pack()
        cur = tk.StringVar(value=self.cfg["currency"])
        default = tk.StringVar(value=f"{float(self.cfg['rate']):g}")
        ttk.Label(f, text="Default price per hour").grid(row=0, column=0, sticky="w", pady=5, padx=(0, 14))
        ttk.Entry(f, textvariable=default, width=12).grid(row=0, column=1, pady=5, sticky="w")
        ttk.Label(f, text="Currency label").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(f, textvariable=cur, width=12).grid(row=1, column=1, pady=5, sticky="w")
        ttk.Separator(f).grid(row=2, column=0, columnspan=3, sticky="ew", pady=10)
        ttk.Label(f, text="Price per hour for each TV", font=(FONT, 10, "bold")).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(0, 4))
        rows = {}
        if not self.cfg["tvs"]:
            ttk.Label(f, text="Add TVs first to give each one its own price.",
                      foreground="#777777").grid(row=4, column=0, columnspan=3, sticky="w")
        for r, tv in enumerate(self.cfg["tvs"], start=4):
            v = tk.StringVar(value="" if tv.get("rate") is None else f"{float(tv['rate']):g}")
            rows[tv["name"]] = v
            ttk.Label(f, text=tv["name"]).grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(f, textvariable=v, width=12).grid(row=r, column=1, pady=3, sticky="w")
            ttk.Label(f, text="empty = default", foreground="#777777").grid(row=r, column=2, padx=8)
        last = 4 + max(len(rows), 1)
        ttk.Label(f, foreground="#777777", justify="left",
                  text="Revenue = hours x price. Changing a price also changes\n"
                       "the revenue shown for past days.").grid(row=last, column=0, columnspan=3,
                                                                  sticky="w", pady=(10, 4))
        msg = ttk.Label(f, foreground="#c00000")
        msg.grid(row=last + 1, column=0, columnspan=3)

        def ok(_=None):
            try:
                new_default = float(default.get())
                new_rates = {}
                for name, v in rows.items():
                    txt = v.get().strip()
                    new_rates[name] = float(txt) if txt else None
                if new_default < 0 or any(x is not None and x < 0 for x in new_rates.values()):
                    raise ValueError
            except ValueError:
                msg.config(text="Prices must be numbers (0 or more)")
                return
            self.cfg["rate"], self.cfg["currency"] = new_default, cur.get().strip()
            for tv in self.cfg["tvs"]:
                if new_rates[tv["name"]] is None:
                    tv.pop("rate", None)
                else:
                    tv["rate"] = new_rates[tv["name"]]
            self.save_cfg()
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=last + 2, column=0, columnspan=3, pady=(6, 0))
        ttk.Button(b, text="Save", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<Escape>", lambda _e: d.destroy())

    def settings(self):
        d = tk.Toplevel(self.root)
        d.title("Settings")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        f = ttk.Frame(d, padding=18)
        f.pack()
        v = {"check": tk.StringVar(value=self.cfg["check"]),
             "tcp_port": tk.StringVar(value=str(self.cfg["tcp_port"])),
             "interval": tk.StringVar(value=str(self.cfg["interval"])),
             "fails": tk.StringVar(value=str(self.cfg["fails"])),
             "grace": tk.StringVar(value=str(self.cfg["grace"])),
             "require_timer": tk.BooleanVar(value=self.cfg["require_timer"]),
             "force_sleep": tk.BooleanVar(value=self.cfg["force_sleep"]),
             "autostart": tk.BooleanVar(value=autostart_enabled()),
             "tg_token": tk.StringVar(value=self.cfg.get("tg_token", "")),
             "tg_chat": tk.StringVar(value=str(self.cfg.get("tg_chat", ""))),
             "tg_report_time": tk.StringVar(value=self.cfg.get("tg_report_time", "23:30")),
             "tg_alerts": tk.BooleanVar(value=self.cfg.get("tg_alerts", True)),
             "hc_url": tk.StringVar(value=self.cfg.get("hc_url", ""))}
        g = ttk.LabelFrame(f, text=" Phone alerts (Telegram) ", padding=10)
        g.grid(row=0, column=2, rowspan=12, sticky="n", padx=(26, 0))
        ttk.Label(g, justify="left", foreground="#555555",
                  text="1. In Telegram open @BotFather, send /newbot and\n    copy the token it gives you.\n"
                       "2. Open your new bot and send it any message.\n3. Press  Find my chat ID.").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(g, text="Bot token").grid(row=1, column=0, sticky="w")
        ttk.Entry(g, textvariable=v["tg_token"], width=44, show="*").grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(g, text="Chat ID").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(g, textvariable=v["tg_chat"], width=18).grid(row=4, column=0, sticky="w")
        find_btn = ttk.Button(g, text="Find my chat ID")
        find_btn.grid(row=4, column=1, sticky="w", padx=6)
        ttk.Label(g, text="Send the daily report at (HH:MM)").grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(g, textvariable=v["tg_report_time"], width=8).grid(row=6, column=0, sticky="w")
        ttk.Checkbutton(g, text="Send instant alerts (TV on with no timer, wrong PIN,\nunder-paid session, monitor offline...)",
                        variable=v["tg_alerts"]).grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(g, text="Shop-PC watchdog link (optional, from healthchecks.io -\n"
                          "it messages you if the PC or internet at the shop goes down)",
                  foreground="#555555").grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Entry(g, textvariable=v["hc_url"], width=44).grid(row=9, column=0, columnspan=2, sticky="w")
        tb = ttk.Frame(g)
        tb.grid(row=10, column=0, columnspan=2, sticky="w", pady=(10, 0))
        test_btn = ttk.Button(tb, text="Send test message")
        test_btn.pack(side="left", padx=(0, 6))
        rep_btn = ttk.Button(tb, text="Send today's report now")
        rep_btn.pack(side="left")

        def creds():
            return v["tg_token"].get().strip(), v["tg_chat"].get().strip()

        def tg_job(fn):
            def work():
                try:
                    return fn()
                except TgError as e:
                    return False, str(e)
            return work

        def find_chat():
            tok, _ = creds()
            if not tok:
                messagebox.showinfo("Telegram", "Paste the bot token first.", parent=d)
                return

            def job():
                r = tg_api(tok, "getUpdates")
                ids = [u["message"]["chat"]["id"] for u in r.get("result", []) if "message" in u]
                return (True, ids[-1]) if ids else (False, "Nothing found. Send any message to your bot, then press again.")

            def done(res):
                if res[0]:
                    v["tg_chat"].set(str(res[1]))
                else:
                    messagebox.showinfo("Telegram", res[1], parent=d)

            self.run_async(tg_job(job), done)

        def send_text(text, ok_msg):
            tok, chat = creds()
            if not (tok and chat):
                messagebox.showinfo("Telegram", "Fill in the bot token and the chat ID first.", parent=d)
                return

            def job():
                tg_api(tok, "sendMessage", {"chat_id": chat, "text": text})
                return True, ok_msg

            self.run_async(tg_job(job), lambda res: messagebox.showinfo(
                "Telegram", res[1] if res[0] else f"Failed: {res[1]}", parent=d))

        find_btn.configure(command=find_chat)
        test_btn.configure(command=lambda: send_text("Test message from TV Usage Monitor - phone alerts work.",
                                                     "Sent. Check Telegram."))
        rep_btn.configure(command=lambda: send_text(self.build_report(datetime.now().date()),
                                                    "Sent. Check Telegram."))
        rows = (("Detection method", ttk.Combobox(f, textvariable=v["check"], values=("ping", "tcp"),
                                                  state="readonly", width=10)),
                ("TCP port (tcp only)", ttk.Entry(f, textvariable=v["tcp_port"], width=12)),
                ("Check every (seconds)", ttk.Entry(f, textvariable=v["interval"], width=12)),
                ("Failed checks before OFF", ttk.Entry(f, textvariable=v["fails"], width=12)))
        for r, (label, w) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=5, padx=(0, 12))
            w.grid(row=r, column=1, pady=5, sticky="w")
        ttk.Label(f, text="Tip: if a TV still answers ping in standby, use tcp\n"
                          "(Samsung 8001, LG 3000, Android TV 5555).",
                  foreground="#777777").grid(row=4, column=0, columnspan=2, pady=(2, 8), sticky="w")
        ttk.Separator(f).grid(row=5, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Checkbutton(f, text="Warn and log when a TV is on without a running timer",
                        variable=v["require_timer"]).grid(row=6, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Checkbutton(f, text="Put the TV to sleep when it has no running timer\n"
                                "(only TVs with Sleep setup done)",
                        variable=v["force_sleep"]).grid(row=7, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Label(f, text="Grace period (seconds)").grid(row=8, column=0, sticky="w", pady=5)
        ttk.Entry(f, textvariable=v["grace"], width=12).grid(row=8, column=1, pady=5, sticky="w")

        def ok(_=None):
            tok, chat = creds()
            hc, rt = v["hc_url"].get().strip(), v["tg_report_time"].get().strip()
            if (tok and not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{20,}", tok)) or \
                    (chat and not re.fullmatch(r"-?\d+", chat)) or \
                    not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", rt) or (hc and not hc.startswith("http")):
                messagebox.showerror("Settings", "Check the Telegram fields:\nthe token looks like 123456789:ABC...,\n"
                                     "the chat ID is a number, the time is like 23:30,\nthe watchdog link starts with https.",
                                     parent=d)
                return
            try:
                self.cfg.update(tg_token=tok, tg_chat=chat, tg_report_time=rt, hc_url=hc,
                                tg_alerts=bool(v["tg_alerts"].get()))
                self.cfg.update(check=v["check"].get(), tcp_port=int(v["tcp_port"].get()),
                                interval=max(1, int(v["interval"].get())),
                                fails=max(1, int(v["fails"].get())),
                                grace=max(5, int(v["grace"].get())),
                                require_timer=bool(v["require_timer"].get()),
                                force_sleep=bool(v["force_sleep"].get()))
                if sys.platform == "win32":
                    set_autostart(bool(v["autostart"].get()))
            except ValueError:
                messagebox.showerror("Settings", "Port, interval, failed checks and grace must be numbers.")
                return
            self.violation.clear()
            self.save_cfg()
            d.destroy()

        ttk.Checkbutton(f, text="Start the app when Windows starts", variable=v["autostart"],
                        state="normal" if sys.platform == "win32" else "disabled").grid(
            row=9, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Button(f, text="Change owner PIN...", command=self.change_pin).grid(
            row=10, column=0, columnspan=2, sticky="w", pady=(6, 2))
        b = ttk.Frame(f)
        b.grid(row=11, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(b, text="Save", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<Escape>", lambda _e: d.destroy())

    def export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="tv_usage.csv",
                                            filetypes=[("CSV file", "*.csv")])
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["tv", "day", "start", "end", "duration_hours", f"est_revenue_{self.cfg['currency']}"])
            for tv, s, e, running in self.intervals():
                hrs = (e - s).total_seconds() / 3600
                w.writerow([tv, s.strftime("%A"), s.strftime(FMT),
                            "running" if running else e.strftime(FMT), round(hrs, 2),
                            round(hrs * self.rate_for(tv), 2)])
        messagebox.showinfo("Export", f"Saved to {path}")

    # ---- owner PIN ----
    def mark_active(self, _e=None):
        self.last_activity = time.time()

    @staticmethod
    def _hash_pin(pin, salt):
        return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 100000).hex()

    def set_pin(self, pin):
        salt = os.urandom(16)
        self.cfg["pin"] = {"salt": salt.hex(), "hash": self._hash_pin(pin, salt)}
        self.save_cfg()

    def pin_ok(self, pin):
        p = self.cfg.get("pin")
        if not p:
            return True
        return hmac.compare_digest(self._hash_pin(pin, bytes.fromhex(p["salt"])), p["hash"])

    def ask_pin(self, title, prompt, confirm=False):
        d = tk.Toplevel(self.root)
        d.title(title)
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        p1, p2, res = tk.StringVar(), tk.StringVar(), {}
        f = ttk.Frame(d, padding=20)
        f.pack()
        ttk.Label(f, text=prompt, wraplength=300, justify="left").grid(
            row=0, column=0, columnspan=2, pady=(0, 12), sticky="w")
        ttk.Label(f, text="PIN").grid(row=1, column=0, sticky="w", pady=4)
        e1 = ttk.Entry(f, textvariable=p1, show="*", width=16)
        e1.grid(row=1, column=1, pady=4)
        if confirm:
            ttk.Label(f, text="Repeat PIN").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 10))
            ttk.Entry(f, textvariable=p2, show="*", width=16).grid(row=2, column=1, pady=4)
        msg = ttk.Label(f, foreground="#c00000")
        msg.grid(row=3, column=0, columnspan=2)

        def ok(_=None):
            pin = p1.get().strip()
            if confirm:
                if len(pin) < 4 or not pin.isdigit():
                    msg.config(text="Use at least 4 digits")
                    return
                if pin != p2.get().strip():
                    msg.config(text="The two PINs do not match")
                    return
            elif not pin:
                return
            res["pin"] = pin
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=4, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(b, text="OK", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<Escape>", lambda _e: d.destroy())
        e1.focus_set()
        self.root.wait_window(d)
        return res.get("pin")

    def change_pin(self):
        pin = self.ask_pin("New PIN", "Choose a new owner PIN (4 or more digits).", confirm=True)
        if pin:
            self.set_pin(pin)
            messagebox.showinfo("Owner PIN", "The PIN was changed.")

    def verify_owner(self, title, prompt):
        """Ask for the PIN; 3 wrong tries lock the prompt for 30 s, then 2 min, then 10 min."""
        left = self.pin_locked_until - time.time()
        if left > 0:
            messagebox.showwarning(title, f"Too many wrong PINs.\nTry again in {int(left) + 1} seconds.",
                                   parent=self.root)
            return False
        pin = self.ask_pin(title, prompt)
        if pin is None:
            return False
        if self.pin_ok(pin):
            self.pin_fails = 0
            return True
        self.pin_fails += 1
        self.log_event("-", "pin_failed", f"attempt {self.pin_fails}")
        if self.pin_fails % 3 == 0:
            self.notify(f"Someone entered the wrong owner PIN {self.pin_fails} times.", alert=True)
        if self.pin_fails % 3 == 0:
            wait = (30, 120, 600)[min(self.pin_fails // 3 - 1, 2)]
            self.pin_locked_until = time.time() + wait
            messagebox.showerror(title, f"Wrong PIN.\nLocked for {wait} seconds.", parent=self.root)
        else:
            messagebox.showerror(title, "Wrong PIN.", parent=self.root)
        return False

    def enter_owner(self):
        if not self.cfg.get("pin"):
            pin = self.ask_pin("Create owner PIN", "Choose an owner PIN (4 or more digits). Staff cannot "
                               "open the owner area or close the app without it.", confirm=True)
            if not pin:
                return
            self.set_pin(pin)
        elif not self.verify_owner("Owner PIN", "Enter the owner PIN:"):
            return
        self.show_owner()

    def show_owner(self):
        self.staff_frame.pack_forget()
        self.root.attributes("-fullscreen", False)
        self.owner_frame.pack(fill="both", expand=True)
        self.mode = "owner"
        self.last_activity = time.time()
        self.attn_sig = None
        try:
            self.refresh_attention()
        except Exception:
            log_error(f"attention: {traceback.format_exc()}")

    def show_staff(self):
        for w in self.root.winfo_children():
            if isinstance(w, tk.Toplevel):
                w.destroy()
        self.owner_frame.pack_forget()
        self.staff_frame.pack(fill="both", expand=True)
        self.mode = "staff"

    def toggle_fullscreen(self):
        self.root.attributes("-fullscreen", not bool(self.root.attributes("-fullscreen")))

    # ---- staff screen (big tiles) ----
    def build_staff(self):
        bg = "#f3f4f6"
        self.staff_frame = tk.Frame(self.root, bg=bg)
        head = tk.Frame(self.staff_frame, bg="#1f2937")
        head.pack(fill="x")
        tk.Label(head, text="TV Control", bg="#1f2937", fg="white",
                 font=(FONT, 20, "bold")).pack(side="left", padx=16, pady=10)
        ttk.Button(head, text="Owner", command=self.enter_owner).pack(side="right", padx=12)
        ttk.Button(head, text="Full screen", command=self.toggle_fullscreen).pack(side="right")
        self.clock_var = tk.StringVar()
        tk.Label(head, textvariable=self.clock_var, bg="#1f2937", fg="#cbd5e1",
                 font=(FONT, 14)).pack(side="right", padx=16)
        self.tiles_frame = tk.Frame(self.staff_frame, bg=bg)
        self.tiles_frame.pack(fill="both", expand=True, padx=8, pady=8)
        self.tiles = {}

    def rebuild_tiles(self):
        for w in self.tiles_frame.winfo_children():
            w.destroy()
        for i in range(10):  # reset the grid left over from the previous layout
            self.tiles_frame.columnconfigure(i, weight=0, uniform="")
            self.tiles_frame.rowconfigure(i, weight=0, uniform="")
        self.tiles = {}
        tvs = self.cfg["tvs"]
        n = len(tvs)
        if n == 0:
            tk.Label(self.tiles_frame, bg="#f3f4f6", fg="#6b7280", font=(FONT, 16), justify="center",
                     text="No TVs yet.\nAsk the owner to add the TVs.").pack(expand=True)
            return
        cols = 1 if n == 1 else 2 if n <= 4 else 3 if n <= 9 else 4
        for c in range(cols):
            self.tiles_frame.columnconfigure(c, weight=1, uniform="tile")
        for r in range((n + cols - 1) // cols):
            self.tiles_frame.rowconfigure(r, weight=1, uniform="tile")
        for i, tv in enumerate(tvs):
            name = tv["name"]
            fr = tk.Frame(self.tiles_frame, highlightthickness=3, padx=14, pady=10)
            fr.grid(row=i // cols, column=i % cols, sticky="nsew", padx=8, pady=8)
            name_l = tk.Label(fr, text=name, font=(FONT, 20, "bold"))
            name_l.pack(anchor="w")
            state_l = tk.Label(fr, font=(FONT, 12, "bold"))
            state_l.pack(anchor="w")
            time_l = tk.Label(fr, font=(FONT, 36, "bold"))
            time_l.pack(expand=True)
            info_l = tk.Label(fr, font=(FONT, 10))
            info_l.pack()
            start_f = tk.Frame(fr)
            for m in (30, 60, 90):
                tk.Button(start_f, text=f"{m} min\n{self.money(m * 60, name)}", font=(FONT, 11, "bold"),
                          width=9, height=2,
                          command=lambda n=name, m=m: self.start_timer(n, m)).pack(side="left", padx=3)
            tk.Button(start_f, text="Other\ntime", font=(FONT, 11, "bold"), width=9, height=2,
                      command=lambda n=name: self.start_custom(n)).pack(side="left", padx=3)
            run_f = tk.Frame(fr)
            for m in (15, 30):
                tk.Button(run_f, text=f"+{m} min", font=(FONT, 11, "bold"), width=9, height=2,
                          command=lambda n=name, m=m: self.extend_timer(n, m)).pack(side="left", padx=3)
            tk.Button(run_f, text="Stop", font=(FONT, 11, "bold"), width=9, height=2, fg="#b91c1c",
                      command=lambda n=name: self.stop_timer(n)).pack(side="left", padx=3)
            self.tiles[name] = {"frame": fr, "labels": (name_l, state_l, time_l, info_l),
                                "start": start_f, "run": run_f, "mode": None}

    def update_tiles(self):
        sig = tuple((t["name"], self.rate_for(t["name"])) for t in self.cfg["tvs"]) + (self.cfg["currency"],)
        if sig != self.tile_sig:
            self.tile_sig = sig
            self.rebuild_tiles()
        now = datetime.now()
        self.clock_var.set(f"{now:%A %d %b   %H:%M:%S}")
        flash = now.second % 2 == 0
        for tv in self.cfg["tvs"]:
            name = tv["name"]
            t = self.tiles.get(name)
            if not t:
                continue
            w = self.watchers.get(name)
            on = bool(w and w.on)
            size = 36
            if name in self.timers:
                left = (self.timers[name] - now).total_seconds()
                if left > 0:
                    state, big, color, mode = "Time running", hms(left), "#bbf7d0", "run"
                else:
                    state, big, mode = "TIME IS UP", f"+{hms(-left)}", "run"
                    color = "#fecaca" if flash else "#f87171"
            elif on:
                state, big, size, mode = ("ON - no timer!" if self.cfg["require_timer"] else "ON",
                                          "Start a timer", 22, "start")
                color = "#fde68a" if self.cfg["require_timer"] else "#dcfce7"
            else:
                state, big, color, mode = "Free (TV is off)", "-", "#e5e7eb", "none"
            name_l, state_l, time_l, info_l = t["labels"]
            fg = "#6b7280" if mode == "none" else "#111827"
            for lbl in t["labels"]:
                lbl.configure(bg=color, fg=fg)
            t["frame"].configure(bg=color, highlightbackground=color)
            t["start"].configure(bg=color)
            t["run"].configure(bg=color)
            state_l.configure(text=state)
            time_l.configure(text=big, font=(FONT, size, "bold"))
            info_l.configure(text=f"{self.rate_for(name):g} {self.cfg['currency']} per hour")
            if t["mode"] != mode:
                t["start"].pack_forget()
                t["run"].pack_forget()
                if mode == "start":
                    t["start"].pack(pady=(6, 0))
                elif mode == "run":
                    t["run"].pack(pady=(6, 0))
                t["mode"] = mode

    def on_close(self):
        if self.cfg.get("pin") and self.mode == "staff":
            if not self.verify_owner("Close the app", "Enter the owner PIN to close the app:"):
                return
        elif not messagebox.askyesno("Exit", "Monitoring stops while the app is closed.\nExit now?"):
            return
        for name in list(self.watchers):
            self.stop_watcher(name, keep_timer=True)
        try:
            self.store.set_meta("heartbeat", now_s())
            self.log_event("-", "app_stop", "")
            self.notify_now("The monitor app was CLOSED on the shop PC. Nothing is recorded until it is started again.")
        except Exception:
            log_error(f"closing: {traceback.format_exc()}")
        self.root.destroy()


def acquire_single_instance():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", SINGLE_PORT))
        sock.listen(1)
    except OSError:
        return None
    return sock


if __name__ == "__main__":
    if sys.platform == "win32":
        try:  # sharp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    instance_lock = acquire_single_instance()  # keep a reference so the port stays taken
    root = tk.Tk()
    if instance_lock is None:
        root.withdraw()
        messagebox.showinfo("TV Usage Monitor", "The app is already running.\nLook for it in the taskbar.")
        sys.exit(0)
    root.report_callback_exception = lambda *exc: log_error("".join(traceback.format_exception(*exc)))
    App(root)
    root.mainloop()
