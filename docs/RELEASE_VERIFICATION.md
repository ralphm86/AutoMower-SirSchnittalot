# Release Verification

This document records the software acceptance procedure for the server-backed GUI cutover. Hardware behavior remains a separate gate in [HARDWARE_VERIFICATION.md](HARDWARE_VERIFICATION.md).

## Automated Gates

Run these commands from the repository root in separate processes:

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest tests/test_ui_playwright.py -q
.venv/bin/ruff check web_dto.py web_models.py web_services.py \
  tests/test_web_dto.py tests/test_web_services.py tests/test_imports.py
.venv/bin/python -m py_compile web_app.py web_dto.py web_models.py web_services.py
git diff --check
```

The default test suite includes the AST/import boundary checks in `tests/test_imports.py`. The Playwright suite is intentionally separate because its live Uvicorn server and event loop can conflict with the in-process FastAPI fixtures.

## Browser Release Matrix

The Playwright release matrix runs these authoritative UI states in both Smart and Classic modes at 360, 390, 768, and 1280 px:

- mowing
- charging
- paused in the garden
- parked at home
- active mower error
- weather hold
- winter mode
- disconnected with cached data

Each case checks the five destinations, mode wording, demo marker, and page-level horizontal overflow. Additional browser contracts cover:

- sent, accepted, observed, rejected, failed, and timed-out commands
- duplicate-submit prevention and retry/dismiss behavior
- successful zero-session planning, failed recalculation, and unavailable weather
- firmware calendar ownership, recovery, and failed transition steps
- session list/detail consistency and unsupported event-history hiding
- connection failure with address retention and immediate PIN clearing
- winter confirmation, global mode, and reduced-motion snow suppression

## Accessibility And Navigation

Automated release checks cover:

- 44 px primary navigation targets at all four widths
- 200% desktop zoom reflow, represented by a 640x450 CSS viewport at device scale 2
- visible keyboard focus and arrow-key tab selection with focus retention
- keyboard-only duration entry and command submission through an observed result
- native dialog semantics plus explicit Tab wrapping, Escape handling, and trigger-focus restoration
- representative WCAG AA text contrast on normal, navigation, primary-action, demo, and subtitle surfaces
- direct links, reload, Back, and Forward
- no page-level horizontal overflow in default and editor subviews

## Demo-Mode Boundary

Demo release checks verify that:

- the persistent `DEMO · SIMULATED` label is visible in every destination
- connection, status, commands, and history use the simulated mower path
- demo connect and command operations never invoke the real BLE scanner
- planner config, planned sessions, plan log, and SQLite state use the demo's temporary directory
- weather/calculation failures remain visibly stale or unavailable

Running `python web_app.py --demo` is the supported manual end-to-end demonstration path.

## Release Result

Record the exact pass counts from the run that is being released. Warnings are not counted as verification of physical mower behavior.

Software acceptance on 2026-12-01:

- `407` default tests passed
- `109` Playwright browser tests passed
- fatal lint (`F`, `E9`) passed for the touched application/browser files
- the new bounded web modules and their direct tests passed the full configured Ruff ruleset
- AST/import checks confirmed all first-party Python parses and the web boundary modules do not import runtime owners
- the live unmocked demo retained the demo marker in all five sections, completed a keyboard-submitted command as `observed`, and remained on the simulated mower
- DPR-2 reflow produced zero horizontal overflow in all five sections; representative text contrast measured 5.69:1 or better

## Explicitly Deferred

- US-16 activity filtering and bounded contextual search
- US-17 rich contextual deep links and preserved filter context
- BLE acceptance/observation timing on physical hardware
- C-05 firmware calendar overwrite while mowing
- C-09 sampler elapsed-time versus activity buckets on real sessions
- model-specific capability assumptions and firmware duration limits

These items are not implied by a green software suite.
