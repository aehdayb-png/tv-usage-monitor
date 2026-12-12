"""
TV Usage Monitor (GUI) - for a PlayStation gaming shop. Runs on a Windows PC.
The TVs need no software. Checks each TV every few seconds (ping or TCP port),
logs ON/OFF sessions, and shows:
  - live status, a running "On for" clock and "Last online" time per TV
  - session countdown timers with an alert when time is up
  - hours and estimated revenue per day, with a price per hour for each TV
  - a full session log you can export to CSV

Run:    python TV_Usage_Monitor.py        (Python 3.8+, no extra packages)
Build:  pip install pyinstaller
        pyinstaller --onefile --noconsole --name TVUsageMonitor TV_Usage_Monitor.py
Data is stored in %APPDATA%\\TVUsageMonitor (config.json, usage.db).
"""
import csv
import json
import os
import platform
import socket
import sqlite3
import subprocess
import threading
from datetime import datetime, timedelta
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "TVUsageMonitor")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
DB_FILE = os.path.join(APP_DIR, "usage.db")
FMT = "%Y-%m-%d %H:%M:%S"
FONT = "Segoe UI"
DEFAULT_CFG = {"tvs": [], "check": "ping", "tcp_port": 8001, "interval": 10, "fails": 3,
               "rate": 10.0, "currency": "SAR"}


# ------------------------------- helpers -----------------------------------
def now_s():
    return datetime.now().strftime(FMT)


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
    if cfg["check"] == "tcp":
        try:
            with socket.create_connection((ip, int(cfg["tcp_port"])), timeout=2):
                return True
        except OSError:
            return False
    win = platform.system() == "Windows"
    cmd = ["ping", "-n", "1", "-w", "1500", ip] if win else ["ping", "-c", "1", "-W", "2", ip]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5,
                           creationflags=0x08000000 if win else 0)  # no console flash
        return "TTL=" in r.stdout.upper()  # a real reply, not "host unreachable"
    except Exception:
        return False


class Store:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.run("""CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, tv TEXT,
            start TEXT, end TEXT, last_seen TEXT)""")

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

    def run(self):
        fails, sid = 0, None
        store = self.app.store
        while not self.stop_evt.is_set():
            cfg = self.app.cfg
            up = is_up(self.ip, cfg)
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
            self.stop_evt.wait(max(1, int(cfg["interval"])))
        if sid is not None:  # stopped by user / app closing
            store.run("UPDATE sessions SET end=last_seen WHERE id=?", (sid,))


# --------------------------------- GUI -------------------------------------
class App:
    def __init__(self, root):
        os.makedirs(APP_DIR, exist_ok=True)
        self.root = root
        self.cfg = self.load_cfg()
        self.store = Store(DB_FILE)
        self.store.run("UPDATE sessions SET end=last_seen WHERE end IS NULL")  # close stale
        self.watchers = {}
        self.timers = {}          # tv name -> datetime when its paid time ends
        self.alerted = set()      # timers that already showed their alert
        self.per_day_cache = {}
        self.last_online = {}     # tv name -> datetime it was last seen ON
        self.daily_cols = None
        self.tick_n = 0

        root.title("TV Usage Monitor")
        root.geometry("1100x640")
        root.minsize(900, 500)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.setup_style()
        self.build_ui()
        for tv in self.cfg["tvs"]:
            self.start_watcher(tv["name"], tv["ip"])
        self.tick()

    # ---- config / pricing ----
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

    def rate_for(self, name):
        for tv in self.cfg["tvs"]:
            if tv["name"] == name and tv.get("rate") is not None:
                return float(tv["rate"])
        return float(self.cfg["rate"])

    def amount(self, seconds, name):
        return seconds / 3600 * self.rate_for(name)

    def money(self, seconds, name):
        return f"{self.amount(seconds, name):.2f} {self.cfg['currency']}"

    # ---- watchers ----
    def start_watcher(self, name, ip):
        w = Watcher(self, name, ip)
        self.watchers[name] = w
        w.start()

    def stop_watcher(self, name):
        w = self.watchers.pop(name, None)
        self.timers.pop(name, None)
        self.alerted.discard(name)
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
        bar = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        bar.pack(fill="x")

        def group(buttons):
            for text, cmd in buttons:
                ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))
            ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8, pady=2)

        group([("+  Add TV", self.add_tv), ("Edit", self.edit_tv), ("Remove", self.remove_tv)])
        group([("Set timer", self.set_timer), ("Clear timer", self.clear_timer)])
        group([("Pricing", self.pricing), ("Settings", self.settings)])
        ttk.Button(bar, text="Export CSV", command=self.export_csv).pack(side="left")

        cards = ttk.Frame(self.root, padding=(5, 6))
        cards.pack(fill="x", padx=5)
        self.hours_var = self.card(cards, "Today's hours (all TVs)")
        self.rev_var = self.card(cards, "Today's revenue")
        self.on_var = self.card(cards, "TVs ON now")

        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=10, pady=(6, 8))

        live = ttk.Frame(self.tabs)
        self.tabs.add(live, text="  Live status  ")
        self.live = self.make_tree(live, ("TV", "Status", "On for", "Last online", "Today",
                                          "Revenue today", "Price/hr", "Timer"),
                                   (150, 80, 90, 230, 90, 120, 100, 160))
        self.live.tag_configure("on", foreground="#0a7d0a")
        self.live.tag_configure("off", foreground="#777777")
        self.live.tag_configure("over", foreground="#b00000", background="#ffe0e0")
        self.live.bind("<Double-1>", self.on_double_click)
        self.live.bind("<Button-3>", self.popup_menu)
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Set timer...", command=self.set_timer)
        self.menu.add_command(label="Clear timer", command=self.clear_timer)
        self.menu.add_separator()
        self.menu.add_command(label="Edit...", command=self.edit_tv)
        self.menu.add_command(label="Remove...", command=self.remove_tv)
        self.empty_lbl = ttk.Label(self.live, justify="center", foreground="#777777",
                                   font=(FONT, 13),
                                   text="No TVs yet.\n\nClick  \"+  Add TV\"  above, enter a name and the\n"
                                        "TV's IP address, then press  \"Test now\".")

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

        self.status_var = tk.StringVar()
        ttk.Label(self.root, textvariable=self.status_var, relief="sunken", anchor="w",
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
    def intervals(self):
        rows = self.store.run("SELECT tv,start,COALESCE(end,last_seen),end IS NULL FROM sessions "
                              "ORDER BY start", fetch=True)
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
        if self.tick_n % 5 == 0:          # heavier refresh every 5 seconds
            ivs = self.intervals()
            self.per_day_cache = self.per_day(ivs)
            self.last_online = {}
            for tv, s, e, _ in ivs:
                if tv not in self.last_online or e > self.last_online[tv]:
                    self.last_online[tv] = e
            self.refresh_daily()
            self.refresh_sessions(ivs)
        self.tick_n += 1
        self.check_timers()
        self.refresh_live()
        self.refresh_summary()

    def refresh_summary(self):
        today = datetime.now().date()
        secs = sum(v for (tv, d), v in self.per_day_cache.items() if d == today)
        rev = sum(self.amount(v, tv) for (tv, d), v in self.per_day_cache.items() if d == today)
        on = sum(1 for w in self.watchers.values() if w.on)
        self.hours_var.set(hm(secs))
        self.rev_var.set(f"{rev:.2f} {self.cfg['currency']}")
        self.on_var.set(f"{on} of {len(self.watchers)}")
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
            vals = (name, "● ON" if on else "○ OFF", on_for, last, hm(secs),
                    self.money(secs, name), f"{self.rate_for(name):g} {self.cfg['currency']}", timer)
            if self.live.exists(name):
                self.live.item(name, values=vals, tags=(tag,))
            else:
                self.live.insert("", "end", iid=name, values=vals, tags=(tag,))

    def refresh_daily(self):
        names = [tv["name"] for tv in self.cfg["tvs"]]
        cols = ["Date", "Day"] + names + ["Total", "Revenue"]
        if self.daily is None or self.daily_cols != cols:  # rebuild when TV list changes
            for w in self.daily_holder.winfo_children():
                w.destroy()
            self.daily = self.make_tree(self.daily_holder, cols, [110, 110] + [110] * len(names) + [110, 130])
            self.daily_cols = cols
        for iid in self.daily.get_children():
            self.daily.delete(iid)
        tot_s, tot_r = {}, {}
        for (tv, d), v in self.per_day_cache.items():  # totals include removed TVs' history
            tot_s[d] = tot_s.get(d, 0) + v
            tot_r[d] = tot_r.get(d, 0) + self.amount(v, tv)
        today = datetime.now().date()
        for i in range(int(self.range_var.get().split()[0])):
            d = today - timedelta(days=i)
            secs = [self.per_day_cache.get((n, d), 0) for n in names]
            self.daily.insert("", "end", values=[d.isoformat(), d.strftime("%A")] +
                              [hm(s) if s else "-" for s in secs] +
                              [hm(tot_s[d]) if d in tot_s else "-",
                               f"{tot_r[d]:.2f} {self.cfg['currency']}" if d in tot_r else "-"])

    def refresh_sessions(self, ivs):
        for iid in self.sess.get_children():
            self.sess.delete(iid)
        for tv, s, e, running in reversed(ivs[-500:]):
            self.sess.insert("", "end", values=(tv, s.strftime("%A"), s.strftime(FMT),
                                                "running" if running else e.strftime(FMT),
                                                hm((e - s).total_seconds())))

    # ---- timers ----
    def check_timers(self):
        now = datetime.now()
        for name, end in list(self.timers.items()):
            w = self.watchers.get(name)
            if not (w and w.on):  # TV turned off -> session over, drop its timer
                self.timers.pop(name)
                self.alerted.discard(name)
            elif now >= end and name not in self.alerted:
                self.alerted.add(name)
                self.root.after(50, lambda n=name: self.alert(n))

    def alert(self, name):
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except ImportError:
            self.root.bell()
        messagebox.showwarning("Time is up", f"Time is up for {name}!", parent=self.root)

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
            self.timers[name] = datetime.now() + timedelta(minutes=mins)
            self.alerted.discard(name)

    def clear_timer(self):
        name = self.selected()
        if name:
            self.timers.pop(name, None)
            self.alerted.discard(name)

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
        ttk.Label(f, text=f"Leave the price empty to use the default ({self.cfg['rate']:g}).",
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
        tv = next(t for t in self.cfg["tvs"] if t["name"] == old)
        v = self.tv_dialog("Edit TV", tv["name"], tv["ip"], tv.get("rate"), editing=True)
        if v:
            self.stop_watcher(old)
            if v[0] != old:  # keep history under the new name
                self.store.run("UPDATE sessions SET tv=? WHERE tv=?", (v[0], old))
                self.live.delete(old)
            tv["name"], tv["ip"] = v[0], v[1]
            if v[2] is None:
                tv.pop("rate", None)
            else:
                tv["rate"] = v[2]
            self.save_cfg()
            self.start_watcher(v[0], v[1])

    def remove_tv(self):
        name = self.selected()
        if name and messagebox.askyesno("Remove TV", f"Stop monitoring '{name}'?\n"
                                        "Its past usage history is kept."):
            self.stop_watcher(name)
            self.cfg["tvs"] = [t for t in self.cfg["tvs"] if t["name"] != name]
            self.save_cfg()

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
             "fails": tk.StringVar(value=str(self.cfg["fails"]))}
        rows = (("Detection method", ttk.Combobox(f, textvariable=v["check"], values=("ping", "tcp"),
                                                  state="readonly", width=10)),
                ("TCP port (tcp only)", ttk.Entry(f, textvariable=v["tcp_port"], width=12)),
                ("Check every (seconds)", ttk.Entry(f, textvariable=v["interval"], width=12)),
                ("Failed checks before OFF", ttk.Entry(f, textvariable=v["fails"], width=12)))
        for r, (label, w) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=5, padx=(0, 12))
            w.grid(row=r, column=1, pady=5)
        ttk.Label(f, text="Tip: if a TV still answers ping in standby, use tcp\n"
                          "(Samsung 8001, LG 3000, Android TV 5555).",
                  foreground="#777777").grid(row=4, column=0, columnspan=2, pady=8)

        def ok(_=None):
            try:
                self.cfg.update(check=v["check"].get(), tcp_port=int(v["tcp_port"].get()),
                                interval=max(1, int(v["interval"].get())),
                                fails=max(1, int(v["fails"].get())))
            except ValueError:
                messagebox.showerror("Settings", "Port, interval and failed checks must be numbers.")
                return
            self.save_cfg()
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=5, column=0, columnspan=2)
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
            w.writerow(["tv", "day", "start", "end", "duration_hours", f"revenue_{self.cfg['currency']}"])
            for tv, s, e, running in self.intervals():
                hrs = (e - s).total_seconds() / 3600
                w.writerow([tv, s.strftime("%A"), s.strftime(FMT),
                            "running" if running else e.strftime(FMT), round(hrs, 2),
                            round(hrs * self.rate_for(tv), 2)])
        messagebox.showinfo("Export", f"Saved to {path}")

    def on_close(self):
        if messagebox.askyesno("Exit", "Monitoring stops while the app is closed.\nExit now?"):
            for name in list(self.watchers):
                self.stop_watcher(name)
            self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
