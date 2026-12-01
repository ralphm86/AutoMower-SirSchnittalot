# Hardware Verification

This checklist covers behavior that automated software tests cannot prove. Complete it with a physical mower in a safe, supervised garden. A green CI or demo run is not evidence for any item below.

## Safety And Preparation

- Record mower model, firmware, serial, BLE adapter, OS, Python version, and app commit.
- Back up the real firmware calendar through the app and preserve the returned `backup_id`.
- Confirm the mower's emergency stop, perimeter wire, charging station, and blade area are safe.
- Use a short test window and remain able to stop the mower manually.
- Capture app logs, command IDs, API responses, and timestamps for each check.
- Keep `/legacy` available during the hardware trial for comparison, but do not use it to alter the test state silently.

## 1. BLE Command Lifecycle

For `mow`, `pause`, `resume`, `park`, `park_home`, and `park_duration`:

1. Submit from the Control view once and record the command ID.
2. Confirm the API progresses `sent → accepted` only after BLE acceptance.
3. Confirm `observed` only after the mower reports the expected authoritative status.
4. Repeat a pending submission and verify the same command ID is reused.
5. Disconnect BLE during a pending command and confirm the command remains pending, fails, or times out instead of claiming success.
6. Reconnect and verify no duplicate command is replayed.

Record acceptance latency, observation latency, model-specific response behavior, and any no-op cases.

## 2. C-05 Calendar Ownership While Mowing

1. Start a short manual mower session and keep the mower moving.
2. Switch from Classic to Smart mode.
3. Verify a recoverable backup exists before the placeholder write.
4. Observe whether the firmware accepts a full schedule overwrite while mowing.
5. Read the schedule back and verify every task matches the placeholder.
6. Confirm the planner does not persist Smart mode if backup, stop, write, or verification fails.
7. Stop the test safely and restore the saved calendar before leaving the site.

If the firmware rejects a moving overwrite, capture the exact response. The software transition must then be changed to wait for docking or stop the active session before `write`.

## 3. Calendar Restore Verification

1. From Smart mode, switch to Classic with the saved backup.
2. Confirm the app reports each named step and the returned `verified` value.
3. Read the firmware calendar independently and compare task count, start, duration, and all seven weekdays.
4. Repeat with a reviewed replacement calendar and confirm it is not confused with the stored backup.
5. Inject a read-back mismatch in the software-only environment before the hardware run; on hardware, verify a real mismatch produces a recoverable failure.
6. Leave the mower with the intended user calendar, not the Smart placeholder.

## 4. C-09 Session Duration Evidence

For at least three real sessions, including one with a charge stop:

1. Record session start/end, mower state transitions, and observed charging/searching time independently.
2. Compare app `mowing_s`, `charging_s`, `searching_s`, and `elapsed_s` to the physical timestamps.
3. Verify every interval is present in `segments` and that totals agree by construction.
4. Include one planned BLE gap and one GPS ingest gap if safe.
5. Check a session crossing a charge boundary and one crossing the idle-close period.
6. Compare the server estimator's projected segments with the real cycle only as evidence; do not adjust the estimator to hide discrepancies.

Capture any drift between mower-reported sampling, GPS-only records, imported history, and wall-clock elapsed time.

## 5. Watchdog Smart And Classic Behavior

1. In Smart mode, trigger a rain/wind/temperature hold during an active session.
2. Confirm the mower parks, state becomes `weather_hold`, and the drying-delay state appears when conditions clear.
3. Confirm Smart mode reissues only the remaining planned window after the delay.
4. Repeat in Classic mode and confirm the mower returns to the existing firmware calendar after the delay, with no make-up session.
5. Verify disconnect, stale weather, and unavailable data remain explicitly labeled.

## 6. Reconnect And Winter Operation

1. Drop and restore the BLE link during a command, an active session, and normal docked use.
2. Confirm the reconnect target is recovered without exposing or re-rendering the PIN.
3. Enter winter mode and verify planning, watchdog, and auto-reconnect pause while the mower and firmware calendar remain physically unchanged.
4. Leave winter mode and verify those services resume under the saved config.
5. Physically store or stop the mower only through the separate owner procedure; do not infer that the winter endpoint performs a physical action.

## 7. Model-Specific Capability Check

For each mower model/firmware revision tested:

- confirm supported commands match `/api/capabilities`
- verify the 15–720 minute command bounds do not exceed firmware limits
- record unsupported commands or model-specific restrictions
- confirm cutting-height remains unavailable unless a real model capability source is implemented

## Evidence Record

| Item | Result | Commit | Model/Firmware | Date | Notes/Evidence |
|---|---|---|---|---|---|
| BLE lifecycle | Pending |  |  |  |  |
| C-05 moving overwrite | Pending |  |  |  |  |
| Calendar backup/restore | Pending |  |  |  |  |
| C-09 elapsed/segments | Pending |  |  |  |  |
| Watchdog Smart/Classic | Pending |  |  |  |  |
| Reconnect/winter | Pending |  |  |  |  |
| Capability matrix | Pending |  |  |  |  |

Do not mark an item complete from demo mode, an API response alone, or firmware read-back without preserving the corresponding physical observation.
