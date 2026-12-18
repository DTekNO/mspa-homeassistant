# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Added optional Bluetooth fallback for MSpa hot tub readings and controls, with automatic return to Wi-Fi and a connection type sensor.
- Added a Reconnect Wi-Fi button that sends saved network settings over Bluetooth and verifies that the hot tub comes back online.

## [2026.12.1]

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

### Fixed

- **Bubbles turned themselves back on.** A confirmed command left its raw keys in the
  retry payload, so a later unconfirmed command resent `bubble_level`.

### Changed

- **The spa's controls report unavailable while it reports a fault.** The switches, the
  thermostat and the bubble level. Sensors, the schedule settings and the schedule's own
  controls are unaffected, and an explicit service call is still delivered.
- **Switching the bubbles off sends only `bubble_state`.** Switching them on sends the
  level already set, or 1 when it is zero or missing.
- **The live estimate wanders much less.** Measured against the 15–16.10 run: the window
  widens from four to eight crossings when the target is far, and the carried lift is
  frozen for the duration of a run. Peak-to-peak wander in the first half of a long run
  falls from 166 to 102 minutes, with the systematic error largely gone.
- **Ready at time is rounded to the precision it has** — half-hourly beyond 8 h out,
  quarter-hourly beyond 3 h, five minutes inside that.
- **Ready at time is now nowcast from the run's own crossings.** Rate from a rolling
  window over the last four 0.5 °C boundaries, inverted to a trajectory through one
  carried constant, then walked forward over the hourly temperature forecast. No learned
  rates reach it. A `regime` attribute says which of four produced the time: `nowcast`,
  `opening` (held until the water has mixed), `scheduled`, or `fallback` (no weather
  entity, so no gap to compute).
- **The displayed estimate is no longer smoothed.** The rate cap, deadband and replan snap
  have gone; a correction lands in one step.
- **`tau` is taken from each completed run** rather than averaged across runs, so a refill
  or a drain is believed immediately instead of over several sessions.
- **Ready at time attributes.** Added `regime`, `nowcast_rate_c_per_h`, `nowcast_tau_h`,
  `nowcast_a_c_per_h`, `nowcast_lift_c`, `nowcast_gap_c`, `nowcast_air_c`,
  `nowcast_window_span_c`, `nowcast_window_hours`, `nowcast_crossings`,
  `nowcast_settled`, `nowcast_asymptote_c`, `nowcast_forecast_held`. Removed
  `effective_rate_deg_per_hour`, `computed_heat_rate_deg_per_hour`,
  `computed_cool_rate_deg_per_hour`, `heat_rate_cold/mid/hot_deg_per_hour`,
  `session_condition_scalar`, `prediction_bias`, `ambient_baseline_deg_c`,
  `ambient_factor`, `device_rate_deg_per_hour`, `progress_deviation` and `plan_settled`.

### Fixed

- **Heat schedule start rewrote itself every 30 s for the last 45 minutes before a
  start.** The planned start carried sub-second precision, so the state and the
  `start_at` attribute took a new value on every poll while rendering as the same
  HH:MM — 78 recorder rows, UI pushes and automation triggers per run. It is now
  published to the minute, as Ready at already was.

- **A cooling row could report the water rising.** The cooling recorder's previous
  crossing survived a heating cycle, so the first row after a run was measured from a
  temperature read before it started. Cleared when the heater comes on, and preheat now
  records nothing in either regime.
- **`wind` in the crossing log repeated `gust`.** It was written from the gust-preferred
  figure the model reads; it now carries the steady wind, so the two columns are two
  measurements.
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

### Added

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

- **Connectivity sensor.** A diagnostic binary sensor that reports whether the spa is
  still answering, and unlike every other entity it stays available when the spa is not,
  so an automation can trigger on it. Attributes carry `last_seen` and `offline_minutes`.
  Short gaps are ignored: the window is 10 minutes by default and configurable under
  Configure as "Call the spa offline after".

### Removed

- **Newton ready at and Newton start at.** Diagnostic shadow sensors from the physical
  model's evaluation.

### Deprecated

- **Ready at** (`sensor.*_ready_at`), the compact text sensor. Use **Ready at time** and
  its `compact` attribute, with **Ready status** for the words. It keeps working.

## [2026.9.1]

**No breaking changes.** No entity has been removed or renamed, no attribute has changed
meaning, and nothing on a dashboard or in an automation needs rewiring — every new sensor
sits alongside the existing ones. Two things you may notice, both under Changed: estimates
no longer carry the prediction bias, so Ready at and heat schedule times may shift
slightly, generally later; and one redundant option has gone from the settings dialog,
which changes nothing for anyone who had it on.

### Changed

- **Heat-up predictions now come from a two-parameter physical model.** The estimate used
  to be built from three learned heating rates plus a stack of corrections — a scalar for
  today's conditions, a per-band adjustment for outdoor temperature, a historical bias,
  and a plan frozen at the start of each run and revised only at temperature boundaries.
  Each of those existed to patch a model that had no outdoor temperature inside it.

  The replacement is one equation: the water heats at a rate set by the heater, minus a
  loss proportional to how far above the air it already is. Two numbers describe your
  spa — the standing loss, and the heater against the water it has to warm — and both are
  measured **while the spa is heating**. Nothing is learned from a cool-down, because a
  spa that is covered, topped up or simply used every day never provides one, and a model
  that quietly depends on days of idle cooling works well for the owner who has it and
  not at all for the owner who does not.

  The practical differences: outdoor temperature is now part of the calculation instead of
  a correction applied afterwards, so a cold night is priced correctly from the first
  estimate; the scheduler and the live estimate use exactly the same arithmetic, so they
  cannot drift apart mid-run; and adding water — rain, a top-up — is picked up during the
  next heat-up instead of contaminating the learned rates for weeks.

  A new spa starts from seeded values and replaces them with its own measurements, so
  estimates are sensible from the first heat-up. On that very first run you will see
  **Ready at hold still at the time the scheduler planned for, for roughly the first two
  hours,** before stepping once. That
  is deliberate, not a stall: the water is reported in half-degree steps, so until five
  crossings have passed there is no rate measured from your spa (the first two are
  discarded — the probe sees heated water before the tub has mixed), and an estimate that
  moved before then would only be reacting to rounding. The same hold applies at the start of every scheduled run, so what you see at handover is
  the time the scheduler planned for until the spa has measured its own rate. The **Ambient learning** diagnostic
  sensor gains a `thermal_model` attribute showing both parameters, how many samples are
  behind each, and the water volume and standing loss they imply — worth comparing
  against your spa's specification.

  The previous model remains selectable, and nothing about entity ids or attributes
  changes.

### Added

- **A newly set schedule waits 90 seconds before it can start heating.** The date and
  time picker commits each part as you change it, so setting the time first briefly
  reads as "today at that time" — and if that was already due, the heater started while
  you were still typing the date. The scheduler now acts only on a ready time that has
  been stable for a minute and a half. The Heat schedule start sensor still updates
  immediately; only the trigger waits.

- **Ready at and Heat Schedule now have localised counterparts.** Four new sensors —
  **Ready at time**, **Ready status**, **Heat schedule start** and **Heat schedule
  status** — show what the existing two show, but in your own time format, timezone and
  language. The originals are unchanged and keep working; they are deprecated in favour
  of the new pair and will be removed in a future major release, with notice.

  There is nothing you need to do today. When you next edit a dashboard card or an
  automation that reads one of them, it is worth pointing it at the replacement while
  you are there — the README has a short migration section. Reading an attribute is a
  one-word change, since the names and values are identical. The one thing that does not
  carry over is matching on the displayed text: a status sensor's state is an
  untranslated token (`start_now`, not `Start now`), because the words are translated per
  viewer.

  **Ready at time** now publishes everything **Ready at** does — `ready_at`,
  `ready_at_kind`, `minutes_remaining`, `direction`, the rate diagnostics, all of it —
  so both pairs are complete replacements rather than partial ones.

  The split exists because a single sensor cannot do both jobs. Home Assistant's time
  format is a per-user frontend preference with no server-side equivalent, while an
  entity state is one string every user sees — so a sensor that formats "10:34" itself
  can never honour your preference, and that is why the existing two are fixed to a
  24-hour clock and English. Home Assistant will do the formatting, but only for a state
  that is *nothing but* a timestamp, and it will translate a state only when the whole
  state is a fixed word. Neither can be applied to "Start at 10:34 +1d". Handing the
  time to one sensor and the words to another lets each be done properly.

  **Heat schedule start** also publishes everything the Heat Schedule sensor does —
  `start_at`, `target_time`, `target_temperature`, `circulating`, `temperature_basis`
  — with the same names and the same values. Without that the old sensor could never
  actually be removed, since it was the only entity carrying the live plan and the
  target: a dashboard or automation reading either was pinned to it. Note the state is
  the *held* start and `start_at` is the *live* one, exactly as before; they converge
  within three quarters of an hour of the start.

  Both timestamp sensors also carry a `compact` attribute — `14:00`, or `14:00 +3d` —
  for the one place the localised state will not go. A `picture-elements` overlay renders
  a timestamp as "11 September 2026 at 14:00", which is correct and runs off the side of
  the photo; that card prints an attribute raw, so the short form can be used there
  instead. It is formatted on the server and so is not localised, which is exactly why it
  is an attribute and not the state.

  Refs #20, thanks @IanJS46.

- **The heat schedule now plans with the forecast, not just the temperature outside
  right now.** A schedule is committed hours before it runs — an overnight plan settled
  at 22:00 for a 09:00 finish is made while the air is still falling and finishes after
  dawn — so the reading at the moment of committing describes neither end of the run. The
  integration now averages the hourly forecast over the hours leading up to your ready
  time and plans with that. Against exact hour-by-hour calculation this lands within
  0.2%, where the old approach was out by 14% on an autumn morning and 10% the other way
  on a winter night. In settled weather the difference is a few minutes; it grows as the
  season turns. Needs a weather entity that offers an hourly forecast, and falls back to
  the previous behaviour whenever one is missing, unavailable, or does not reach far
  enough ahead.

  **The same applies to a heat-up already under way**, where it matters more rather than
  less. Mid-run before dawn the thermometer is reading the coldest hour of the night
  while every remaining hour is warmer — on an autumn night that makes the estimate
  around 40% too long at 04:00, and it is what makes a Ready at time sit still all night
  and then race forward once the sun comes up. The window now covers the rest of the run
  and shrinks as the run proceeds. One exception worth knowing: a scheduled heat-up under
  the established model holds the plan it opened with, by design, so this helps free
  heating and the experimental model rather than a schedule already running.

  When a heat-up is long enough to run past the end of the forecast, the average is taken
  over a whole day rather than over whatever part of one the forecast happens to reach.
  Two days and one night is not a day's weather, and averaging an odd number of daylight
  and dark hours can shift the figure by a couple of degrees on nothing but where the run
  falls. Where the forecast does cover the whole run, the whole run is used however long
  it is — those are the hours the spa will actually be heating through.

- **A repair notice appears when the weather source stops providing what is needed.**
  Home Assistant's Repairs page will tell you if the weather entity is missing,
  unavailable, or offers no forecast, and say what to check. It waits for three
  consecutive failed reads, five minutes apart, before saying anything — so a brief
  outage at a restart does not raise one, but a weather source that is genuinely gone is
  reported within about a quarter of an hour. It clears itself when the forecast comes
  back. Nothing is broken while it is showing: estimates fall back to the current
  outdoor temperature, and then to the seasonal average this spa has learned its heating
  rates under, so they stay usable and become less accurate. Borrowed from Better
  Thermostat, which flags a missing outside-temperature sensor the same way.

- **Learned heating rates are now also stored corrected to a reference outdoor
  temperature.** A rate bucket used to store whatever rate it happened to see, under
  whatever weather prevailed while the water crossed that band — which is not a property
  of the spa. The conditions are not random across bands either: cold crossings always
  happen at the start of a heat-up and near-target crossings at the end, so a run
  starting in the evening learns its cold rate in the dark and its hot rate in the
  morning, every time. The result is a rate curve that flattens a little every session,
  which eventually leaves the physical model fitting a spa that barely loses heat. The
  corrected set is learned in parallel and drives nothing you see; it is scored against
  the shipping estimate on finished sessions, like the physical model, and will be
  adopted only if it does better. The diagnostic attributes also now report whether the
  three learned rates still decrease as the physics requires, and how far they sit from
  a curve a single time constant could draw.

- **Experimental: the physical heating model now runs alongside the one that ships.**
  This is the next step in the learning and prediction work rather than a change to it.
  Nothing here decides anything: your Ready at and heat schedule still come from the
  learned rate buckets, exactly as before.

  Newton's law describes a heated spa with two parameters where the integration currently
  uses three learned rate buckets plus a correction for the weather bolted on outside. It
  has one property the bucket model cannot: outdoor temperature is an *input* to it rather
  than something to be learned, so adopting it would delete the weather correction rather
  than improve it. Every finished heat-up is now priced by both models and scored against
  what actually happened, so the question gets settled by heat-ups rather than by argument.

  Two diagnostic sensors, **Newton ready at** and **Newton start at**, report what the
  physical model would have said. Please don't build automations or dashboard cards on
  them yet — they are unproven and may change without notice. They will be made more
  accessible gradually over the coming weeks as the evidence accumulates, and if the model
  proves out the improvement will arrive in the existing Ready at and Heat schedule
  sensors, which keep their ids and their meaning. There would be nothing to rewire then
  either.

  📖 **[How the heat-up is predicted](docs/prediction-models.md)** — both models, why the
  physical one is falsifiable where the buckets are not, and what the diagnostic
  attributes mean.

### Fixed

- **A stalled connection can no longer hang the integration.** Two calls to the MSpa
  cloud had no time limit: the one that sends a command, and the status read every
  update performs. If the connection was accepted but then went quiet — or never
  answered at all, which is what a dropped link looks like from this side — the call
  would wait indefinitely rather than failing and being retried on the next poll. Every
  call now gives up after at most ten seconds to connect and thirty to reply.

- **Fewer dropped polls on a flaky connection.** Every call to the MSpa cloud opened a
  new connection, which meant a fresh DNS lookup each time — around 2,900 a day at the
  normal polling rate, each one a chance to fail. The integration now keeps one
  connection open per account and reuses it, so a brief network or DNS hiccup no longer
  has to land on a poll that would otherwise have succeeded. Nothing changes about how
  often it polls or what it asks for; there is simply less to go wrong in between.


- **No more deprecation warnings in the log after a restart.** The device-registry lookup
  used during the one-time migration of the old device identifier used a call that Home
  Assistant deprecated in 2026.8. The integration now uses the replacement where it
  exists and the original where it does not, so the warning is gone on current Home
  Assistant without dropping support for 2026.3 to 2026.7. Thanks to @svensoltmann for
  reporting. Refs #24

### Changed

- **Estimates no longer carry the prediction bias.** It is still learned from every
  finished heat-up and still recorded — it is simply not applied. The bias predates the
  correction for outdoor temperature and was a catch-all for the same thing, so it had
  become a second, blind correction for a cause already being handled; and because it
  cannot distinguish a model that is systematically wrong from one odd session, a single
  strange run could tax every accurate one that followed. Across seven recorded
  sessions, estimates were out by 44 minutes on average without it and 60 with it. Your
  Ready at and heat schedule times may shift slightly, generally later. The integration's
  storage file now records what the bias would have predicted alongside what was
  predicted, so it can be judged on real sessions and switched back on if it earns it.

- **The Ambient learning sensor no longer goes unknown when the weather source is
  down.** It reports 1.0, which is what is actually happening — with no outdoor reading
  no correction is applied — and a new `ambient_source` attribute says whether that 1.0
  was measured or is standing in for a missing reading. Going unknown claimed an
  ignorance the integration did not have, and left a hole in a statistic meant to be
  charted over weeks, where a gap looks the same as the spa being switched off.

- **The "Adjust estimates for the outdoor temperature" option is gone.** Configuring a
  weather entity is now the whole of the decision: set one and estimates are corrected
  for the weather, leave it empty and they are not. The option was a second way of saying
  the same thing, and its only distinct state — a weather entity configured but the
  correction switched off — was one nobody wanted. Nothing changes for anyone who had it
  on, which was the default.

## [2026.8.2]

Everything here is new since **2026.8.1**, the last full release. This release is focussed on
improving the learning and prediction algorithms for planning a heat-up from cold and
for display of the best estimate for when the required temperature will be reached, taking account
of current outside conditions.

**How the prediction works, in short.** The integration learns how fast your spa heats,
from the spa's own reported temperature, and uses that both to tell you when the water
will be ready and to decide when to start heating to hit a scheduled time. The rate is
not a single number: water heats more slowly as it approaches the setpoint, so the rate
is learned separately for the cold, middle and near-target stretches of a heat-up.

**Those rates are always a little out of date, and mostly because of the weather.** The
same spa that climbs at 1.3 °C/h on a mild afternoon will manage noticeably less on a
cold, windy night, and the difference grows as the water gets hotter and loses heat
faster to the air. A rate learned across the summer cannot describe today on its own, so
the estimate has always been corrected for the outside temperature — but that correction
is a guess made at the moment heating starts, and a long heat-up can run from a cold
morning well into a warm afternoon.

**This release stops trusting that opening guess for the whole run.** The heat-up is
watched as it happens: at each stage the integration compares how long the water actually
took against how long it had predicted, and applies the difference to everything still to
come. The learned rates themselves are unchanged by this — they go on improving slowly,
across sessions — but the estimate you are shown now follows the conditions of the day
rather than the assumption it opened with.

**The *Ready at* estimate now corrects itself while the water heats.** Before, it leaned on
rates learned in earlier sessions for the whole of a run, and could stay hours wrong
almost to the end. It now measures how long each stage actually took against how long it
was supposed to, and rescales the rest of the plan by the difference.

**When heating starts, this mspa integration now brings the circulation pump up first.** The spa
will not turn on the heater without flow, so this ensures that the pump is always running
before commanding the heater to start. This is in addition to the guard imposed by the mspa itself.

### Added

- **Cancel Heat Schedule button** — clears a pending schedule and leaves the heater alone.
  Requested by romd87. Automatable with `button.press`.

### Changed

- **When heating is initiated, the circulation pump is started first.** The integration
  waits, or retries, for confirmation that the pump is running before starting the heater. This is
  just an extra safeguard in case the mspa rejects heating with an error.

- **The *Ready at* time is revised during heating at 30 °C, at 37 °C, and once with half a degree to go.**
  Each revision measures the stage just completed and scales what remains by how wrong it
  turned out to be.

- **The correction follows current conditions rather than an average of the session.** A
  long heat-up can start on a cold morning and finish on a warm afternoon, so the stage
  just finished describes what is coming better than the whole run does.

- **A heat-up you started manually shows its own ready time, even with a schedule pending.**
  Raising the setpoint while a schedule was set left the display showing the scheduled
  day, with no way to see when the water you were actually heating would be warm. A heat-up
  happening now takes precedence for the *Ready at* predictor; the schedule is
  untouched and takes over again afterwards.

- **Heating rates are measured over a wider span.** A single 0.5 °C step was too short to
  time accurately, and taught the model rates below what
  the spa actually achieved. The hot rate is now learned over 37–39 °C rather than
  everything above 37, where a 40 °C setpoint spends its slowest hour and drags the rate
  down for the rest of the stretch. The cold rate is bounded at 20 °C for a different
  reason: no recorded heat-up has started below 22 °C, so there is nothing to learn from
  down there and a guess would be worse than an extrapolation.

- **The estimate reads in five-minute steps and no longer wobbles.** Minute precision on
  something hours away was never real. *Ready at* used to oscillate as it re-planned from
  every reading; it now holds steady between the three revisions and moves once at each.

### Fixed

- **The estimate no longer walks away from a good opening.** It used to re-plan part way
  through a stage, comparing a partial measurement against a whole-stage rate — a
  difference that is arithmetically real and physically meaningless. On 2026-08-20 that
  turned an opening 8 minutes out into one 58 minutes out.

- **A heat-up that starts below 20 °C behaves like any other.** It learned nothing at all
  and got no revision until 30 °C, because the measurement it offered was refused for
  starting below the range the rates are learned in.

- **Stopping a heat-up part way is no longer recorded as having finished it.** Dropping
  the thermostat onto the water counted as arrival, so an abandoned run reached the stored
  history as a completed prediction.

- **Ready at no longer says "Ready" after a restart** on a spa nowhere near its target. A
  warm tub sitting above a parked setpoint was read as an arrival.

- **A thermostat turned down onto warm water is not the spa becoming ready**, and the dial
  is allowed to settle before a change counts, so turning it from 38 to 39.5 no longer
  discards the session's measurements on the way past.

- **A schedule left far in the past no longer starts the heater.** Editing the date to a
  past day — the only way to clear a schedule before the button existed — cleared it but
  switched the heater on as it went.

### Verified

- A 16.5-hour heat-up from 22.0 to 39.5 °C predicted to within **2 minutes**.
- The 2026-08-25 session — nearly twelve hours from 24.5 °C on a 10.8 °C morning —
  finished within **2 minutes** of its final estimate, having converged from an opening
  three and a half hours out.

## [2026.8.1]

A consolidation release for the **⚠️ Experimental [Predictive Scheduling](README.md#experimental-predictive-scheduling)**
feature from 2026.7.1 — the **Heat Schedule** and **Ready at** sensors are now
substantially more trustworthy. A systematic bias that had been re-teaching the
model optimistic heating rates is gone, three bugs that left `Ready` stuck are
fixed, and the estimate no longer jumps around as it corrects. **If you tried
predictive scheduling in 2026.7.1 and found the estimates drifted or `Ready` got
stuck, this is the release to retry with.** Nothing about the core spa controls
changes.

### Fixed — heating estimates

- **Heating and cooling rates were learned systematically too fast.** Water
  temperature reports in 0.5 °C bands, so the first band crossing after heating
  starts measures where inside the band the water happened to be, not how fast it
  is warming — reading roughly double the truth. It is now used only to fix
  position, with rate learning starting from the second crossing. Cooling was
  affected on every thermostat cycle and gets the same treatment.

### Fixed — the `Ready` state and restarts

- **`Ready` could outlive the heat it advertised.** Lowering the thermostat after
  a soak deliberately keeps `Ready` showing, but nothing ever withdrew it — water
  at 24 °C two days later still reported ready. It now stands down once the water
  has cooled 3 °C below its peak; see
  [Why it still says `Ready`](README.md#why-it-still-says-ready-after-you-turn-the-thermostat-down).

- **`Ready` stayed stuck after raising the thermostat**, showing ready with
  degrees still to heat instead of recalculating.

- **`Ready` stayed stuck after a schedule finished**, persisting through cool-down
  until a new schedule was set or the integration reloaded.

- **A restart during scheduled heating forgot the session had started**, and
  computed a fresh start time for a heater that was already running.

### Added

- **A real timestamp for automations.** `ready_at` now carries a full ISO 8601
  timestamp whenever the state shows a time — including while a schedule is
  pending and the spa is cooling toward a standby setpoint, which previously
  reported nothing at all. `ready_at_kind` says whether that is the schedule you
  set or a live prediction. The Heat Schedule sensor's `start_at` can be used the
  same way, which helps if your spa needs a preparatory step before heating. See
  [Getting a timestamp instead of the display string](README.md#getting-a-timestamp-instead-of-the-display-string).

### Changed

- **The Ready at estimate no longer jumps.** Corrections used to arrive in lumps
  (`12:19 → 12:49`); the display now ramps at up to 3 minutes per minute, while
  genuine replans are still followed immediately.

- **`effective_rate_deg_per_hour` now shows the rate actually in use**, not the
  flat global average, which drives nothing. All
  [sensor attributes](README.md#sensor-attributes) are documented in the README.

- **Diagnostics are self-sufficient** — log lines carry the effective rate, the
  per-band rates and the correction factors, and rate learning decisions are
  logged at INFO.

### Internal

- Prediction-accuracy bookkeeping no longer records nonsense sessions from a
  setpoint change.
- Rate tracking extracted from the update loop and covered by tests, including a
  regression built from the log that exposed the phase-uncertainty defect.
  152 tests in total.

## [2026.7.1] - 2026-07-30

### Summary

This release introduces **predictive scheduling**: tell the spa when you want to use it, and the integration works out when to start heating — learning your spa's actual thermal behaviour as it goes, and adjusting for the weather.

Three new entities (**Ready at**, **Heat Schedule**, **Scheduled for**) replace the two old time-to-target sensors. The prediction model gains an **ambient-aware heating-rate correction**: with an optional weather entity configured, the integration knows that a cold, windy night slows the final approach to set-point far more than it slows warming cold water, and shifts the heating start time earlier accordingly. Both scheduling sensors now derive "Ready" from a single shared code path, so they can no longer disagree with each other.

> **Versioning change**: this project now uses calendar versioning (`YYYY.M.PATCH`), replacing the previous `3.x.y` scheme. `2026.7.1` supersedes `3.0.5`.

### Added

#### Predictive scheduling entities *(Experimental)*

- **Ready at sensor** — one human-readable answer to "is the spa ready, and if not, when?" (`10:34`, `10:34 +1d`, or `Ready`). Exposes `minutes_remaining`, `ready_at` (ISO 8601 timestamp), a `color` attribute for Mushroom-style cards, and full diagnostic attributes including direction, per-bucket heat rates, session scalar, and prediction bias.
- **Heat Schedule sensor** — predicts when to *start* conditioning to hit a planned session time (`Start at 04:15`, `Start now`, `Heating`, `Ready`, `Not scheduled`). Uses the learned temperature-bucketed rates and works for both heating and cooling. Requires the **Scheduled for** datetime control to be set.
- **Scheduled for** datetime control — a datetime entity owned by the device (appears in the device panel), so no external `input_datetime` helper is needed. Set it to when you want the spa ready and the schedule recalculates automatically.
- **Automatic schedule trigger** — when the computed start time arrives the integration sets the target temperature and turns the heater on by itself. The schedule is re-evaluated continuously until it fires, so an overnight cool-down that slows the spa moves the start time earlier rather than silently missing the target.
- **Schedule lookahead horizon** — beyond the configured horizon (default 5 days) the Heat Schedule sensor reports `Scheduled +Nd` rather than projecting a start time that far out, since the water temperature and learned rates will both have moved by then. Planning weeks ahead therefore still shows on a dashboard as a confirmed schedule, and `Not scheduled` keeps its distinct meaning: no schedule is set. Raise the horizon in the integration options if you want precise start times sooner.

#### Ambient-aware heating-rate correction *(Experimental)*

- **Weather-driven rate correction** — with an optional weather entity configured, learned bucket rates are scaled by current outdoor temperature relative to a learned seasonal baseline:

  ```
  factor = clamp(1 + sensitivity × (ambient_now − ambient_baseline), 0.3, 1.5)
  ```

  Sensitivity is **per temperature bucket** (cold `0.0`, mid `0.02`, hot `0.06` per °C), reflecting the physics: heat loss scales with the water-to-air temperature difference, so cold water is nearly insensitive to outdoor conditions while the near-setpoint "hot" bucket is affected most. This matches observed cold-night behaviour, where the cold and mid buckets track their learned rates but the hot bucket collapses.
- **Self-learning ambient baseline** — a slow EMA (α = 0.05) of observed session temperatures establishes what "normal" outdoor conditions look like for your location and season, so the correction is relative to your own climate rather than a hard-coded assumption. Seeded at 15 °C until enough samples accumulate.
- **Correction precedence** — a bucket already observed during the current session is used verbatim (real data beats any model); otherwise the empirical session scalar wins if active; otherwise the weather model applies. This makes the weather model matter exactly where it is needed — the pre-start estimate, before any observation for today exists.
- **Graceful degradation** — with no weather entity configured, or when the weather entity is unavailable, the correction factor is `1.0` and estimates fall back to the plain learned rates. Nothing is required to opt out.
- **Gentler rate decay with weather data** — stored bucket rates decay ≈ 0.6%/day with a weather entity configured versus ≈ 2%/day without, since `ambient_rate_factor` explains some of the seasonal variation directly and the stored rates therefore stay useful for longer.
- New diagnostic fields recorded per session: `ambient_temp`, `ambient_wind`, `ambient_baseline`, and `ambient_factor_hot`.

#### Other additions

- **Device-reported heating rate clamped** — the API `device_heat_perhour` seed value is now clamped to 0.5–2.0 °C/h to prevent implausible cold-start estimates. Models that report zero have no cold-start seed and will not produce estimates until the EMA has real data.

### Changed

- **Ready at is context-first** — the sensor now decides *which* target it is talking about before estimating anything, resolving cases where a pending schedule targeted a different temperature than the current thermostat set-point. Three explicit contexts:
  - **Schedule pending** (a future schedule that has not fired) → shows the scheduled ready time, or `Ready` if the water is already at the scheduled temperature.
  - **Scheduled heating** (the trigger has fired) → shows a live ETA to the *scheduled* temperature, ignoring the original plan.
  - **Free** (no schedule) → shows an ETA to the thermostat set-point, or `Ready`.

  This fixes a reported bug where a stale "at target" latch from an earlier low-temperature session made the sensor read `Ready` while the Heat Schedule sensor still showed `Start at 12:50`.
- **Anchor-based ETA** — estimates are computed from a fixed (temperature, timestamp) anchor rather than being recalculated from scratch each poll. The displayed time now stays stable while the water temperature is unchanged and moves only when there is new information, instead of drifting by a minute on every poll.
- **Ready at and Heat Schedule now share one readiness definition** — the Heat Schedule sensor previously applied its own `within 1 °C of target` shortcut, which could declare `Ready` up to an hour before the Ready at sensor agreed. It now delegates to the same function the Ready at sensor uses, so the two entities always converge on `Ready` simultaneously.
- **Heat Schedule holds `Heating` once triggered** — after the trigger fires the sensor reports a stable `Heating` rather than oscillating between `Start now` and `Start at HH:MM` as the temperature fluctuates during thermostat cycling.

### Fixed

- **Bubbles could not be switched on without first setting a level** — the device reports `bubble_level = 0` while bubbles are off, so the turn-on command was sent as `{bubble_state: 1, bubble_level: 0}` and silently ignored by the spa. The level is now clamped to at least 1 on turn-on, so the switch works on its own. Spas that report a non-zero level while off are unaffected — their last-known level is preserved.
- **Setting a bubble level started the bubbles without the switch following** — setting a level activates the blower as a device-side effect, but Home Assistant did not know. The level service now sends the state explicitly and registers `bubble = on` for command confirmation, so the switch no longer snaps back to off on the next poll.
- **Bubble level slider did not update until the next poll** — the new level is written to the local state cache immediately, so the slider reflects the chosen value on the next render instead of waiting for cloud confirmation.
- **`UnboundLocalError` in Ready at attributes after a schedule trigger** — reading the sensor's attributes immediately after the schedule fired could raise instead of returning values.
- **Prediction bias could drift on restart and move away from recent accuracy** — the bias was recomputed from stored session history on every load, weighting past sessions by how closely their weather matched *current* conditions. That made it change on restart with no new data (observed moving 1.072 → 1.060 across a restart), and because the weights were re-derived against instantaneous wind it could rise after a session whose accuracy should have lowered it (observed 1.055 → 1.060 → 1.063 while the two sessions concerned came in at ratios of 1.016 and 0.964).

  The effect was systematic over-estimation: on the sessions analysed the raw rate model was accurate to ±2.6% while the biased estimate was out by 6.9% — the correction was making predictions 2.6× worse and starting scheduled heat-ups roughly 30 minutes earlier than necessary.

  The bias is now an incremental EMA (α = 0.3) folded in **once per completed session** and persisted directly, so it changes only when there is new evidence and a session below the current bias always pulls it down. Weather no longer participates — adjusting for conditions is the rate model's job via `ambient_rate_factor`. The clamp is tightened from [0.5, 2.0] to [0.9, 1.1], since the segmented model does the real work and the bias should only ever be a small residual. On upgrade, stored history is replayed through the new EMA so accumulated learning is preserved rather than discarded.
- **Re-asserting the same scheduled time re-armed the scheduler** — `datetime.set_value` on **Scheduled for** committed unconditionally, and committing deliberately clears the trigger and readiness latches so that a genuine reschedule takes effect. Any automation run that recomputed the same time therefore re-armed the scheduler: mid-heat-up the trigger would re-fire, the target temperature would be resent, and the Heat Schedule sensor would drop out of `Heating` back to a start-time state.

  This is easy to hit with the calendar-sync automation in the README, because a `state` trigger on a calendar entity fires on attribute-only changes — so an edit to `end_time`, `message` or `location` re-runs the automation while `start_time`, and hence the computed ready time, is unchanged.

  Setting a time that matches the one already set is now a no-op. A genuine change still re-arms the scheduler exactly as before.

### Removed
- **⚠️ BREAKING: "Ready At" timestamp sensor removed** *(Experimental)* — the `sensor.mspa_xxx_ready_at` timestamp entity (device class: timestamp) has been removed. It is replaced by the new **Ready at** sensor.

  **Migration**:
  - Dashboards showing the timestamp → use the sensor state directly (`10:34`, `10:34 +1d`, `Ready`)
  - Conditional cards using `state_not: unavailable` → change to `state_not: Ready` (the sensor stays available and shows `Ready` when at target)
  - Automations triggering `to: unavailable` (spa reached target) → change to `to: "Ready"`
  - Automations/templates reading the timestamp value → use the `ready_at` attribute on the new Ready at sensor

- **⚠️ BREAKING: "Time to Target Temperature" sensor removed** *(Experimental)* — the `sensor.mspa_xxx_time_to_target_temperature` entity has been removed. All its attributes have been merged into the new **Ready at** sensor.

  **Migration**:
  - Dashboards or cards showing minutes → use `state_attr('sensor.mspa_xxx_ready_at', 'minutes_remaining')`
  - Conditional cards using `state_not: unavailable` → change to `state_not: Ready`
  - Automations comparing minutes numerically → use `state_attr(..., 'minutes_remaining') | int`
  - Attribute references (`direction`, `prediction_bias`, bucket rates) → same attribute names, now on the Ready at sensor

### Internal

- **Scheduling test suite rebuilt** — the three large per-sensor test files are replaced by scenario-based suites covering the named use patterns (cold start, stale latch with a higher pending schedule, thermostat lowered while at temperature, warm day at scheduled temperature), the readiness latch state machine, trigger firing and guard conditions, the ambient-rate correction, prediction-bias monotonicity and clamping, the schedule re-assert guard, the lookahead horizon, and spa control coupling (filter→heater, bubble level→on). 107 tests, ~0.2 s.
- **Weather affects the rate model, not the bias.** A development iteration weighted the bias by weather similarity to current conditions; that proved unstable and was dropped in favour of `ambient_rate_factor`, which is where conditions belong. A properly learned weather model is planned — see [ROADMAP](ROADMAP.md#learned-weather-factor).
- `homeassistant.core.callback` is now stubbed as an identity decorator in the test harness. As a bare mock it replaced every decorated method with a mock, silently turning them into no-ops and making them untestable.

---

## [3.0.5] - 2026-06-16

### Fixed
- **Prediction learning history lost on restart** — heating rates, bias correction, and session history are now reloaded from persistent storage on startup, preserving accumulated learning across restarts (experimental learning and prediction feature)

---

## [3.0.4] - 2026-05-28

### Fixed
- **Prediction bias calculation** — runs with insufficient temperature delta are now filtered out, preventing inaccurate bias corrections

---

## [3.0.3] - 2026-05-06

### Fixed
- **Prediction bias outliers** — outlier ratios are now rejected in the bias calculation to improve estimate accuracy

---

## [3.0.2] - 2026-05-05

### Fixed
- **Deadlock when turning filter off** — the filter-off command could hang indefinitely
- **Rapid polling storm during preheat** — excessive API traffic during the preheat cycle
- **Command confirmation timeout loop** — unconfirmed commands could trigger infinite rapid-poll cycles
- **30-second command latency** — duplicate confirmation mechanisms caused unnecessary delays
- **Silent command failures** — commands acknowledged by the cloud but ignored by the spa are now retried once
- **Rapid command sequences** — sending two commands quickly no longer causes stale retries or conflicting state

### Added
- **3-tier adaptive polling** — polling interval adjusts automatically based on spa activity:
  - **Idle (120s):** nothing running, state stable for 10+ minutes
  - **Active (30s):** heater, filter, bubble or jet is on
  - **Rapid (1s for 15s):** after sending a command from HA
  - **External change (5s for 15s):** when someone uses the physical panel or MSpa Link app
- **Historical prediction bias correction** — past prediction accuracy is used to correct future time-to-target estimates, fading naturally as the rate model improves
- **Device Detail diagnostic sensor** — extended device info fetched once on startup (product images, device UUID, warning code, etc.)
- **Temperature-bucketed heating rates** — heating rate tracked in three temperature ranges for more accurate long-run estimates
- **Session condition scalar** — ambient conditions (hot/cold day) are reflected in the estimate within the first few minutes of heating
- **Prediction accuracy tracker** — logs estimated vs actual heating times for each session (last 10 persisted)
- **Time-decay on stored rates** — stale seasonal data gradually loses influence over time
- New sensor attributes: `heat_rate_cold/mid/hot_deg_per_hour`, `session_condition_scalar`, `prediction_bias`

---

## [3.0.1] - 2026-04-23

### Fixed
- Time to Target sensor now genuinely counts down instead of showing the same value every poll
- "Time to Target" and "Ready At" sensors no longer go out of sync with each other

### Added
- Learned heating/cooling rates are saved and restored across restarts — no more warm-up period after a reload
- Jet switch now shows the `mdi:turbine` icon

### Migration
- The old `sensor.*_heating_time_remaining` entity will appear as unavailable after upgrading. Delete it from **Settings → Devices & Services → Entities** once the new `sensor.*_time_to_target_temperature` is confirmed working.

---

## [3.0.0] - 2026-04-13

### Summary
This release adds multi-device support — you can now add multiple MSpa hot tubs from the same account as separate integrations in Home Assistant. Existing single-device setups are automatically migrated. It also brings dynamic diagnostic sensors, firmware version reporting, multi-device reliability improvements, and a developer demo mode.

### Added
- **Multi-Device Support** - Add multiple MSpa hot tubs from the same account
  - Two-step config flow: enter credentials, then select which device to add
  - Each device gets its own config entry, coordinator, and set of entities
  - Already-configured devices are filtered from the device picker
  - Clear abort message when all devices on the account are already configured
  - Config flow skips the credential step when adding a second spa, reusing credentials from the first entry automatically

- **Translations** - Added `translations/en.json` for reliable UI string display in custom integrations

- **Firmware Version Sensor** - New sensor combining `wifi_version` and `mcu_version` from the device list API into a single `"141-3A1"` style value, matching the format shown in the MSpa app

- **Time to Target Temperature Sensors** *(experimental)* — available on **all** models
  - **Time to Target Temperature** — minutes until the set-point is reached (heating *or* cooling direction)
  - **Ready At** — absolute timestamp of when the spa should be ready
  - Both sensors become **unavailable** once the target temperature is reached, making them easy to use in conditional cards and automations
  - Rate is **self-learned** via an exponential moving average (EMA) of observed 0.5 °C temperature steps — no reliance on device-reported values
  - **Heating rate** sampled during full-heat mode; **cooling rate** sampled passively when heater is off and temperature is dropping
  - Outlier rejection (e.g. adding hot/cold water mid-session) prevents spikes from corrupting the EMA
  - Device-reported `device_heat_perhour` (Oslo series etc.) used as a heating fallback until the EMA has enough data
  - Marked experimental: algorithm is new and needs a few weeks of real-world validation across seasonal conditions — feedback welcome

- **Dynamic Diagnostic Sensors** - Diagnostic sensors are now created automatically from every key in the thing-shadow payload that is not otherwise handled by a structured sensor. New firmware keys appear as new sensors without any code changes; removed keys disappear.

- **Shared Rate Limiter (`_MSpaThrottle`)** - Per-account spike-arrest rate limiter (0.4 s minimum between requests) shared across all coordinators for the same account, preventing API rate-limit errors (code 11000) when two spas start up simultaneously

- **Shared Auth Store** - All coordinators for the same MSpa account share one token and one `asyncio.Lock`, eliminating token-collision races on startup

- **Entry Title Self-Correction** - On each startup the integration checks whether the config entry title matches the device alias returned by the cloud and corrects it if not. Prevents stale titles persisting across restarts without a delete-and-re-add.

- **Block Device-Only Deletion** (`async_remove_config_entry_device`) - Prevents users from deleting the spa device from the device-detail page without removing the integration entry, avoiding ghost entities. HA redirects the user to delete the integration entry instead.

- **Improved Device Info** — device page now shows firmware version (`141-3A1` format), serial number, MAC address, and model ID sourced from the device list API

- **Developer Demo Mode** - Use email `demo@mspa.test` (any password) to add up to three virtual spa devices (Frame / Oslo / Alpine) with no cloud connectivity. Status polls return realistic drifting mock data; commands update mock state in memory. See the README for full details.

### Changed
- **Config Flow** - Redesigned as a two-step flow
  - Step 1: Enter email, password, and region (with auto-detection)
  - Step 2: Select device from your account (auto-selected if only one)
  - Duplicate device prevention via unique_id per physical device

- **Device Identity** - Devices now use the real MSpa device ID as their identifier
  - Enables proper multi-device support in the device registry
  - Existing devices are automatically migrated from the old generic identifier

- **Entity Unique IDs** - Diagnostic sensor unique IDs now include the device ID suffix
  - Prevents entity collisions when multiple devices are configured
  - Existing entities are automatically migrated to the new format

- **Diagnostic Sensor Keys are Verbatim** - The coordinator no longer normalises shadow payload key names (e.g. `wifivertion`, `mcuversion`). Old key names appear as-is so that firmware renames become visible in the UI rather than being silently hidden. The firmware version sensor uses the authoritative values from the device list API.

- **Auth Cleanup on Full Unload** - `async_unload_entry` now correctly removes the shared auth store when the last entry is unloaded.

- **Code Quality** - Extracted helper functions and removed dead code
  - `_build_headers()` and `_obfuscate_email()` helpers in API client
  - `_get_option_int()` and `_calculate_total_power()` helpers in sensor module
  - Removed unused `RAPID_POLL_MAX_ATTEMPTS`, `_update_lock`, and trivial `async_request_refresh` override
  - Fixed `authenticate()` silently returning stale token on failure — now raises `RuntimeError`
  - Config flow distinguishes `invalid_auth` from `cannot_connect` errors

### Fixed
- **Filter Status Unique ID** - Fixed missing underscore in `filter_status` entity unique ID (`mspa_filter_status{id}` → `mspa_filter_status_{id}`)
- **Command Serialisation** - Write commands across two coordinators for the same account are serialised via a shared `api_lock`, preventing interleaved command payloads
- **`MSpaDiagnosticSensor.state`** - Fixed property reading from the internal `_last_data` dict instead of the public coordinator property which can be `None` on first load

### Migration
- **Automatic**: Device identifiers, entity unique IDs, and the filter_status fix are all migrated automatically on first startup after upgrade. No manual action required.
- **If you experience issues**: If entities appear duplicated or missing after upgrading, remove the integration and re-add it. Your device will be rediscovered automatically.

---

## [2.1.0] - 2026-02-16

### Summary
This release significantly improves power cycle detection and state restoration, addressing the MSpa hardware's tendency to reset to Fahrenheit and default settings after power cycles.

For a complete list of all bug fixes, improvements, and detailed feature descriptions, please refer to the [full CHANGELOG on GitHub](https://github.com/DTekNO/mspa-homeassistant/blob/main/CHANGELOG.md).

### Added
- **Enhanced Power Cycle Detection** - Multiple detection methods for reliable power cycle detection
  - is_online transition detection (original method)
  - Multi-parameter change detection (catches quick power cycles)
  - Temperature unit reset detection (monitors F/C unit changes)
  - Improved logging with emoji indicators and detection method information

- **Always Enforce Temperature Unit** - New configuration option
  - Continuously enforces temperature unit on every update
  - For devices that frequently forget unit without full power cycles
  - Independent from power-cycle-only tracking option

- **State Restoration After Power Outage** - Automatic restoration of device settings
  - Saves state before power loss (temperature, heater, filter, ozone, UVC)
  - Optionally restores saved states when power returns
  - Includes delays between commands for reliable execution
  - Detailed logging of each restoration step

### Changed
- **Temperature Unit Management** - Improved temperature unit handling
  - Automatic unit tracking now optional (power-up only)
  - New "always enforce" option for continuous monitoring
  - Works independently - no manual unit selector needed
  - Both options can be used together or separately

- **Logging & Diagnostics** - Enhanced logging for troubleshooting
  - Clear power ON/OFF detection messages with emoji indicators
  - State saving confirmations with values
  - Individual restoration step status
  - Warnings for potential false positives

### Configuration
Three optional settings available in integration configuration:
1. **Track temperature unit**: Set device unit to match HA system unit on power-up
2. **Always enforce unit**: Continuously enforce temperature unit on every update
3. **Restore previous states after power outage**: Restore device states when MSpa powers back on

**Note**: All features are disabled by default to maintain backward compatibility. Visit Settings → Devices & Services → MSpa → Configure to enable new features after upgrading

---

## [2.0.0] - 2026-01

### Summary
This major release introduces multi-region support and comprehensive energy monitoring capabilities for your MSpa hot tub.

### Added
- **Multi-Region Support (Experimental)** - Support for ROW, US, and CH regions
  - Auto-detection based on Home Assistant country setting
  - Manual region override during setup
  - Regional endpoints: ROW (Europe), US (United States/Canada), CH (China/Hong Kong/Macau)
  - Fallback to ROW region for maximum compatibility
  - Region endpoints identified from [openHAB MSpa binding](https://github.com/weymann/openhab-addons/tree/main/bundles/org.openhab.binding.mspa)

- **Power and Energy Monitoring** - Comprehensive power tracking
  - Individual power sensors for pump, bubble blower, and heater
  - Total power sensor with component breakdown in attributes
  - Energy dashboard integration with built-in total energy sensor (kWh)
  - Configurable power values for each component
  - Persistent energy tracking across Home Assistant restarts
  - Trapezoidal integration for accurate energy measurements
  - Default values based on MSpa Comfort C-BE061 specifications

- **Adaptive Polling** - Smart polling frequency
  - Automatically increases to 1 second when changes pending or during preheat
  - Timeout protection returns to 60-second polling after 15 seconds
  - Improved responsiveness for state updates
  - Reduced API load during idle periods

### Changed
- **Offline Detection** - Entities now correctly show as unavailable when hot tub is offline
- **HVAC Action States** - Added `preheating` state to climate entity for better visibility
- **Input Handling** - Strips leading/trailing whitespace from username/password (copy/paste friendly)

### Documentation
- Comprehensive power/energy monitoring documentation with calibration guide
- Multi-region setup instructions with visual guides
- Updated screenshots with meaningful filenames

**Note**: Multi-region support is experimental. ROW region is well-tested; US and CH have had limited testing

---

## [1.0.11] - 2025

### Changed
- **Input Handling** - Improved username and password handling for whitespace from copy/paste
- **Logging** - Enhanced diagnostic logging for authentication and token management

### Fixed
- Minor bug fixes and stability improvements

---

## [1.0.10] - 2025

### Changed
- **Error Handling** - Improved error handling and logging for API failures and connection issues
- **Documentation** - Updated to reflect new features and configuration options

### Fixed
- Minor bug fixes and performance improvements

---

## [1.0.9] - 2025

### Added
- **Diagnostic Sensors** - Filter status, heater timer, and fault sensors (disabled by default)
- **HVAC Actions** - Included `hvac_actions` in climate entity

### Changed
- **Device Info** - Improved device info and entity naming for better Home Assistant integration

### Fixed
- Code cleanup and minor bug fixes

**Note**: If upgrading, review new diagnostic entities in the entity registry and enable if needed

