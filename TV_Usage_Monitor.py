"""
TV Usage Monitor (GUI) - for a PlayStation gaming shop. Runs on a Windows PC.
The TVs need no software. Checks each TV every few seconds (ping or TCP port),
logs ON/OFF sessions, and shows:
  - live status with a running "On for" clock per TV
  - session countdown timers with an alert when time is up
  - hours and estimated revenue per day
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
from tkinter import filedialog, messagebox, simpledialog, ttk

APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "TVUsageMonitor")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
DB_FILE = os.path.join(APP_DIR, "usage.db")
FMT = "%Y-%m-%d %H:%M:%S"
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
        self.daily_cols = None
        self.tick_n = 0

        root.title("TV Usage Monitor")
        root.geometry("900x560")
        root.minsize(700, 420)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build_ui()
        for tv in self.cfg["tvs"]:
            self.start_watcher(tv["name"], tv["ip"])
        self.tick()

    # ---- config ----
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
    def build_ui(self):
        bar = ttk.Frame(self.root, padding=(8, 8, 8, 0))
        bar.pack(fill="x")
        for text, cmd in (("Add TV", self.add_tv), ("Edit", self.edit_tv), ("Remove", self.remove_tv),
                          ("Set timer", self.set_timer), ("Clear timer", self.clear_timer),
                          ("Settings", self.settings), ("Export CSV", self.export_csv)):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))

        self.summary_var = tk.StringVar()
        ttk.Label(self.root, textvariable=self.summary_var, font=("Segoe UI", 12, "bold"),
                  padding=(10, 8)).pack(fill="x")

        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        live = ttk.Frame(self.tabs)
        self.tabs.add(live, text="Live status")
        self.live = self.make_tree(live, ("TV", "IP", "Status", "On for", "Today", "Revenue today", "Timer"),
                                   (140, 120, 70, 90, 90, 120, 160))
        self.live.tag_configure("on", foreground="#0a8a0a")
        self.live.tag_configure("off", foreground="#c00000")
        self.live.tag_configure("over", foreground="#b00000", background="#ffe0e0")

        daily = ttk.Frame(self.tabs)
        self.tabs.add(daily, text="Hours per day")
        top = ttk.Frame(daily)
        top.pack(fill="x", pady=(6, 0))
        ttk.Label(top, text="Show:").pack(side="left", padx=(6, 4))
        self.range_var = tk.StringVar(value="30 days")
        rng = ttk.Combobox(top, textvariable=self.range_var, width=10, state="readonly",
                           values=("7 days", "30 days", "90 days", "365 days"))
        rng.pack(side="left")
        rng.bind("<<ComboboxSelected>>", lambda e: self.refresh_daily())
        self.daily_holder = ttk.Frame(daily)
        self.daily_holder.pack(fill="both", expand=True)
        self.daily = None

        sess = ttk.Frame(self.tabs)
        self.tabs.add(sess, text="Sessions log")
        self.sess = self.make_tree(sess, ("TV", "Day", "Start", "End", "Duration"),
                                   (140, 100, 160, 160, 100))

        self.status_var = tk.StringVar()
        ttk.Label(self.root, textvariable=self.status_var, relief="sunken", anchor="w",
                  padding=(6, 2)).pack(fill="x", side="bottom")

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

    def money(self, seconds):
        return f"{seconds / 3600 * float(self.cfg['rate']):.2f} {self.cfg['currency']}"

    # ---- refresh loop (every second) ----
    def tick(self):
        self.root.after(1000, self.tick)  # schedule first so a dialog can't stop the loop
        if self.tick_n % 5 == 0:          # heavier refresh every 5 seconds
            ivs = self.intervals()
            self.per_day_cache = self.per_day(ivs)
            self.refresh_daily()
            self.refresh_sessions(ivs)
        self.tick_n += 1
        self.check_timers()
        self.refresh_live()
        self.refresh_summary()

    def refresh_summary(self):
        today = datetime.now().date()
        secs = sum(v for (tv, d), v in self.per_day_cache.items() if d == today)
        on = sum(1 for w in self.watchers.values() if w.on)
        self.summary_var.set(f"Today: {hm(secs)} total   |   Revenue: {self.money(secs)}   |   "
                             f"{on} of {len(self.watchers)} TVs ON now")
        self.status_var.set(f"Check every {self.cfg['interval']}s via {self.cfg['check']}  |  "
                            f"rate {self.cfg['rate']} {self.cfg['currency']}/hour  |  "
                            f"{datetime.now():%Y-%m-%d %H:%M:%S}")

    def refresh_live(self):
        now = datetime.now()
        today = now.date()
        names = [tv["name"] for tv in self.cfg["tvs"]]
        for iid in self.live.get_children():
            if iid not in names:
                self.live.delete(iid)
        for tv in self.cfg["tvs"]:
            name = tv["name"]
            w = self.watchers.get(name)
            on = bool(w and w.on)
            on_for = hms((now - datetime.strptime(w.since, FMT)).total_seconds()) if on and w.since else "-"
            secs = self.per_day_cache.get((name, today), 0)
            timer, tag = "-", ("on" if on else "off")
            if name in self.timers:
                left = (self.timers[name] - now).total_seconds()
                if left > 0:
                    timer = f"{hms(left)} left"
                else:
                    timer, tag = f"TIME UP  +{hms(-left)}", "over"
            vals = (name, tv["ip"], "ON" if on else "OFF", on_for, hm(secs), self.money(secs), timer)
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
            self.daily = self.make_tree(self.daily_holder, cols, [100, 100] + [100] * len(names) + [100, 120])
            self.daily_cols = cols
        for iid in self.daily.get_children():
            self.daily.delete(iid)
        today = datetime.now().date()
        for i in range(int(self.range_var.get().split()[0])):
            d = today - timedelta(days=i)
            secs = [self.per_day_cache.get((n, d), 0) for n in names]
            tot = sum(secs)
            self.daily.insert("", "end", values=[d.isoformat(), d.strftime("%A")] +
                              [hm(s) if s else "-" for s in secs] +
                              [hm(tot) if tot else "-", self.money(tot) if tot else "-"])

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

    def set_timer(self):
        name = self.selected()
        if not name:
            return
        w = self.watchers.get(name)
        if not (w and w.on):
            messagebox.showinfo("Set timer", f"{name} is OFF. Set the timer after the TV is on.")
            return
        mins = simpledialog.askinteger("Set timer", f"Minutes paid for {name}:", parent=self.root,
                                       minvalue=1, maxvalue=1440, initialvalue=60)
        if mins:
            self.timers[name] = datetime.now() + timedelta(minutes=mins)
            self.alerted.discard(name)

    def clear_timer(self):
        name = self.selected()
        if name:
            self.timers.pop(name, None)
            self.alerted.discard(name)

    # ---- dialogs / actions ----
    def tv_dialog(self, title, name="", ip="", editing=False):
        d = tk.Toplevel(self.root)
        d.title(title)
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        n, i, msg, res = tk.StringVar(value=name), tk.StringVar(value=ip), tk.StringVar(), {}
        f = ttk.Frame(d, padding=14)
        f.pack()
        ttk.Label(f, text="Name").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(f, textvariable=n, width=26).grid(row=0, column=1, pady=4)
        ttk.Label(f, text="IP address").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(f, textvariable=i, width=26).grid(row=1, column=1, pady=4)
        ttk.Label(f, textvariable=msg, foreground="#555").grid(row=2, column=0, columnspan=2, pady=4)

        def test():
            msg.set("Testing...")
            d.update_idletasks()
            msg.set("Replies now (looks ON)" if is_up(i.get().strip(), self.cfg)
                    else "No reply (looks OFF)")

        def ok():
            nm, ipv = n.get().strip(), i.get().strip()
            if not nm or not ipv:
                msg.set("Enter a name and an IP")
                return
            if nm in [t["name"] for t in self.cfg["tvs"]] and not (editing and nm == name):
                msg.set("That name already exists")
                return
            res["v"] = (nm, ipv)
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=3, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(b, text="Test now", command=test).pack(side="left", padx=4)
        ttk.Button(b, text="OK", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)
        self.root.wait_window(d)
        return res.get("v")

    def selected(self):
        sel = self.live.selection()
        if not sel:
            messagebox.showinfo("TV Usage Monitor", "Select a TV in the Live status tab first.")
            self.tabs.select(0)
            return None
        return sel[0]

    def add_tv(self):
        v = self.tv_dialog("Add TV")
        if v:
            self.cfg["tvs"].append({"name": v[0], "ip": v[1]})
            self.save_cfg()
            self.start_watcher(*v)
            self.refresh_live()

    def edit_tv(self):
        old = self.selected()
        if not old:
            return
        tv = next(t for t in self.cfg["tvs"] if t["name"] == old)
        v = self.tv_dialog("Edit TV", tv["name"], tv["ip"], editing=True)
        if v:
            self.stop_watcher(old)
            if v[0] != old:  # keep history under the new name
                self.store.run("UPDATE sessions SET tv=? WHERE tv=?", (v[0], old))
                self.live.delete(old)
            tv["name"], tv["ip"] = v
            self.save_cfg()
            self.start_watcher(*v)

    def remove_tv(self):
        name = self.selected()
        if name and messagebox.askyesno("Remove TV", f"Stop monitoring '{name}'?\n"
                                        "Its past usage history is kept."):
            self.stop_watcher(name)
            self.cfg["tvs"] = [t for t in self.cfg["tvs"] if t["name"] != name]
            self.save_cfg()

    def settings(self):
        d = tk.Toplevel(self.root)
        d.title("Settings")
        d.transient(self.root)
        d.grab_set()
        d.resizable(False, False)
        f = ttk.Frame(d, padding=14)
        f.pack()
        v = {"check": tk.StringVar(value=self.cfg["check"]),
             "tcp_port": tk.StringVar(value=str(self.cfg["tcp_port"])),
             "interval": tk.StringVar(value=str(self.cfg["interval"])),
             "fails": tk.StringVar(value=str(self.cfg["fails"])),
             "rate": tk.StringVar(value=str(self.cfg["rate"])),
             "currency": tk.StringVar(value=self.cfg["currency"])}
        rows = (("Detection method", ttk.Combobox(f, textvariable=v["check"], values=("ping", "tcp"),
                                                  state="readonly", width=10)),
                ("TCP port (tcp only)", ttk.Entry(f, textvariable=v["tcp_port"], width=12)),
                ("Check every (seconds)", ttk.Entry(f, textvariable=v["interval"], width=12)),
                ("Failed checks before OFF", ttk.Entry(f, textvariable=v["fails"], width=12)),
                ("Price per hour", ttk.Entry(f, textvariable=v["rate"], width=12)),
                ("Currency label", ttk.Entry(f, textvariable=v["currency"], width=12)))
        for r, (label, w) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 10))
            w.grid(row=r, column=1, pady=4)
        ttk.Label(f, text="Tip: if a TV still answers ping in standby, use tcp\n"
                          "(Samsung 8001, LG 3000, Android TV 5555).",
                  foreground="#555").grid(row=6, column=0, columnspan=2, pady=6)

        def ok():
            try:
                self.cfg.update(check=v["check"].get(), tcp_port=int(v["tcp_port"].get()),
                                interval=max(1, int(v["interval"].get())),
                                fails=max(1, int(v["fails"].get())),
                                rate=float(v["rate"].get()), currency=v["currency"].get().strip())
            except ValueError:
                messagebox.showerror("Settings", "Port, interval, failed checks and price must be numbers.")
                return
            self.save_cfg()
            d.destroy()

        b = ttk.Frame(f)
        b.grid(row=7, column=0, columnspan=2)
        ttk.Button(b, text="Save", command=ok).pack(side="left", padx=4)
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="left", padx=4)

    def export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="tv_usage.csv",
                                            filetypes=[("CSV file", "*.csv")])
        if not path:
            return
        rate = float(self.cfg["rate"])
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["tv", "day", "start", "end", "duration_hours", f"revenue_{self.cfg['currency']}"])
            for tv, s, e, running in self.intervals():
                hrs = (e - s).total_seconds() / 3600
                w.writerow([tv, s.strftime("%A"), s.strftime(FMT),
                            "running" if running else e.strftime(FMT), round(hrs, 2), round(hrs * rate, 2)])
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
