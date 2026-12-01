<p align="center">
  <img src="logo.png" alt="Sir Schnittalot – Ritter des Rasens" width="260">
</p>

<h1 align="center">Sir Schnittalot</h1>

<p align="center">
  <em>Ritter des Rasens — the knight of the lawn</em><br>
  <strong>A weather-aware, growth-adaptive mowing planner and local web UI for Husqvarna Automowers — over Bluetooth, no cloud.</strong>
</p>

<p align="center">
  <img src="new_gui_concept/screenshots/overview-1280.png" alt="Sir Schnittalot Overview: mower status, next session, battery, and garden conditions" width="900">
</p>

**Sir Schnittalot** is an unofficial, reverse-engineered Husqvarna Automower BLE library with a full-featured local web interface. Instead of a fixed weekly calendar, a planning agent reads the weather forecast, estimates how fast the lawn is growing and tells the mower **when** and **how long** to mow — all without any cloud account (the only internet access is the free Open-Meteo weather API).

Developed and tested against an **Automower 305**. Should work on all Automowers; reports for other models are welcome.

> Formerly called *AutoMower-BLE*. The Python package keeps its technical name `automower_ble`, so imports and `python -m automower_ble.mower` are unchanged.

Details on the reverse-engineering process: https://www.alistair23.me/2024/01/06/reverse-engineering-automower-ble

**Credit:** the BLE protocol and command library (`automower_ble/`) builds on the reverse-engineering work and the original [AutoMower-BLE](https://github.com/alistair23/AutoMower-BLE) library by [Alistair Francis (alistair23)](https://github.com/alistair23). See [Credits](#credits).

> The screenshots in this README use synthetic demo data and illustrate the five-section production layout. The concept's demo-only state switcher is not included in the production GUI.

**Contents:** [Highlights](#highlights) · [Web UI tour](#web-ui-tour) · [Planning and automation](#planning-and-automation) · [Installation](#installation) · [Authentication](#authentication) · [Configuration and data](#configuration-and-data) · [CLI / library](#cli--library-usage) · [Architecture](#architecture) · [Developer notes](#developer-notes)

---

## Highlights

- **Weather-aware planning** — hourly forecasts from [Open-Meteo](https://open-meteo.com) (free, no API key) decide the best mowing slots for the next 7 days: rain, wind and temperature thresholds, post-rain delay.
- **Adaptive, growth-based mowing** — an optional lawn growth model (temperature × soil water) replaces "X hours every N days" with a mowing backlog: mow more when the grass races, hardly at all in a drought. See [Adaptive Mowing](#adaptive-mowing).
- **Wildlife- and lawn-friendly** — hedgehog protection (daylight only), dew avoidance, and heat-stress protection (midday no-mow window).
- **Cycle-aware sizing** — windows are inflated so the actual cutting time hits the target despite charging breaks.
- **Planner executor + weather watchdog** — sessions are dispatched to the mower at the right time; if a thunderstorm or threshold breach shows up mid-session the mower is parked and resumed automatically (optionally after a drying delay, with a make-up session replanned if needed).
- **Task-oriented local UI** — Overview, Control, Planning, Activity, and Settings keep routine status, commands, evidence, and setup in distinct places, with Smart and Classic [control modes](#control-modes).
- **Robust BLE** — auto-reconnect, fragmented/duplicate notification handling, idle sleep, clock sync, flash wear protection.
- **Runs anywhere** — a laptop for development, a Raspberry Pi Zero 2 W as a headless always-on server, optional password login.

---

## Web UI tour

The production UI is organized around five everyday tasks instead of technical feature tabs: **Overview**, **Control**, **Planning**, **Activity**, and **Settings**. The desktop layout uses persistent side navigation; phone layouts use the same five destinations as bottom navigation. Direct links, reload, and browser Back/Forward preserve the current view.

| Section | Use it for |
|---|---|
| **Overview** | Current mower state, battery, active errors, data freshness, live session context, the next start, garden conditions, and a quick mowing action |
| **Control** | Manual mowing, pause, resume, return home, timed parking, skip, clock sync, and command progress (`sent` → `accepted` → `observed`) |
| **Planning** | Upcoming week and decision reasons, rules and mowing windows, weather evidence, and the firmware calendar |
| **Activity** | Session timelines, battery/GPS evidence, mower messages, event history, lifetime statistics, and the runtime estimator |
| **Settings** | Bluetooth scanning and pairing, auto-reconnect, garden location, season dates, and winter mode |

The `/` route opens this GUI. A temporary compatibility view of the previous interface remains available at `/legacy`; new workflows should use the five-section UI.

### Overview

<p align="center">
  <img src="new_gui_concept/screenshots/overview-1280.png" alt="Overview: current mower state, next session, battery, and garden conditions" width="900">
</p>

Overview answers four questions immediately: **what is happening, why, what happens next, and what can I do now?** During a session it shows the current end time, remaining time, mowing duration, and elapsed duration including charging. When idle it shows the next planner session in Smart mode or the next firmware start in Classic mode. Cached or disconnected values remain explicitly labeled as last-known data.

Use the quick-start duration to begin an immediate session, or open **Control** for the consequences of each action. Active errors link directly to their details in **Activity**.

### Control

Control separates actions that otherwise sound similar:

- **Pause** stops the mower in place.
- **Return home / Park until resumed** sends it home and inhibits automatic planner starts until Resume.
- **Timed parking** pauses starts for a validated 15–720 minute interval.
- **Skip session** affects only the active Smart-mode session.
- **Resume** clears the relevant inhibit or override and restores the current Smart session or the Classic firmware behavior.

The description beside each action says whether restart is automatic or manual and whether future planner starts are paused. A successful HTTP response is not presented as physical completion: the UI keeps showing progress until the mower status confirms the command.

### Planning

<p align="center">
  <img src="new_gui_concept/screenshots/planning-1280.png" alt="Planning: upcoming seven-day plan with measured reasons" width="900">
</p>

Planning has three views:

- **Upcoming week** shows every day's session or the measured reason it has no session: cold, rain, rest interval, growth, no window, daylight, dew, or heat protection.
- **Rules & windows** contains the mowing model, multiple whole-hour windows per weekday, weather limits, adaptive settings, protections, watchdog settings, and replanning time.
- **Calendar** is the firmware weekly calendar. It is read-only in Smart mode; in Classic mode tasks can be added, edited, removed, saved, and verified.

Use **Recalculate plan** to run the saved rules. If there are unsaved edits, the GUI asks whether to calculate with the saved values or to **Save & recalculate**. A successful calculation with zero sessions is shown as a valid result, not as an error.

<p align="center">
  <img src="new_gui_concept/screenshots/rules-1280.png" alt="Rules and windows editor" width="900">
</p>

### Activity

<p align="center">
  <img src="new_gui_concept/screenshots/activity-1280.png" alt="Activity: session journal with cutting time and record states" width="900">
</p>

Activity separates historical evidence from current status:

- **Sessions** list mowing, charging, searching, elapsed time, and whether a record is live, complete, incomplete, or imported. Open a record for its interval timeline, battery curve, ending reason, and available GPS track/coverage.
- **Messages** distinguishes the active mower error from historical mower messages.
- **Events** shows bounded command/planner/mower history when the backend supports it.
- **Performance** retains lifetime counters, blade usage, efficiency metrics, and the [runtime estimator](#runtime-estimator).

### Settings

<p align="center">
  <img src="new_gui_concept/screenshots/settings-1280.png" alt="Settings: mower connection, garden location, and seasonal care" width="900">
</p>

Settings owns setup that should not clutter daily use:

1. Scan for nearby Bluetooth devices or enter the mower address manually, with optional channel and PIN.
2. Connect, disconnect, and control auto-reconnect. A failed connection keeps the address but clears the PIN.
3. Look up a city or enter coordinates directly; the resolved location drives forecasts, daylight, and timezone handling.
4. Set the usual winter dates and confirm entry to or exit from winter mode. Use **Later** on the global advice banner to snooze a recommendation for seven days.

The browser-local snow preference and reduced-motion handling only affect presentation. Winter mode itself is always a confirmed backend change.

---

## Planning and automation

### How it works

```mermaid
flowchart LR
    W[Open-Meteo<br/>forecast + 14 past days] --> G[Growth model<br/>temperature x soil water]
    W --> P
    G --> B[Mowing backlog]
    H[automower.db<br/>observed mowing] --> B
    B --> P[Planner<br/>windows, thresholds,<br/>hedgehog, heat, dew]
    P --> S[Planned sessions<br/>and structured decisions]
    S --> E[Executor<br/>override commands]
    E --> M[(Automower)]
    D[Weather watchdog<br/>current conditions] -- park / resume --> M
```

Each planner run (every *N* hours and/or at a fixed time of day, or on demand with **Recalculate plan**) fetches the forecast, decides day by day whether and when to mow inside your configured time windows, persists the sessions and measured decisions, and lets the executor start and stop the mower for each session. Open **Planning → Upcoming week** to inspect the result and the measurements behind it.

### Planning rules

The planner respects:

- per-day-of-week available **time windows** (**Planning → Rules & windows**) and the target mowing hours
- minimum **interval** between mowing days
- per-session **min/max duration**
- **rain, wind speed, temperature** and post-rain delay thresholds
- **cycle-aware sizing** (charging breaks are accounted for)
- **adaptive mowing** (optional, replaces the fixed interval/target — see below)

#### Protections

| Protection | What it does |
|---|---|
| **Hedgehog protection** | Daylight-only mowing (sunrise → sunset, calculated from your location) |
| **Heat-stress protection** | Avoids the hottest midday hours when the daily maximum exceeds a threshold (no-mow window) and extends the minimum interval between sessions on hot days |
| **Dew avoidance** | Delays the start until dew has evaporated; the duration is auto-estimated from dew point, humidity, temperature and wind, or set to a fixed offset |

> **Hint — heat stress and adaptive mowing:** with [adaptive mowing](#adaptive-mowing) on, only the midday no-mow window of heat-stress protection still applies; its reduced hot-day interval is ignored. Hot weather is then handled by the growth index instead. Details are in the [Adaptive Mowing](#adaptive-mowing) hint below.

### Adaptive Mowing

The mower cannot tell how well it covers the lawn, so a fixed "X hours every N days" is only a guess: it over-mows a dormant lawn in a drought and under-mows it when rain brings a growth burst. **Adaptive mowing** (**Planning → Rules & windows → Mowing model**) derives frequency and duration from an estimate of how much the grass has grown.

**Growth index.** For each day the planner computes a growth index from 0 (dormant) to 1 (peak growth) as `temperature factor × water factor`:

- *Temperature* — 0 below 5 °C and above 35 °C, 1 between 15 and 24 °C, linear in between (cool-season grass).
- *Water* — a soil-water bucket (capacity configurable, default 40 mm) filled by rain and drained by 0.8 × evapotranspiration, simulated over the last 14 days plus the forecast. Growth is unrestricted while the bucket is at least half full and drops towards zero as it dries out.

Weather inputs come from the same Open-Meteo request as the forecast (`past_days=14`, daily mean temperature, precipitation and ET₀); no extra API key is needed.

**Mowing backlog.** Each day the backlog grows by `growth index × (session hours ÷ interval days)` and is reduced by the mowing actually recorded in `automower.db`. A day is mowed once the backlog reaches 75 % of a full session, and the session covers the backlog (cycle-aware window sizing still applies). The backlog is capped at two sessions. Once mowing has started on a day the planner keeps going until the backlog is nearly paid off, so a weather-interrupted session is resumed.

| Setting | Default | Meaning |
|---|---|---|
| `adaptive_enabled` | off | Use the growth model instead of the fixed interval and daily target |
| `adaptive_session_hours` | 3.0 | Mowing hours per session at peak growth |
| `adaptive_peak_interval_days` | 2 | Days between sessions at peak growth |
| `adaptive_soil_capacity_mm` | 40 | Plant-available water the soil can hold |

With the defaults the mower runs 3 h every 2 days at peak growth, about every 4 days at growth 0.5, and rarely during a drought. When adaptive mode is on, `target_hours_per_day`, `mowing_interval_days` and the heat-stress interval are ignored; windows, weather thresholds, dew, hedgehog and heat-stress no-mow zones still apply. Days skipped because the backlog is too small appear as **Lawn recovery** in Planning.

> **Hint — heat-stress protection:** with adaptive mode on, only the midday no-mow window of heat-stress protection still applies; its reduced hot-day interval is ignored. Hot weather is instead handled by the growth index, which falls above 24 °C (mean temperature) and is 0 at 35 °C. Because the model uses the daily *mean* while heat stress triggers on the daily *maximum*, a day with a 30 °C maximum but a 22 °C mean still counts as full growth. If a no-mow window leaves no usable time, the backlog carries over to the next day.

In **Planning → Upcoming week**, growth-related rest days explain the measured mowing owed and threshold instead of showing a generic “no session” row. Selecting a day exposes the structured values and forecast evidence used for that decision. When adaptive mowing is off, the configured daily target remains authoritative and growth is labeled informational; enabling adaptive mode replaces the target with the growth-based mowing owed. Irrigation is not modelled.

### Winter mode

If the mower spends the winter in the cellar, the app would otherwise keep planning, polling the weather and waiting for a Bluetooth connection that never comes. **Winter mode** pauses all of that, and the app tells you when to switch it on and off. It never changes the mower's own schedule.

**Advice.** Every 3 hours the app evaluates the growth model against the forecast (daily minimum temperature and snowfall are fetched in the same Open-Meteo request). A global banner and the **Winter mode** status chip show the result; you confirm or postpone with **Later** (7 days). Entering and leaving winter mode are never automatic.

| Advice | Conditions (all must hold) |
|---|---|
| **Enter winter mode** | today is inside the season (default 1 Oct – 1 Mar); mean growth index of the last 7 and next 7 days below 0.1; at least 3 of the next 7 days with frost or snow; mowing still owed below 10 % of a session |
| **End winter mode** | today is outside the season; mean growth index of the next 5 days above 0.3 and mean temperature above 8 °C; no frost in the next 5 days |

The enter and exit thresholds differ on purpose so the advice cannot flip back and forth, and the season guard stops a mild spell in January from suggesting the end. Set the season dates in **Settings → Seasonal care** (`winter_earliest_md` and `winter_exit_earliest_md`, both `MM-DD`). The same card lets you enter or leave winter mode manually at any time; the global advice banner remains visible in other sections until you decide.

Before entering, the dialog explains exactly what will pause. It does **not** stop the mower, send it to storage, or change its firmware calendar. While winter mode is active, the planner and weather watchdog are paused, planned sessions are cleared, auto-reconnect pauses, and Overview shows *Winter mode since …*. A light snowfall animation is optional per browser under **Settings → Seasonal care** and is suppressed when the operating system requests reduced motion. Mower commands from Home Assistant are rejected with a note in *Last HA command*. Leaving winter mode restarts the planner if it was enabled and resumes auto-reconnect; it does not promise a session until the planner and connection have successfully recalculated state.

**API:** `GET /api/winter/advice`, `POST /api/winter/start`, `POST /api/winter/end`, `POST /api/winter/snooze`.

### Planner executor, watchdog and session history

- **Executor** — dispatches the computed sessions to the mower at the right time via direct override commands, deducting already-completed mowing from the daily target.
- **Weather watchdog** — polls *current* conditions every N minutes and parks the mower in HOME mode if a thunderstorm or configured threshold breach is detected. After weather clears, an optional drying delay lets the lawn dry. In Smart mode the executor restores the remaining planned session; in Classic mode the mower returns to its firmware calendar and restarts only if that calendar has a window open, with no make-up session.
- **Session history** — records observed mowing, charging, searching, GPS, and battery evidence in `automower.db`, so Activity and the planner's adaptive backlog use the same authoritative records.
- **City geocoding** — resolve a city name to coordinates via Open-Meteo for the planner location.

### Control Modes

The app behaves differently depending on whether the **planner** owns the firmware calendar. Use the mode control at the top of **Planning** or open **Planning → Calendar**. Before Smart mode takes ownership, the app reads and stores a recoverable copy of the Classic calendar. Every transition is followed by a firmware read-back and is reported complete only after verification; failures name the step and keep recovery available.

| | **Classic mode** (planner disabled) | **Smart mode** (planner enabled) |
|---|---|---|
| Schedule | Firmware weekly schedule, editable under **Planning → Calendar** | Owned by the planner; the firmware holds a verified placeholder and calendar editing is locked |
| Mowing | Mower follows its own weekly calendar | The planner's executor dispatches computed sessions via direct override commands |
| Manual **Mow** | Raw `SetOverrideMow` for the chosen duration | Clears a user park, tracks a manual session, returns home at the chosen end, then permits the planner to continue |
| **Pause / Park home** | Raw firmware command | Also sets a *user inhibit* so the executor skips upcoming sessions until **Resume** |
| **Resume** | Clears the firmware override and returns to AUTO/calendar behavior | Clears the inhibit and restores the active session window when still available |
| **Skip session** | Park until the next firmware start | Cancels only the active planner session; the next planned session remains scheduled |

Overview's session side panel always prefers the current session over a future session. It shows examples such as “Mowing until 18:30”, “Charging until ~17:05 — mowing until 18:30”, or the next planned start when idle. The value is derived from the planner's tracked session, or after a restart/reconnect from the authoritative firmware override.

### Runtime Estimator

Open **Activity → Performance** for lifetime counters, blade usage, cutting/searching ratios, and the runtime estimator:

- The sampler records battery level, activity, charging state, and observed session segments in `automower.db` while connected (the estimator retains up to about 33 hours of recent samples).
- Completed mowing and charging segments produce a **discharge rate** (%/h), **charge rate** (%/h), and **return-to-station battery threshold**.
- If there are too few samples, the server falls back to lifetime mower statistics and labels that data source. If neither source is sufficient, it says a projection is unavailable instead of manufacturing one.
- Enter a session window from 15 to 720 minutes and press **Estimate**. The result reports projected cutting, charging, searching, and charge stops, and renders the exact server-generated interval timeline.
- The projection is an estimate for a window; it is not the same as the cutting target, which excludes charging and searching time.

---

## Installation

### Requirements

- Python **3.12** or newer
- Bluetooth adapter (built-in on Raspberry Pi)
- Linux (BlueZ stack); macOS works for development

### Quick Start (local machine)

```bash
git clone https://github.com/your-repo/sir-schnittalot.git
cd sir-schnittalot

python3.12 -m venv .venv
source .venv/bin/activate

pip install --upgrade pip
pip install bleak bleak_retry_connector fastapi uvicorn jinja2 python-multipart \
            itsdangerous bcrypt
pip install -e .

python web_app.py --host 127.0.0.1 --port 8080
```

Open **http://127.0.0.1:8080** in your browser:

1. Open **Settings** to scan for or enter the mower, choose the Bluetooth channel and optional PIN, and connect. Confirm auto-reconnect is enabled if you want the server to recover the link automatically.
2. Still in **Settings**, set the garden location by city lookup or direct coordinates and save it. Seasonal dates and winter controls live in the same section.
3. Open **Planning → Rules & windows**. Add at least one local mowing window, choose fixed or adaptive mowing, review weather/protection limits, and save.
4. In **Planning**, switch to Smart mode when you want the planner to own starts. The transition preserves and verifies the existing firmware calendar before Smart mode becomes active; keep Classic mode if you prefer the mower's weekly calendar.
5. Use **Overview** for day-to-day status and quick mowing, **Control** for deliberate actions, and **Activity** for sessions, messages, coverage, performance, and estimates.

The older interface remains temporarily available at **http://127.0.0.1:8080/legacy** for rollback comparison; it is not the recommended workflow.

> **Optional:** protect the UI with a password:
> ```bash
> python web_app.py --host 127.0.0.1 --port 8080 --password "yourpassword"
> # or via environment variable:
> AUTH_PASSWORD=yourpassword python web_app.py
> ```
> When a password is set, an `automower_session` cookie (8 h, HttpOnly, signed) is issued on successful login.

### Raspberry Pi Zero 2W (headless server)

```bash
# 1. System packages
sudo apt update
sudo apt install -y python3.12 python3.12-venv bluetooth bluez libglib2.0-dev

# 2. Enable Bluetooth
sudo systemctl enable bluetooth
sudo systemctl start bluetooth

# 3. Deploy project
cd /home/pi
git clone https://github.com/your-repo/sir-schnittalot.git   # or scp from your dev machine
cd sir-schnittalot

# 4. Virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# 5. Dependencies
pip install --upgrade pip
pip install bleak bleak_retry_connector fastapi uvicorn jinja2 python-multipart \
            itsdangerous bcrypt
pip install -e .

# 6. First run (test)
python web_app.py --host 0.0.0.0 --port 8080
```

The web UI is reachable at **http://\<pi-ip\>:8080** from any device on your network.

#### Run on boot (systemd)

```bash
sudo nano /etc/systemd/system/schnittalot.service
```

```ini
[Unit]
Description=Sir Schnittalot Web Interface
After=bluetooth.target network.target

[Service]
User=pi
WorkingDirectory=/home/pi/sir-schnittalot
ExecStart=/home/pi/sir-schnittalot/.venv/bin/python web_app.py --host 0.0.0.0 --port 8080
# Optional: protect with a password
# Environment=AUTH_PASSWORD=yourpassword
# Optional: stable session tokens across restarts (otherwise sessions expire on restart)
# Environment=SECRET_KEY=a-long-random-string
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable schnittalot
sudo systemctl start schnittalot

# Check status / logs
sudo systemctl status schnittalot
sudo journalctl -u schnittalot -f
```

### Web server options

```bash
python web_app.py [options]
```

| Option | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Interface to bind |
| `--port` | `8080` | Port to listen on |
| `--log-level` | `info` | `debug` / `info` / `warning` / `error` |
| `--password` | _(none)_ | Web UI password (or `AUTH_PASSWORD` env var); auth disabled if omitted |
| `--secret-key` | random | Session-cookie signing secret (or `SECRET_KEY` env var); set for stable sessions across restarts |
| `--gps-token` | _(none)_ | Shared secret for GPS ingest (or `GPS_TOKEN` env var), sent as `X-GPS-Token` |
| `--mqtt-host` | _(none)_ | MQTT broker (or `MQTT_HOST`); enables the Home Assistant bridge |
| `--mqtt-port` | `1883` | Broker port (or `MQTT_PORT`) |
| `--mqtt-user` / `--mqtt-password` | _(none)_ | Broker credentials (or `MQTT_USER` / `MQTT_PASSWORD`) |
| `--mqtt-prefix` | `automower` | Topic prefix (or `MQTT_PREFIX`) |
| `--mqtt-discovery-prefix` | `homeassistant` | HA discovery prefix (or `MQTT_DISCOVERY_PREFIX`) |
| `--log-file` | _(none)_ | Also write logs to this rotating file |
| `--log-max-mb` | `10` | Max size (MB) before the log file rotates |
| `--log-backups` | `5` | Number of rotated log files to keep |
| `--demo` | off | Simulate a mower (or `DEMO_MODE=1`); see below |
| `--demo-speed` | `10` | Demo: battery drain/charging runs this many times faster than real time (or `DEMO_SPEED`) |

### Demo mode

`python web_app.py --demo` runs the full five-section UI against a simulated Automower 450X, for presentations without a mower or Bluetooth adapter. The mower is already connected on start-up and responds through the same server/API paths as real hardware: manual mowing, pause, park, resume, calendar edits, battery drain and recharge cycles, statistics, messages, sessions, and GPS coverage. Planner and watchdog code continue to operate on the simulated mower.

Everything is stored in a temporary directory that is deleted on exit, so the real database and settings are never read or changed. Battery and charging are fast-forwarded (`--demo-speed`) so a full mow/charge cycle fits into a talk; positions, overrides and schedules run in real time. A persistent `DEMO · SIMULATED` badge appears in every section and phone layout. Start an immediate demo session from **Overview** or **Control** when the weekly schedule is not active. Forecast-backed demo features still require internet access for Open-Meteo unless the weather calls are replaced by test fixtures.

---

## Authentication

The web UI can be protected with a single password. When enabled, all routes except `/login`, `/static/*`, and `/gui-assets/*` require a valid session cookie; browser assets remain public but application APIs and pages are protected.

| Option | Description |
|---|---|
| `--password <pw>` | Set via CLI argument |
| `AUTH_PASSWORD=<pw>` | Set via environment variable (useful for systemd) |
| `--secret-key <s>` | Override the signing secret for session cookies (sessions survive restarts) |
| `SECRET_KEY=<s>` | Same, via environment variable |

**Security properties:**
- Passwords hashed with **bcrypt** (no plaintext stored in memory)
- Session cookie is `HttpOnly`, `SameSite=Lax`, 8 hours max-age, signed with `itsdangerous`
- Per-IP rate-limiting: 5 failed attempts per 5 minutes
- If `--password` is **not** set, auth is disabled and a warning is logged (suitable for trusted LAN use)

### GPS tracker ingest

An external GPS tracker (e.g. the ESP32 locator) pushes fixes to `POST /api/gps/update` (one fix) or `POST /api/gps/batch` (`{"fixes": [...]}`, 1-500 fixes, each `ts`, `lat`, `lon`, optional `accuracy_m`). The server must listen on a reachable interface (`--host 0.0.0.0`).

- A tracker has no login cookie, so set `--gps-token <secret>` (or `GPS_TOKEN`) and have it send the `X-GPS-Token` header. The token is accepted on these two paths only and bypasses the password check there.
- Without a token, the ingest endpoints follow the normal web auth; with web auth disabled **and** a token configured, the token is still mandatory.
- Fixes are validated (lat/lon range, `accuracy_m >= 0`, `ts` between 2020-01-01 and now + 1 h); a batch is rejected as a whole if one fix is invalid.
- Ingest requests do not count as web activity, so a tracker does not keep BLE polling awake.
- The token travels in plain HTTP; use it on a trusted LAN only.

---

## Home Assistant (MQTT)

The app can publish the mower to Home Assistant through MQTT discovery; it stays the only Bluetooth client, so the planner keeps working.

1. In HA, install the **Mosquitto broker** add-on and create a user for the mower.
2. `pip install -e ".[ha]"`, then start with the broker flags (prefer env vars for the password under systemd):

   ```bash
   MQTT_PASSWORD=secret python web_app.py --mqtt-host homeassistant.local --mqtt-user mower
   ```

3. The device appears automatically under **Settings → Devices & services → MQTT**.

**Entities:** a `lawn_mower` (start = mow for the *Mow duration* number, pause, dock = park / cancel session), battery, charging, activity, state, error, planner "Session" and "Next start" (smart mode only), running time, charging cycles, blade wear, Bluetooth link, weather-watchdog status, *Smart planner* and *Weather watchdog* switches, a *Winter mode* switch, a *Winter advice* sensor (`none`, `enter` or `exit`) with its *Winter advice reason*, *Resume*, *Park until further notice* and *Snooze winter advice* buttons, and a *Last HA command* diagnostic sensor.

**Winter mode in HA:** the *Winter mode* switch mirrors and controls the web app's winter mode. To get a phone notification when the app advises a change, trigger an automation on the *Winter advice* sensor:

```yaml
automation:
  - alias: Mower winter advice
    triggers:
      - trigger: state
        entity_id: sensor.automower_winter_advice
        to: ["enter", "exit"]
    actions:
      - action: notify.mobile_app_phone
        data:
          title: "Mower: winter mode {{ trigger.to_state.state }}"
          message: "{{ states('sensor.automower_winter_advice_reason') }}"
```

Adjust the entity ids to your device name; confirm by switching *Winter mode* on or off, or press *Snooze winter advice*.

**Behaviour:**
- State is pushed from the existing 60 s sampler; the bridge adds no BLE polling. Statistics refresh every 30 min and only while connected.
- When BLE is idle-sleeping, HA keeps the last known values. A command from HA wakes the link and waits up to 75 s for the reconnect; on failure the reason shows in *Last HA command*.
- If the app stops, all entities become unavailable (MQTT last-will).

## Configuration And Data

The UI saves configuration through the server; normal use does not require editing these files by hand.

| File | Contents | How it is changed |
|---|---|---|
| `planner_config.json` | Location, windows, mowing model, protections, watchdog, replanning, and season dates | **Settings → Garden location / Seasonal care** and **Planning → Rules & windows** |
| `reconnect_config.json` | Saved BLE address, channel, optional PIN, and auto-reconnect flag | **Settings → Mower connection** |
| `automower.db` | Authoritative session segments, samples, GPS fixes, events, commands, plans, coverage, and calendar backups | Written by the app; do not edit while it is running |
| `planned_sessions.json` | Planner executor working copy of upcoming sessions | Written by the planner for runtime continuity |
| `plan_log.json` | Human-readable per-day planning log retained for compatibility and diagnosis | Written by the planner |
| `runtime_samples.json`, `mow_history.json` | Legacy input files read once during database migration when present | No longer the active stores; keep read-only backups if upgrading from an older version |

A reconnect entry looks like this:

```json
{
  "target": { "address": "D8:B6:73:40:07:37", "channel_id": 1197489078, "pin": null },
  "enabled": true
}
```

> The optional reconnect PIN is stored in `reconnect_config.json` as JSON, not encrypted. Restrict filesystem access and do not publish or back up that file to an untrusted location. PINs are not included in activity events or rendered in the GUI after a failed connection.

---

## CLI / Library Usage

Scan for nearby Husqvarna devices:
```bash
python ble_scanner.py
```

Direct mower control (without the web app):
```bash
python -m automower_ble.mower --address D8:B6:73:40:07:37
# with a command:
python -m automower_ble.mower --address D8:B6:73:40:07:37 --command park
# with a PIN (experimental):
python -m automower_ble.mower --address D8:B6:73:40:07:37 --pin 1234
```

Available commands: `park`, `pause`, `override`, `resume`

An interactive testing CLI is also provided:
```bash
python mower_test_cli.py
```

---

## Architecture

```mermaid
flowchart LR
    B[Browser<br/>five-section GUI] -- HTTP --> W[web_app.py<br/>FastAPI composition]
    W --> M[web_models.py<br/>validated requests]
    W --> D[web_dto.py<br/>public responses]
    W --> S[web_services.py<br/>calendar transitions]
    W --> P[planner.py<br/>PlannerAgent + WeatherWatchdog]
    W --> R[store.py<br/>automower.db]
    W --> A[automower_ble/<br/>protocol + mower]
    P --> O[Open-Meteo<br/>forecast + geocoding]
    A --> H[(Husqvarna Automower)]
    W --> L[Background tasks<br/>reconnect + sampler + idle sleep]
    L --> A
```

### Components

| File / Package | Role |
|---|---|
| `automower_ble/protocol.json` | Reverse-engineered BLE command definitions (major/minor IDs, request & response field types) |
| `automower_ble/protocol.py` | Low-level BLE client: packet encoding/decoding, CRC, connection handshake, and resilient frame reassembly (handles fragmented, duplicated, and out-of-order notifications) |
| `automower_ble/mower.py` | High-level mower API: `connect`, `set_schedule`, `mower_park`, `set_time`, etc. |
| `automower_ble/models.py` | Mapping of `(deviceType, deviceVariant)` codes to human-readable model names |
| `automower_ble/error_codes.py` | Enumeration of mower error / message codes |
| `automower_ble/helpers.py` | Shared encoding/CRC helpers |
| `web_app.py` | FastAPI composition, REST routes, shared mower state, authentication, and lifespan/background coordination |
| `web_models.py` | Validated request DTOs for connection, calendar, planner, and GPS endpoints |
| `web_dto.py` | Pure public-response serializers for status, commands, sessions, and calendar records |
| `web_services.py` | Injected orchestration for Smart/Classic calendar ownership transitions and recovery |
| `planner.py` | Weather-based planning agent (`PlannerAgent`) and real-time watchdog (`WeatherWatchdog`) |
| `growth.py` | Lawn growth model (growth index from temperature and a soil-water bucket) and mowing backlog used by adaptive mowing |
| `store.py` | SQLite persistence for sessions, segments, samples, GPS fixes, command lifecycle, events, and calendar backups |
| `templates/gui.html` | Production five-section hash-routed GUI served at `/` |
| `templates/index.html` | Temporary legacy UI served at `/legacy` during cutover stabilization |
| `templates/login.html` | Password login page (shown when authentication is enabled) |
| `ble_scanner.py` | Standalone CLI scanner that lists nearby Husqvarna BLE devices |
| `mower_test_cli.py` | Interactive CLI for exercising mower commands without the web app |
| `tests/` | `pytest` suite — BLE protocol, web API, planner logic, growth model, weather-watchdog coordination, and Playwright UI tests |
| `new_gui_concept/screenshots/` | Synthetic five-section UI captures used as visual references in this README |
| `planner_config.json` | Persisted location, rules, protections, watchdog, and seasonal settings |
| `reconnect_config.json` | Persisted BLE address, channel ID, optional PIN, and auto-reconnect flag |
| `automower.db` | Authoritative SQLite store for sessions, observed segments, samples, GPS, commands, events, plans, and calendar backups |
| `planned_sessions.json` | Planner executor working copy of upcoming sessions |
| `plan_log.json` | Compatibility/diagnostic copy of the latest per-day planner decisions |
| `runtime_samples.json`, `mow_history.json` | Legacy import sources; active runtime data is in `automower.db` |

### BLE features

- **BLE pairing & control** — scan, connect, pair (with optional PIN), send all standard commands
- **Auto-reconnect** — background loop re-connects automatically after a dropout, recovering from BlueZ "zombie" links. The protocol layer reassembles fragmented BLE notifications, drops the firmware's duplicate-notification floods, and skips unsolicited frames so a reconnect mid-mow recovers cleanly
- **BLE idle sleep** — disconnects automatically when the web UI is idle and the mower is parked, then reconnects on the next request or upcoming planned session, to save energy
- **Clock sync** — mower clock synced to local time on every connect
- **Flash wear protection** — schedule is only written to the mower when it actually changes
- **Rotating file logging** — optional `--log-file` with size-based rotation for multi-day diagnostics

---

## Developer Notes

### Running Tests

The full non-browser suite uses `pytest` and needs no Bluetooth hardware. Install the test extras and run:

```bash
pip install -e ".[test]"
pytest
```

This covers BLE protocol behavior, web APIs, persistence, GPS, planner/growth logic, watchdog coordination, demo isolation, Home Assistant integration, and the bounded web-module/import checks. The web API, planner, and watchdog tests replace real BLE access with local fakes — the BLE
`Mower` is replaced with a mock and the FastAPI app is driven in-process.

The watchdog tests (`tests/test_watchdog.py`) specifically cover how the
`WeatherWatchdog` coordinates with the planner's session executor: parking on
bad weather, schedule-aware resume (re-issuing the override for an active
session instead of clearing it), not starting unplanned mowing once a session
window has ended, respecting a user park, and the drying delay (holding the
resume until the lawn has dried, then either resuming or replanning a make-up
session if the session window has passed).

#### Browser / UI tests (optional)

The HTML layer is covered by Playwright tests that run the real page in a
headless browser. They are excluded from the default run; enable them with:

```bash
pip install -e ".[test,ui]"
playwright install chromium
pytest tests/test_ui_playwright.py
```

> **Run the Playwright tests separately.** `pytest-playwright` keeps an event
> loop running in the main thread after its first test, which breaks any
> `async` unit test that runs afterwards in the same process
> (`RuntimeError: Runner.run() cannot be called from a running event loop`).
> For this reason the UI file is excluded from the default `pytest` run via
> `addopts` in `pyproject.toml`. Use `pytest` for everything else and
> `pytest tests/test_ui_playwright.py` for the UI layer.

The release gate commands, browser matrix, and accessibility checks are recorded in [docs/RELEASE_VERIFICATION.md](docs/RELEASE_VERIFICATION.md). Physical mower evidence remains separate in [docs/HARDWARE_VERIFICATION.md](docs/HARDWARE_VERIFICATION.md).

### Command Protocol

Commands are defined in `automower_ble/protocol.json`. Each entry specifies:
- `major` / `minor` — BLE command identifiers
- `requestType` — ordered dict of field name → type (`uint8`, `uint16`, `uint32`, `bool`, `ascii`)
- `responseType` — same structure for the response payload

Fields are serialised **in the order they appear in the JSON** (little-endian). Adding new commands only requires a JSON entry; no Python changes needed unless the command has special logic.

---

## PIN Codes (Flymo / OEM models)

Some models (Easilife Go and other Husqvarna OEM boards) require a PIN. The PIN is entered by pressing physical buttons on the mower during pairing:

| Button | Digit |
|---|---|
| On/Off | 1 |
| Go/Schedule | 2 |
| Go | 3 |
| Park | 4 |

Default PIN is typically `1234`. See your operator's manual for the button layout.

---

## Capturing Bluetooth Traffic (Android)

Useful for reverse-engineering new commands or debugging unknown responses.

1. Enable **Developer Options** on your Android device (tap *Build number* 7 times in Settings → About)
2. In Developer Options, enable **Bluetooth HCI snoop log**
3. Toggle Bluetooth off and back on
4. Use the manufacturer app to send commands to the mower
5. Retrieve the log:
   - File path: `/data/misc/bluetooth/logs/btsnoop_hci.log` (varies by manufacturer)
   - Via ADB: `adb bugreport MyFilename` → extract zip → `FS/data/log/bt/btsnoop_hci.log`
6. Open in Wireshark with the bundled `husqvarna_automower_protocol.lua` plugin:

```bash
mkdir -p ~/.config/wireshark/plugins
cp husqvarna_automower_protocol.lua ~/.config/wireshark/plugins/
```

Filter for outgoing requests: `btatt.opcode == 0x52`

---

## Credits

- **[Alistair Francis (alistair23)](https://github.com/alistair23)** — reverse-engineered the Automower Bluetooth protocol and wrote the original [AutoMower-BLE](https://github.com/alistair23/AutoMower-BLE) library on which the BLE command layer in `automower_ble/` is based. Write-up: [Reverse engineering Automower BLE](https://www.alistair23.me/2024/01/06/reverse-engineering-automower-ble). Thank you!
- [Open-Meteo](https://open-meteo.com) — free weather, archive and geocoding APIs used by the planner.

This project is licensed under the GNU GPL v3 (see [LICENSE](LICENSE)). It is unofficial and not affiliated with Husqvarna.
