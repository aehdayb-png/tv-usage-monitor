# TV Usage Monitor

Windows desktop app for a PlayStation gaming shop. It watches each TV on the network (no software needed on the TVs) and shows:

- Live ON/OFF status with a running "On for" clock
- Session timers with a time-up alert
- **Day timeline** (owner area): one row per TV, one bar per time it was ON, gaps in between. Each session (e.g. 9-10 am, then 1-2:30 pm) is listed under its TV and checked against the timers: green = paid time covers it, yellow = played longer than paid, red = no timer started
- **Payment log**: when staff start or extend a timer, the app asks how much money was received (the price is prefilled). The owner sees money recorded per day, and the Day timeline marks sessions that were played but not fully paid for
- **Needs attention** panel at the top of the owner screen: TVs on with no timer, unpaid time, monitor offline, wrong PC clock, failing alerts
- **Monitor-offline log**: if the PC is switched off, sleeps, or the app is closed, the gap is recorded and shown as a grey band on the Day timeline
- **PC clock check** against internet time, and a warning if the clock is moved back
- **Telegram phone alerts** (Settings): a daily report at a time you choose, plus instant alerts (TV on with no timer, staff stopped a timer early, under-paid session, wrong PIN, monitor offline or closed). Messages queue and are sent when the internet returns
- Optional watchdog link ([healthchecks.io](https://healthchecks.io), free): the app pings it every minute and it messages you if the shop PC or internet goes silent, which the app cannot report by itself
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

## Reliability and safety

- Only one copy of the app can run at a time.
- If the PC sleeps, the TV session is closed when the PC went to sleep, so those hours are not counted.
- Data is backed up daily to `%APPDATA%\\TVUsageMonitor\\backups` (last 14 days). Errors are written to `app.log` in the same folder.
- Wrong owner PINs lock the prompt (30 s, then 2 min, then 10 min) and are logged in the Events tab.
- Stopping a timer with more than a minute left asks staff for a reason, which is logged.
- Settings has a **Start the app when Windows starts** option. The exe must stay where it is for this to work.
- Revenue figures are estimates (TV time x price per hour), not money collected.

## Telegram setup (owner)

1. In Telegram open @BotFather, send `/newbot`, copy the token.
2. Open your new bot and send it any message.
3. In the app: Owner > Settings, paste the token, press **Find my chat ID**, press **Send test message**, then Save.

The token is stored in `config.json` on the shop PC (also copied into the daily backups), so keep the PC's Windows account private.
