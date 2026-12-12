# TV Usage Monitor

Windows desktop app for a PlayStation gaming shop. It watches each TV on the network (no software needed on the TVs) and shows:

- Live ON/OFF status with a running "On for" clock
- Session timers with a time-up alert
- Hours and estimated revenue per day
- Full session log with CSV export

## Download

Every push to `main` builds `TVUsageMonitor.exe` and publishes it on the **Releases** page. Download the newest one and run it.

## Run from source

```
python TV_Usage_Monitor.py
```

Python 3.8+ with Tkinter (included in the standard Windows installer). No extra packages.

## Data

TV list and history are stored in `%APPDATA%\TVUsageMonitor` (`config.json`, `usage.db`), outside the app, so updating the exe keeps them.

## Notes

If a TV still answers ping while in standby, switch Settings to `tcp` (Samsung 8001, LG 3000, Android TV 5555).
