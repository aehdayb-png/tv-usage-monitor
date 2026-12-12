# TV Usage Monitor

Windows desktop app for a PlayStation gaming shop. It watches each TV on the network (no software needed on the TVs) and shows:

- Live ON/OFF status with a running "On for" clock
- Session timers with a time-up alert
- Hours and estimated revenue per day
- Full session log with CSV export
- Last-online time and a price per hour for each TV
- Warnings when a TV is on without a timer, an events log, and optional forced sleep for Android TVs (Sleep setup button)

## Staff screen and owner PIN

The app opens on a simple **staff screen**: one big tile per TV with 30/60/90 minute buttons, +15/+30 min and Stop. The owner area (pricing, TV setup, history, settings) opens with **Owner** and a PIN, and locks again after 5 minutes of inactivity. The first time you press Owner you create the PIN, so set it yourself before handing the PC to staff. To reset a forgotten PIN, delete the `pin` entry in `%APPDATA%\\TVUsageMonitor\\config.json`.

## Download

Every push to `main` builds `TVUsageMonitor.exe` and publishes it on the **Releases** page. Download the newest one and run it.

## Run from source

```
python TV_Usage_Monitor.py
```

Python 3.8+ with Tkinter (included in the standard Windows installer).

```
pip install -r requirements.txt
```

`adb-shell` is only needed for the optional auto-sleep feature (Android TVs).

## Data

TV list and history are stored in `%APPDATA%\TVUsageMonitor` (`config.json`, `usage.db`), outside the app, so updating the exe keeps them.

## Notes

If a TV still answers ping while in standby, switch Settings to `tcp` (Samsung 8001, LG 3000, Android TV 5555).
