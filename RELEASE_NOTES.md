# MSpa 2026.12.1
<!--
Release-notes recipe (kept here so each release reads the same):
  1. Copy the newest section of CHANGELOG.md below this heading, verbatim.
  2. Update the compare link.
  3. Keep the "About" pitch short and current; the README stays the reference.
Paste the whole file (minus this comment) as the GitHub release body.
-->

Everything here is new since **2026.8.2**, the last full release. 2026.9.1 went out as a
pre-release only, so what it carried arrives here too — it is summarised further down and
set out in full in the [changelog](CHANGELOG.md).

**No breaking changes.** No entity has been removed or renamed that a dashboard or an
automation would be reading, and every new sensor sits alongside the existing ones. Ready
at and heat schedule times will shift from what you are used to, because the prediction
behind them has been replaced.

This release is about the heating-cycle prediction. The learned rate buckets and their
stack of corrections no longer answer anything you see: in their place is a physical model
with two parameters, which has the outdoor temperature as an input rather than as a
correction applied afterwards. The live *Ready at* is now worked out from the run's own
progress, and the schedule plans against the hourly weather forecast — the same arithmetic
on both sides, so they cannot drift apart mid-run. Both were developed against a long
series of real heat-ups, from cold starts to short top-ups, in mild and cold, still and
windy weather. The reasoning is written up in
[How the heat-up is predicted](docs/prediction-models.md) and
[the nowcast](docs/nowcast-ready-at.md).

**What to expect.** *Ready at* holds at the time the scheduler planned for until the spa
has measured its own rate — roughly the first two hours of a cold run — then steps once.
It is rough while the water is still cold and settles to within about ten minutes over the
last couple of hours. The planned start time is good to about ±15 % of the run, so allow
some margin on a cold start.

### Added

- **The filter is kept running when the heater is switched off.** The spa stops the
  pump at the end of its post-heat purge, ~45 s later; the pump is started again as
  soon as that stop is seen, and the poll runs at 5 s while waiting. Not done if the
  pump was already off, if the filter is switched off meanwhile, if the heater comes
  back on, or while the spa reports a fault; the watch gives up after 3 minutes. On by
  default — *Keep the filter running when the heater is switched off* turns it off.
- **The filter is kept running when switching UVC.** On some UVC models (seen on a
  Frame Mono), switching UVC either way with the heater off also stops the pump. The UVC
  command now carries `filter_state: 1` in the same device command, and the retry does
  too. It is only sent when the filter is on, not being switched off, the spa's heater is
  off, and the spa reports no fault, so it never starts a stopped filter and never widens
  a command the spa handles itself. Commands from the spa's own panel are unaffected.
  On by default — *Keep the filter running when switching UVC* turns it off.
- **Connectivity sensor.** A diagnostic binary sensor that reports whether the spa is
  still answering, and unlike every other entity it stays available when the spa is not,
  so an automation can trigger on it. Attributes carry `last_seen` and `offline_minutes`.
  Short gaps are ignored: the window is 10 minutes by default and configurable under
  Configure as "Call the spa offline after".
- **Crossing log.** Every 0.5 °C crossing is written to `.storage/mspa_crossings_*.jsonl`
  with the time-weighted outdoor temperature, UV index, wind and gust over the interval.
  One compact JSON object per line, timestamp first, so it greps, tails and sorts. The
  nowcast window is rebuilt from it after a restart. An existing pretty-printed store is
  migrated on first load.
- **`crossing_log`**, off by default and not in the options dialog, keeps the log for
  about three months and adds crossings while cooling. Off keeps only the run
  restoration reads. Rows carry `src`: `"idle"`, `"heat"`, or absent on rows written
  before the distinction. No model reads the rows it adds.
- **`mspa_dev.yaml`** in the configuration directory sets `crossing_log` and
  `outdoor_sensor` without editing `.storage/core.config_entries`. Read at setup, so a
  Reload applies it; only those two keys are honoured, and the file wins over the config
  entry. What was read is reported by Ambient learning under `dev_options`.
- **`docs/data/seed_crossings.py`** rebuilds a crossing log from recorder history, so an
  installation that switches the log on does not start from empty.

### Changed

- **Ready at time is now nowcast from the run's own crossings.** Rate from a rolling
  window over the last four 0.5 °C boundaries, inverted to a trajectory through one
  carried constant, then walked forward over the hourly temperature forecast. No learned
  rates reach it. A `regime` attribute says which of four produced the time: `nowcast`,
  `opening` (held until the water has mixed), `scheduled`, or `fallback` (no weather
  entity, so no gap to compute).
- **The live estimate wanders much less.** Measured against the 15–16.10 run: the window
  widens from four to eight crossings when the target is far, and the carried lift is
  frozen for the duration of a run. Peak-to-peak wander in the first half of a long run
  falls from 166 to 102 minutes, with the systematic error largely gone.
- **Ready at time is rounded to the precision it has** — half-hourly beyond 8 h out,
  quarter-hourly beyond 3 h, five minutes inside that.
- **The displayed estimate is no longer smoothed.** The rate cap, deadband and replan snap
  have gone; a correction lands in one step.
- **`tau` is taken from each completed run** rather than averaged across runs, so a refill
  or a drain is believed immediately instead of over several sessions.
- **The spa's controls report unavailable while it reports a fault.** The switches, the
  thermostat and the bubble level. Sensors, the schedule settings and the schedule's own
  controls are unaffected, and an explicit service call is still delivered.
- **Switching the bubbles off sends only `bubble_state`.** Switching them on sends the
  level already set, or 1 when it is zero or missing.
- **Ready at time attributes.** Added `regime`, `nowcast_rate_c_per_h`, `nowcast_tau_h`,
  `nowcast_a_c_per_h`, `nowcast_lift_c`, `nowcast_gap_c`, `nowcast_air_c`,
  `nowcast_window_span_c`, `nowcast_window_hours`, `nowcast_crossings`,
  `nowcast_settled`, `nowcast_asymptote_c`, `nowcast_forecast_held`. Removed
  `effective_rate_deg_per_hour`, `computed_heat_rate_deg_per_hour`,
  `computed_cool_rate_deg_per_hour`, `heat_rate_cold/mid/hot_deg_per_hour`,
  `session_condition_scalar`, `prediction_bias`, `ambient_baseline_deg_c`,
  `ambient_factor`, `device_rate_deg_per_hour`, `progress_deviation` and `plan_settled`.

### Fixed

- **Bubbles turned themselves back on.** A confirmed command left its raw keys in the
  retry payload, so a later unconfirmed command resent `bubble_level`.
- **Heat schedule start rewrote itself every 30 s for the last 45 minutes before a
  start.** The planned start carried sub-second precision, so the state and the
  `start_at` attribute took a new value on every poll while rendering as the same
  HH:MM — 78 recorder rows, UI pushes and automation triggers per run. It is now
  published to the minute, as Ready at already was.
- **The carried lift no longer drifts mid-run.** With no completed run to measure one it
  was re-derived from the learned `A`, which the same run updates at every chord — so
  the one constant the live estimate carries was being moved by a feedback loop. It is
  now seeded once and held for the run. A related fix: the first measured run replaces a
  seeded lift outright instead of blending with it.
- **A session interrupted by a soak or a refill is no longer recorded as a heat-up.**
  Only a heater stop cancelled a session before, so a run that was used and topped up
  with cold water while the heater stayed on was scored as one very long heat-up to
  target. Its chord points are discarded too, and the reheat is started as the new
  session it is.
- **A cooling row could report the water rising.** The cooling recorder's previous
  crossing survived a heating cycle, so the first row after a run was measured from a
  temperature read before it started. Cleared when the heater comes on, and preheat now
  records nothing in either regime.
- **`wind` in the crossing log repeated `gust`.** It was written from the gust-preferred
  figure the model reads; it now carries the steady wind, so the two columns are two
  measurements.

### Removed

- **Newton ready at and Newton start at.** Diagnostic shadow sensors from the physical
  model's evaluation. They only ever existed in the 2026.9.1 pre-release, and the model
  they were watching now answers Ready at itself.

### Deprecated

- **Ready at** (`sensor.*_ready_at`), the compact text sensor. Use **Ready at time** and
  its `compact` attribute, with **Ready status** for the words. It keeps working.

### Also new since 2026.8.2

These shipped in the 2026.9.1 pre-release and are new to anyone coming from the last full
release. The [changelog](CHANGELOG.md) has them in full.

- **Four localised sensors** — **Ready at time**, **Ready status**, **Heat schedule
  start** and **Heat schedule status** — showing what Ready at and Heat Schedule show, but
  in your own time format, timezone and language, and carrying every attribute of the
  originals plus a `compact` one. The originals keep working and are deprecated in their
  favour; the README has a short migration section. Refs #20, thanks @IanJS46.
- **The heat schedule plans with the hourly forecast** rather than the temperature outside
  at the moment it commits, and so does a heat-up already under way. It falls back to the
  current reading whenever a forecast is missing or does not reach far enough ahead.
- **A repair notice when the weather source stops providing a forecast.** Raised after
  three consecutive failed reads five minutes apart, and cleared when the forecast comes
  back. Nothing is broken while it shows; estimates fall back and become less accurate.
- **A newly set schedule waits 90 seconds before it can start heating**, so a date and
  time picker that is still being edited cannot set the heater going while you type.
- **Estimates no longer carry the prediction bias.** Still learned from every finished
  heat-up and still recorded — simply not applied.
- **A stalled connection can no longer hang the integration.** Cloud calls now give up
  after ten seconds to connect and thirty to reply.
- **Fewer dropped polls on a flaky connection.** One connection is kept open per account
  and reused, instead of a fresh one — and a fresh DNS lookup — for every call.
- **No deprecation warning in the log after a restart.** The device-registry lookup uses
  the replacement where Home Assistant has it, and the original where it does not, so
  2026.3 to 2026.7 are still supported. Refs #24, thanks @svensoltmann.

**Full Changelog**: https://github.com/DTekNO/mspa-homeassistant/compare/v2026.8.2...v2026.12.1

---

### About MSpa for Home Assistant

A custom integration for MSpa hot tubs, installed through [HACS](https://hacs.xyz/). It
talks to the MSpa cloud, so the tub can be monitored and controlled from Home Assistant
and used in automations.

**What the integration does**

- **Control** — heater, filter, bubbles (with level), UVC and ozone, and the target
  temperature, as switches and a climate entity. Heating brings the circulation pump up
  first, because the spa will not heat without flow.
- **Monitor** — water temperature, heating state, heater power, filter status and faults,
  plus a connectivity sensor that stays available through the outage it reports.
- **Ready at** — when the water will reach the target, worked out live from the heat-up's
  own progress and the hourly weather forecast.
- **Heat schedule** — set the time you want the tub ready and it works out when to start
  heating, measuring your spa's heater and its heat loss as it goes.
- **Localised timestamps** — times in your own format, timezone and language.

📖 Installation, configuration and the prediction write-ups:
[README](https://github.com/DTekNO/mspa-homeassistant#readme).
