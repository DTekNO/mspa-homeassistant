# MSpa Custom Component Integration and Installation via HACS

[![hacs][hacs-badge]][hacs-url]
[![Validate with HACS][hacs-validation-badge]][hacs-validation-url]
![Maintenance][maintenance-badge]
[![release][release-badge]][release-url]
![GitHub Downloads (all assets, all releases)][downloads-badge]
![GitHub Downloads (all assets, latest release)][downloads-latest]



This repository contains a custom Home Assistant component. You can easily install it using [HACS](https://hacs.xyz/).

## Overview

This custom Home Assistant integration implements a device to control an MSPA hot tub.  
It allows users to monitor and control various functions of their MSPA hot tub directly from Home Assistant, enabling automation and remote management.

Key features:
- Turn the hot tub on or off
- Adjust temperature settings
- Control bubbles and filtration
- Monitor current status and temperature

Refer to the installation and configuration instructions below to get started.

## Installation

1. **Install via HACS:**
    - In Home Assistant, go to **HACS** > **Integrations**.
    - Search for **MSpa** or **MSpa Hot Tub**.
    - Click on the integration to open it, then click **Download**.

2. **Restart Home Assistant:**
    - Go to **Settings** > **System** > **Restart** to apply the changes.
    - Alternatively, Home Assistant will provide a "repair" in settings that you may click on to restart Home Assistant. 

3. **Configure the Integration:**
    - Follow the documentation or configuration instructions specific to this component below.



## Configuration

After installation, you will need to configure the integration in Home Assistant. Before carrying out these steps it is recommended to 
create a guest account on the MSPA Link app to avoid using your main account credentials. Refer to the article here 
to create a guest account: [Creating a Guest Account in the MSPA Link App](MSPA_LINK.md).

To configure the MSPA integration in Home Assistant:

1. Go to **Settings** > **Devices & Services**.
2. Click on **Add Integration**.
3. Search for **mspa** and select it.
4. Enter the required information:
    - `email`: Your guest email for the MSPA account.
    - `password`: The MSPA account password for the guest user.
    - `region`: The integration will auto-detect your region based on your Home Assistant country setting. You can override this if needed:
      - **ROW (Rest of World/Europe)**: For European and other global regions (api.iot.the-mspa.com)
      - **US**: For United States and Canada (api.usiot.the-mspa.com)
      - **CH**: For China, Hong Kong, and Macau (api.mspa.mxchip.com.cn)

    ![Configuration dialog showing email, password, and region selection](img/config-dialog.png)
    
    > **Note on Multi-Region Support**: Multi-region support is **new and experimental**. While the ROW (Europe) region is well-tested, the US and CH regions have had limited testing. The region endpoints were identified from the [openHAB MSpa binding](https://github.com/weymann/openhab-addons/tree/main/bundles/org.openhab.binding.mspa). If you use the US or CH regions, please provide feedback on whether the integration works correctly in your region by opening an issue on GitHub.

5. Click **Submit** to complete the configuration.
6. If the registration is successful, you will see your device and some entities for monitoring and controlling it.
7. You can now add the entities to your dashboard or use them in automations.

   - **Example Entities:**
     - `switch.mspa_hot_tub_heater`: To turn the hot tub on or off.
     - `sensor.mspa_hot_tub_water_temperature`: To monitor the current temperature.
     - `sensor.mspa_hot_tub_heater_power`: To monitor the current power consumption.
     - `switch.mspa_hot_tub_bubbles`: To control the bubbles.
     - `switch.mspa_hot_tub_filter`: To control the filtration system.
     - `sensor.mspa_hot_tub_fault`: To monitor the current fault status.

## Bluetooth fallback and Wi-Fi recovery

Enable **Bluetooth fallback** under **Configure** to keep reading and controlling
the hot tub when Wi-Fi drops. Home Assistant needs a Bluetooth adapter or a
connectable ESPHome Bluetooth proxy within range. The integration uses the MSpa
cloud to import the paired device's Bluetooth Mesh keys, then uses the saved
keys to communicate locally during outages. It prefers Wi-Fi and switches back
automatically when Wi-Fi returns. The **Connection type** sensor shows the
active connection.

If the hot tub stays disconnected, **Reconnect Wi-Fi** can send the saved
network settings over Bluetooth. Enter the 2.4 GHz network name and password
during setup or under **Reconfigure** on an existing entry. Wi-Fi recovery
requires the owner's MSpa account and access to the MSpa cloud for a fresh
activation code. The button reports success when the hot tub is back online
over Wi-Fi. You can replace or remove the saved network under **Reconfigure**.

## Integration page

![MSpa integration page showing device and entities](img/integration-page.png)

## Device page

![MSpa device page showing controls and sensors](img/device-page.png)

## Enabling the Filter status Sensor

If your MSpa device supports filter status monitoring, a `Filter status` sensor will be available in Home Assistant after installing or upgrading this integration.  
By default, diagnostic sensors like the Filter state sensor are disabled in the entity registry. It should state in
the manual for your mspa whether your mspa supports filter status monitoring.

To enable it:

1. Go to **Settings** > **Devices & Services** > **Entities** in Home Assistant.
2. Search for `Filter status` under your MSpa device.
3. Click the `Filter status` sensor and enable it.

The Filter status sensor will show `OK` when the filter is clean, and `Dirty` if the filter needs to be changed (when the warning code is `A0`).

## Starting the heater

The spa will not heat without water moving through it, so **every heater-on goes
through the circulation pump first**:

1. start the pump
2. wait for the spa to confirm it
3. start the heater

This applies wherever the request comes from — switching the climate entity to
`heat`, the heater switch, the `mspa.set_heater` action, or the predictive
scheduler starting a session by itself. If the pump is already running, the heater
starts straight away.

If the pump will not start, **the heater is not commanded** and the request fails
with an error rather than leaving the spa trying to heat dry. The scheduler treats
that as a failed start and retries on its next poll.

The MSpa Link app behaves the same way, which is why it never lets you enable
heating on its own.

## Heating action (hvac_action)

The integration also provides `hvac_action` as part of the climate sensor that indicates the current heating state of the hot tub.
The climate entity will show the following states:
- `off`: The hot tub is turned off.
- `idle`: The hot tub is on but not actively heating. This would normally be the state when the water is at or above the desired temperature.
- `preheating`: The hot tub is warming up before entering full heating mode.
- `heating`: The hot tub is actively heating the water.

## Smart Adaptive Polling

The integration uses a 3-tier adaptive polling system to balance responsiveness against API load. Aa Home Assistant integration runs 24/7 — so polling is automatically reduced when nothing is happening.

| Tier | Interval | Trigger |
|------|----------|---------|
| **Idle** | 120 s | Nothing running (heater/filter/bubble/jet all off) and state stable for 10+ minutes |
| **Active** | 30 s | Any component is running (heater, filter, bubble, or jet) |
| **Rapid** | 1 s for 15 s | After sending a command from HA (to confirm the spa accepted it) |
| **External change** | 5 s for 15 s | When the spa's state changes unexpectedly (someone used the physical panel or MSpa Link app) |

**What this means in practice:**
- When the spa is idle overnight, the integration polls only once every 2 minutes — reducing API traffic by ~50% compared to a fixed 60s interval.
- When the spa is actively heating or filtering, polling is every 30 seconds so temperature updates and state changes are reflected quickly.
- When you toggle something from the HA dashboard, the integration polls every second for 15 seconds to confirm the command took effect (with one automatic retry if the spa doesn't respond).
- If someone presses a button on the spa's control panel, the integration detects the unexpected change on the next active/idle poll and temporarily speeds up to catch any follow-up changes (e.g. someone configuring multiple settings).

> **Note:** There is no way to receive push notifications from the MSpa cloud — all integrations must poll. This adaptive system minimises unnecessary traffic while keeping the UI responsive during active use.

---

## ⚠️ Experimental: Predictive Scheduling

> **These features are experimental.** The self-learning rate algorithm has not yet been validated across a full seasonal range of conditions. Estimates improve over time but should be treated as a guide rather than a precise prediction. The scheduling automation should not be your only safeguard — build in a time buffer (see [Heat Schedule Sensor](#heat-schedule-sensor)).
>
> Feedback on accuracy is very welcome — please open an issue with your model and observations.

This section covers two sensors and one control entity that work together:

| Entity | Type | Purpose |
|--------|------|---------|
| **Ready at** | Sensor | Estimated ready time — "10:34", "10:34 +1d", or "Ready". `ready_at` (ISO 8601 timestamp) and `minutes_remaining` available as attributes. |
| **Heat Schedule** | Sensor | Predicts when to start heating for a planned session |
| **Scheduled for** | Control (datetime) | Set when you want the spa ready |
| **Cancel Heat Schedule** | Button | Clears a pending schedule without touching the heater |

Each of the two sensors also has a **localised pair** that shows the same thing in your
own language and time format:

| Entity | Type | Purpose |
|--------|------|---------|
| **Ready at time** | Sensor (timestamp) | The same moment as **Ready at**, rendered in your profile's time format and timezone. Blank when the spa is ready or there is nothing to predict. |
| **Ready status** | Sensor (enum) | Which of `Ready` / `Heating` / `Scheduled` is in force, translated |
| **Heat schedule start** | Sensor (timestamp) | The planned start, in your own format. Blank when there is no start to show. |
| **Heat schedule status** | Sensor (enum) | `Not scheduled` / `Scheduled` / `Waiting to start` / `Start now` / `Heating` / `Ready`, translated |

**Which pair should I use?** If you want the compact one-line badge, keep **Ready at**
and **Heat Schedule** — they are unchanged. If you want the time in 12-hour clock, in
another timezone, or the words in your own language, use the localised pair.

The reason there are two of each is worth knowing, because it is not going away: Home
Assistant's time format is a *per-user* setting in the frontend, and an integration only
ever produces one state that every user sees. So a sensor that formats a time itself
cannot honour your preference even in principle — the preference does not exist on the
server. **Ready at** and **Heat Schedule** format their own text, which is why they are
fixed to a 24-hour clock and English. A timestamp sensor hands the job to Home Assistant
instead, and Home Assistant knows who is looking.

> **Deprecated:** **Ready at** and **Heat Schedule** keep their present behaviour and are
> safe to use, but new dashboards should prefer the localised pair. They will be removed
> in a future major release, with notice.

### Migrating

Nothing is urgent — the old sensors go on working until a major release removes them,
and you will get notice. But the replacements exist now, so a dashboard or automation
touched for any other reason is worth pointing at the new pair while you are in there.

| Instead of | Use | For |
|---|---|---|
| `sensor.mspa_ready_at` | `sensor.mspa_ready_at_time` | the time, in the viewer's own format |
| | `sensor.mspa_ready_status` | the words: `ready` / `heating` / `scheduled` |
| `sensor.mspa_heat_schedule` | `sensor.mspa_heat_schedule_start` | the start time, and every attribute below |
| | `sensor.mspa_heat_schedule_status` | `not_scheduled` / `scheduled` / `waiting` / `start_now` / `heating` / `ready` |

**Reading an attribute** — change the entity, nothing else. The names and values are
identical:

```jinja
{{ state_attr('sensor.mspa_heat_schedule',       'start_at') }}
{{ state_attr('sensor.mspa_heat_schedule_start', 'start_at') }}
```

**Showing the time on a dashboard** — point the card at the timestamp sensor and let
Home Assistant format it. Where the rendered form is too long, use its `compact`
attribute, which is the same short string the old sensor's state used.

**Matching on the state** — this is the one that bites. A status sensor's state is the
untranslated token, not the words you see:

```yaml
- condition: state
  entity: sensor.mspa_heat_schedule_status
  state: start_now          # not "Start now"
```

The old sensors matched on the displayed English (`Ready`, `Start now`, `Not scheduled`).
The new ones never will, because that text is translated per viewer — which is the whole
reason they exist. A condition written against the display text silently never fires.

**Both pairs are complete.** Every attribute the old sensors publish is published by
the replacements, under the same names with the same values — `ready_at`,
`ready_at_kind`, `minutes_remaining` and `direction` included, plus the nowcast
diagnostics that only the replacement carries.
The replacements own the implementation and the deprecated sensors read *them*, so the
two cannot drift apart while both exist.

**Somewhere the long form will not fit?** Both timestamp sensors also carry a `compact`
attribute holding the short form — `14:00`, or `14:00 +3d` when it lands on a later day.
It is formatted on the server, so unlike the state it is 24-hour and in *your* Home
Assistant's timezone for everyone; that is the trade, and it is why it is an attribute
rather than the state.

The case it exists for is a `picture-elements` overlay, where a timestamp state renders
as "11 September 2026 at 14:00" and runs off the side of the photo. A `state-label`
prints an `attribute:` raw, so this arrives exactly as written:

```yaml
- type: conditional
  conditions:
    - condition: state
      entity: sensor.mspa_ready_status
      state: [heating, scheduled]
  elements:
    - type: state-label
      entity: sensor.mspa_ready_at_time
      attribute: compact
      prefix: 'Ready '
```

Note the condition matches `heating`, not `Heating` — a status sensor's state is the
untranslated token, and the translated word is only what you see.

**How it fits together:** set **Scheduled for** to when you want to use the spa. The **Heat Schedule** sensor works backwards through the learned heating rates — corrected for any available weather data while waiting to start — to compute when heating must start, and the integration **starts the spa itself** when that moment arrives. The **Ready at** sensor then tracks the live estimate through to `Ready` and can be used on your dashboard to let you know how long you have to wait! The start time is re-evaluated continuously until it fires, so if the spa cools faster than expected, the start moves earlier rather than quietly missing your target.

Optionally configure a [weather entity](#optional-weather-entity) to make the pre-start estimate account for outdoor conditions.

> 📖 **[Heat Scheduler walkthrough](docs/heat_scheduler.md)** — worked examples showing exactly what both sensors display at each stage of a cold start, a cool-down-and-recover session, and a warm day where no heating is needed.

### First-time use — no learning data yet

On a brand-new installation the integration has no observed heating or cooling rates. Here is what happens:

**Heating estimates**: Some MSpa models report their own heating rate via the `device_heat_perhour` diagnostic value. The integration uses this as a cold-start seed, clamped to a physically plausible range of **0.5–2.0 °C/h**. On models that report a zero or missing value, no seed is available — the Ready at and Heat Schedule sensors will remain **unavailable** until the EMA has learned from at least one real heating run. On supported models, estimates are available from the very first heating cycle — not yet accurate but in the right ballpark.

**Cooling estimates**: There is no device-reported cooling rate. The cooling sensors (when the target is lower than the current temperature) remain **unavailable** until the integration has observed at least one passive cooling cycle.

**How quickly does it improve?** After 2–3 full heating runs the EMA has enough data to start outperforming the device seed. The temperature-segmented model (three independent EMA rates) fills in over the first few weeks of normal use. The prediction bias correction — which adjusts for systematic over- or under-estimation using the last 10 completed sessions — also needs a few sessions to calibrate. See [How the model learns](#how-the-model-learns) for the full detail.

**The device seed is replaced automatically** the first time the EMA produces a valid observation for the same temperature bucket. You do not need to do anything.

### How the model learns

**In short.** The integration learns how fast *your* spa heats, from the spa's own reported temperature, and uses that both to tell you when the water will be ready and to decide when to start heating to hit a scheduled time. The rate is not a single number: water heats more slowly as it approaches the set-point, so it is learned separately for the cold, middle and near-target stretches of a heat-up.

**Those learned rates are always a little out of date, mostly because of the weather.** The same spa that climbs at 1.3 °C/h on a mild afternoon will manage noticeably less on a cold, windy night, and the gap widens as the water gets hotter and loses heat faster to the air. A rate learned across the summer cannot describe today on its own, so two corrections sit on top of it: one applied *before* heating starts, from the outdoor temperature, and one applied *during* the heat-up, from how the spa is actually behaving today. Neither changes what has been learned — the stored rates go on improving slowly, across sessions.

It updates continuously from observed data and corrects for changing conditions — season, ambient temperature, cover on or off, water fill level — without any configuration required.

> **The live Ready at time does not use those learned rates.** Everything described in
> this section is how the integration predicts *before* a heat-up starts — which it has
> to do from learning, because at the moment it decides when to start there is nothing to
> measure. Once the spa is heating, the time you watch comes from the spa itself instead.
> See [Nowcasting the live Ready at time](#nowcasting-the-live-ready-at-time).

#### Online learning with exponential smoothing

Heating and cooling rates are sampled from actual temperature changes observed during operation:

- **Heating rate** — sampled while the climate entity is in `heating` action (full-heat mode).
- **Cooling rate** — sampled passively when the heater is off and the temperature is actually dropping.

**The first crossing after the heater engages is not learned from.** The spa reports temperature in 0.5 °C steps, so the reading at heater-on sits at an unknown position inside its step: the time to the first crossing measures that random position rather than any heating rate — about twice too fast on average, and arbitrarily fast if the water happened to start just below a boundary. That first crossing re-anchors instead, which puts the anchor exactly on a step boundary, and learning starts from the second.

**From there the measurement window widens rather than resetting.** Each sample runs from the first boundary reached in the current temperature band to wherever the water is now, so a sample late in a band may span several degrees and a couple of hours. Every crossing lands exactly on a boundary, so a wide span is no more biased than a narrow one and far less noisy — a few minutes of report-timing jitter matters much less over two hours than over one 30-minute step.

Each sample is fed into an **exponential moving average (EMA)** with smoothing factor **α = 0.25**:

```
new_rate = 0.25 × observed_rate + 0.75 × stored_rate
```

This gives recent observations 25% weight while retaining the history of previous sessions. After 4–5 sessions the estimate has settled to a representative value; it continues to adapt gradually as seasonal conditions change. Outliers — rates below 0.05 °C/h (sensor noise) or above 3.0 °C/h (e.g. adding water) — are rejected before they can distort the EMA.

The **Ready at** sensor shows as **unavailable** until at least one valid rate sample has been collected — ever, not in the current session — so on a spa that has heated before it is available immediately. On a brand-new installation with no device seed, the first learned sample arrives at the *second* 0.5 °C crossing of the first heat-up, since the first only sets the anchor.

#### Temperature-segmented rates

A spa does not heat at a constant rate across its full temperature range. Heat loss to the surroundings increases with water temperature, so the effective heating rate slows as the water warms. To model this non-linearity, the integration maintains **three independent EMA estimates** — one per temperature band:

| Bucket | Range | Typical behaviour |
|--------|-------|-------------------|
| Cold | < 30 °C | Fastest — minimal heat loss to surroundings |
| Mid | 30–37 °C | Moderate — increasing loss as water warms |
| Hot | ≥ 37 °C | Slowest — highest thermal loss, near set-point |

Each bucket is updated only by observations made in that temperature range. When estimating time-to-target, the remaining delta is split at the 30 °C and 37 °C boundaries; each segment is calculated at its own observed rate; the results are summed. This gives substantially more accurate estimates for long heating runs (e.g. 20 °C → 40 °C) compared to a single flat rate.

**Learning is bounded to 20–39 °C**, and the two ends are bounded for different reasons. Above 39 °C a spa set to 40 spends its slowest hour, and letting that into the hot bucket dragged the rate down for the whole stretch above 37; the rate there is extrapolated instead, which measurement says costs nothing — the final half degree runs at about 1.05× the degree below it. Below 20 °C there is simply nothing to learn from, since no recorded heat-up has started that cold, so a rate learned there would be a guess rather than an observation. A heat-up beginning below 20 °C still works: it is estimated by extrapolation and begins learning, and revising, from 20 °C.

Each bucket update is also **weighted by how much of the bucket it measured**. A sample covering half a degree of a seven-degree band moves that bucket far less than one covering five degrees, so an early, short measurement cannot swing a rate that a later, longer one will describe better.

#### In-session condition correction (session scalar)

Outdoor conditions — temperature, wind, whether the cover is on — can shift the effective heating rate by 20–40% between a cold winter morning and a warm summer afternoon. The model detects this within the first few minutes of a new heating session, from the spa's own behaviour and with no weather data required.

At the start of each session (heater engages with delta > 2 °C) the **session scalar** is reset to 1.0. As soon as the first bucket receives a live observation, the ratio of observed rate to stored base rate for that bucket is computed. This ratio is smoothed (weighted 40% new / 60% prior) and applied as a multiplier to any bucket that has not yet received direct observations in the current session.

The effect: today's ambient conditions are reflected across the entire estimate within the first few minutes of heating, before the spa has passed through all three temperature ranges.

This scalar governs the **scheduling** estimate — the Heat Schedule sensor, and the working rates the model plans from. The **Ready at** time you watch during a heat-up is produced separately, and is corrected by measuring completed stages rather than by this early sample; see [Revising the estimate as the heat-up runs](#revising-the-estimate-as-the-heat-up-runs).

#### Outdoor-temperature correction (weather model)

The session scalar can only react *once heating has already started*. For scheduling that is too late — the Heat Schedule sensor has to decide when to start heating before there is any observation of today's conditions. With an optional [weather entity](#optional-weather-entity) configured, the integration closes that gap by predicting the effect of the current outdoor temperature up front.

Each learned bucket rate is scaled by how far the current outdoor temperature sits from a learned seasonal baseline:

```
factor = clamp(1 + sensitivity × (ambient_now − ambient_baseline), 0.3, 1.5)
```

The sensitivity is **different for each temperature bucket**, which is the key to the model:

| Bucket | Sensitivity | Why |
|--------|-------------|-----|
| Cold (< 30 °C) | 0.00 /°C | Cold water loses little heat to the air — outdoor conditions barely matter |
| Mid (30–37 °C) | 0.02 /°C | Moderate — losses grow with the water-to-air gap |
| Hot (≥ 37 °C) | 0.06 /°C | Strongest — near set-point the water-to-air difference, and so the convective and evaporative loss, is greatest |

Heat loss scales with the temperature difference between the water and the air, so a cold night costs you far more in the final approach to set-point than it does while warming cold water. This matches the observed failure mode: on a cold night the cold and mid buckets track their learned rates closely while the hot bucket collapses, and a model using one flat correction either over-corrects the start or under-corrects the finish.

**The baseline is learned, not assumed.** A slow EMA (α = 0.05) of outdoor temperatures observed at session start builds up a picture of what "normal" looks like for your location and season, so the correction is relative to your own climate. Until enough samples accumulate it is seeded at 15 °C.

**Precedence.** Real observations always beat the model. For the bucket the water is actually in:

1. If that bucket has already been observed **this session**, use it verbatim — it reflects today's true conditions.
2. Otherwise, if the empirical session scalar is active, it wins.
3. Otherwise, apply the weather-model correction.

So the weather model does its work exactly where it is needed — the pre-start estimate — and steps aside as soon as live data exists.

**Without a weather entity** the factor is `1.0` and estimates fall back to the plain learned rates. Nothing needs to be disabled.

You can watch the correction in the `ambient_temp_deg_c`, `ambient_baseline_deg_c`, and `ambient_factor` attributes on the **Ambient learning** diagnostic sensor.

#### Optional weather entity

Configure one under **Settings → Devices & Services → MSpa → ⚙️ Configure → Weather entity**. Any entity in the `weather` domain works — Met.no (built in, no API key) is a good default; OpenWeatherMap and similar also work. The integration reads the entity's `temperature` and `wind_speed` attributes.

Configuring one enables two things:

- the **outdoor-temperature rate correction** described above, which improves the heating start time before any of today's data exists;
- **gentler decay on stored rates** — ≈ 0.6 %/day instead of ≈ 2 %/day, because that correction explains some of the seasonal variation directly, so stored rates stay useful for longer.

It is entirely optional. Everything degrades gracefully to the plain learned rates if no entity is set, or if the one you set becomes unavailable.

#### Revising the estimate as the heat-up runs

The corrections above all happen before or near the start. A long heat-up can run for
eleven hours, from a cold morning into a warm afternoon, so an estimate that commits at
the start and never looks again will be wrong for most of it.

The **Ready at** sensor is therefore driven by a private copy of the rate curve, taken
when the session opens and kept separate from the stored buckets. Nothing learned during
the session moves it, so rates learned today take effect on the next heat-up rather than
sliding the estimate you are currently watching.

That copy is revised at exactly three points:

| Revised at | What it measures |
|---|---|
| **30 °C** | how long 20–30 °C actually took, against how long it was predicted to take |
| **37 °C** | the same for 30–37 °C |
| **half a degree from target** | the rate achieved over the stretch immediately below it |

At each point the ratio of predicted to actual is applied to the whole remaining curve,
and the estimate is re-anchored to the current time. Arriving at 30 °C an hour early no
longer just banks that hour — everything still to come is re-priced by the same
proportion.

**Why only those three.** The time taken to reach a stage boundary is a fact. A
measurement taken part way through a stage is not comparable to that stage's rate, which
describes the whole traverse rather than any point along it — comparing them finds a
difference that is arithmetically real and physically meaningless, and an estimate
corrected that way wanders without getting closer.

**Why the stage just finished, rather than the session so far.** Both were measured. The
whole session scores marginally better on average, but it loses on exactly the runs this
exists for — the long ones, where the weather genuinely changed while the water heated.
The stage just finished is the closest thing to current conditions available.

Two guards apply. A stage is only used if what remains is comparable to what it measured,
so a heat-up starting just below 30 °C does not apply one degree of evidence to the nine
still ahead. And the curve is not allowed to drift indefinitely far from the rates the
session opened with.

Measured across five recorded heat-ups, this takes the average error over a whole session
from **62 to 43 minutes**, and the worst mid-session error from **192 minutes to 57**. The
finish itself was already accurate and is unchanged, landing within a few minutes.

#### Historical bias correction

Individual EMA samples carry noise, and the model can develop a systematic over- or under-prediction tendency. Each time a heating session completes, the ratio of actual to estimated duration is folded into the **prediction bias** scalar as an exponential moving average (α = 0.3), and the result is applied as a final multiplier:

```
final_prediction = segmented_estimate × prediction_bias
```

A bias above 1.0 means past predictions were too optimistic (actual heating took longer) and future estimates are stretched accordingly; below 1.0, estimates are compressed. The ratio is always measured against the *raw* segmented estimate, so the bias converges on the rate model's true error rather than chasing its own previous output.

Two deliberate constraints:

- **It changes only when a session completes.** The bias is persisted rather than recomputed, so a restart cannot alter it. An earlier implementation re-derived it from history on every load and could shift with no new data.
- **It is clamped to [0.9, 1.1].** The segmented rate model and the weather correction do the substantive work; the bias exists to absorb a small residual, and a tight clamp stops it double-correcting for something the rate model has already learned.

Runs with a temperature delta below 3 °C are ignored (too much variance to learn from), as are ratios outside [0.3, 3.0] — the signature of water being added mid-session.

#### Time-decay on stored rates

Bucket rates loaded from storage decay gradually toward the global flat EMA over time:

- **Without a weather entity**: ≈ 2% per day (floor: 40% weight). After two weeks of inactivity stored buckets carry about 75% of their original weight.
- **With a weather entity**: ≈ 0.6% per day — a gentler decay, because the outdoor-temperature correction already explains part of the ambient difference between sessions, so the stored rates stay useful for longer.

This prevents stale seasonal data — for example rates learned in summer — from permanently anchoring winter predictions.

### Nowcasting the live Ready at time

Everything above describes how the integration predicts **before** a heat-up starts. It
has to guess then, from what it has learned on previous runs, because at the moment it
decides when to switch on there is nothing yet to measure.

Once the spa is heating there is, and from that point **Ready at time stops guessing and
starts measuring**. It watches the water climbing in your tub, right now, and works out
when it will reach the setpoint from that — not from an average of how your spa behaved
last month.

#### Why that matters

A learned average describes a spa that no longer quite exists. Add water and it heats
more slowly; drain some and it heats faster; a cold night, a wet cover, a different fill
level all move it. The learned model takes several complete runs to notice, and in the
meantime it is confidently wrong.

On 15.10.2026 a tub filled to overflowing by rain was measurably going to be ready at
10:04 the following morning. The learned model said 02:00 — eight hours early, because
its parameters described a tub with several hundred litres less water in it. The nowcast
had it inside half an hour by late morning, twenty hours ahead of the event.

#### It gets better as the run goes on

This is the part worth understanding, because it is what makes the number trustworthy.

The water temperature reports in 0.5 °C steps. Each of those **crossings** is an exact
fact — a known temperature at a known time — and the gap between two of them is a
measured heating rate. Four crossings is the fewest that measure a rate rather than
noise, so that is where it starts.

It does not stop there. **Every further crossing is added to the measurement**, so the
window the rate is drawn from grows steadily through the heat-up: four crossings at the
start, a dozen by mid-morning, forty-odd by the end of a long climb. More evidence means
less noise, so the estimate tightens as the run proceeds — exactly when you most want it
to. On the 15.10 run it went from ±76 minutes at the first estimate to the correct minute
by the finish.

The shape of that is worth knowing: **early in a long heat-up the figure is a good
ballpark, and it becomes genuinely precise as the spa gets close.** A twenty-hour
estimate is not a to-the-minute promise and is not presented as one.

#### How it works

1. The crossings so far give a **measured rate** — recomputed every time the water
   crosses another half degree.
2. One carried constant turns that rate into a **curve**: the height of the heater's
   asymptote above the outside air. It is a property of heater power and insulation, it
   survives a refill untouched, and it is refined once per completed run. A 20 % error in
   it costs about eleven minutes near the target.
3. The curve is **walked forward hour by hour through the temperature forecast**, so a
   run spanning dawn or a cold night is priced against the weather it will actually meet
   rather than the weather outside now.

#### What you will see

**It holds the opening estimate for the first part of a run.** The temperature probe sits
in the pump housing and reads heated water before the tub has mixed, so the first
crossings after the heater engages run too fast to trust — mildly if circulation was
already running, dramatically if the spa has been standing. Until there is a measurement
worth showing, Ready at time displays the figure the scheduler committed to, and the
`nowcast_settled` attribute reads `false`. On a spa with the circulation pump already
running this is about four crossings; on one starting cold and still it waits until
successive windows agree the water has mixed.

**It refreshes when the estimate moves, not on a timer.** The time shown is always a real
estimate, to the minute — never rounded into buckets. What is controlled is how often it
is redrawn: only once the estimate has moved by more than a few per cent of the time
remaining. That is roughly a quarter of an hour early in a long run and a couple of
minutes near the end, so the display is quiet when the answer is vague and responsive
when it is sharp. Over a 24-hour heat-up that is about nine changes rather than forty.

**Without a weather entity it cannot run.** The nowcast needs the outdoor temperature to
know how fast the spa is losing heat. With none configured, Ready at time falls back to
the learned model and reports `regime: fallback`.

### Sensor attributes

The **Ready at time** sensor publishes the answer and, alongside it, everything the answer
was built from. The user-facing attributes are at the top; the nowcast's working is below.

| Attribute | Description |
|---|---|
| `direction` | `heating`, `cooling`, or `at_target` |
| `minutes_remaining` | Integer minutes until target (null when ready or unavailable) |
| `color` | `green` (ready), `red` (heating), `light-blue` (cooling) — for Mushroom card |
| `ready_at` | **ISO 8601 UTC timestamp of the time shown in the state** — the scheduled ready time while a schedule is pending, the live estimate once heating. `null` only when the state is `Ready` or unknown. Use this if you need a machine-readable timestamp rather than the state's display string. |
| `ready_at_kind` | What `ready_at` means: `sched` (the time you asked for), `eta` (live prediction), `ready`, or `none` |
| `compact` | The same moment as `"14:00"` or `"14:00 +3d"`, for somewhere a rendered timestamp will not fit |
| `regime` | Which of four produced the time: `nowcast`, `opening`, `scheduled`, `fallback` |
| `current_temperature` | Current water temperature |
| `target_temperature` | Current set-point |
| `circulating` | Whether the probe is reading tub water rather than the pump housing |
| `temperature_basis` | What the reading describes, in words |
| `ambient_temp_deg_c` | Current outdoor temperature from the weather entity (`null` if not configured) |
| `integration_version` | The build actually running, including a hot-deploy commit |

The nowcast's working, all of it measured during this heat-up except the lift:

| Attribute | Description |
|---|---|
| `nowcast_settled` | Whether the water has mixed. `false` means the time shown is held, not measured |
| `nowcast_premixed` | Whether circulation was already running when the heater engaged |
| `nowcast_crossings` | How many 0.5 °C boundaries this run has recorded |
| `nowcast_boundaries` | How many of them the rate is currently measured over — this grows through the run |
| `nowcast_rate_c_per_h` | Measured rate over that window |
| `nowcast_window_span_c` | How far the water actually moved across that window |
| `nowcast_window_hours` | How long it took |
| `nowcast_air_c` | Time-weighted outdoor temperature over the window |
| `nowcast_gap_c` | How far the water sits above the air at the window's midpoint |
| `nowcast_tau_h` | Time constant implied by that rate, in hours. Tracks the water level |
| `nowcast_a_c_per_h` | Heater against the water, derived as `lift / tau` |
| `nowcast_lift_c` | The one carried constant, `A × tau`. Survives a refill untouched |
| `nowcast_lift_samples` | How many completed runs have contributed to it |
| `nowcast_asymptote_c` | Temperature this heater could hold against this air, given forever |
| `nowcast_forecast_held` | `true` if the run outlasts the forecast and its last hour was carried on |

You can inspect these in **Developer Tools → States** to see how the algorithm is performing.

### Getting a timestamp instead of the display string

The state is a short display string (`10:34`, `10:34 +1d`, `Ready`) so it reads
well on a dashboard. For automations and templates use the `ready_at` attribute,
which is a full ISO 8601 UTC timestamp:

```jinja
{{ state_attr('sensor.mspa_ready_at', 'ready_at') | as_datetime | as_local }}
```

It is populated whenever the state shows a time — including while a schedule is
pending and the spa is still cooling toward a lower maintenance setpoint, which
is the usual overnight case. `ready_at_kind` tells you whether that timestamp is
the schedule you set (`sched`) or the integration's live prediction (`eta`).

The **Heat Schedule** sensor exposes the same shape: `target_time` and `start_at`
are both ISO 8601 UTC, so the computed start of a session is directly usable as a
trigger. **Heat schedule start** publishes the identical set, so anything reading
these can move to it now and be unaffected when the deprecated sensor is removed.

### Availability

The **Ready at** sensor shows `Ready` when at target and becomes `unavailable` only when no rate data exists yet.

**Notify when the spa reaches its target:**
```yaml
trigger:
  - platform: state
    entity_id: sensor.mspa_ready_at
    to: "Ready"
actions:
  - action: notify.mobile_app_your_phone
    data:
      message: "The spa has reached its target temperature!"
```

> **Note on accuracy**: Estimates improve over time as the EMA accumulates more samples. Accuracy is affected by ambient temperature, water fill level, and whether the lid is on. The integration automatically tracks prediction accuracy — grep for `PREDICTION_RESULT` in the Home Assistant log to see estimated vs actual times for each heating session.

### Cancelling a schedule

Press **Cancel Heat Schedule** on the device page. **Scheduled for** returns to
`unknown`, **Heat Schedule** returns to `Not scheduled`, and the heater is left
exactly as it is — cancelling a plan for later says nothing about whether the spa
should be heating now.

The button is momentary, so there is no state to leave in the wrong position, and it
only appears available while a schedule actually exists. It is automatable in the
usual way:

```yaml
action: button.press
target:
  entity_id: button.mspa_cancel_heat_schedule
```

Useful when you have heated the spa manually and no longer want the original
session to fire. The integration deliberately does *not* cancel by itself when you
heat manually — it cannot tell "I have had my soak, forget tonight" from "I warmed
it briefly, still want 18:00" — so the decision stays yours.

> Earlier versions had no way to withdraw a schedule: Home Assistant offers no
> gesture for clearing a datetime, and editing the date to a day in the past
> cleared it but switched the heater on as it went. Both are fixed — a target more
> than an hour old is now abandoned rather than acted on.

### Dashboard card examples

Replace `mspa_oslouvc` with your own entity name prefix.

**Tile card** — no extra dependencies. Uses a conditional stack to show a clean message when ready, hiding the redundant state label:

```yaml
type: vertical-stack
cards:
  - type: conditional
    conditions:
      - condition: state
        entity: sensor.mspa_oslouvc_ready_at
        state_not: Ready
    card:
      type: tile
      entity: sensor.mspa_oslouvc_ready_at
      name: Spa ready at
      grid_options:
        columns: full
      vertical: false
  - type: conditional
    conditions:
      - condition: state
        entity: sensor.mspa_oslouvc_ready_at
        state: Ready
    card:
      type: tile
      entity: sensor.mspa_oslouvc_ready_at
      name: Your spa is ready!
      color: light-green
      hide_state: true
      grid_options:
        columns: full
      vertical: false
```

**Mushroom Template Card** — requires [Mushroom](https://github.com/piitaya/lovelace-mushroom) (available via HACS). Shows a context-aware primary message, suppresses the secondary when ready, and uses the `color` attribute for icon colour:

```yaml
type: custom:mushroom-template-card
entity: sensor.mspa_oslouvc_ready_at
primary: |-
  {% set mins = state_attr(config.entity, 'minutes_remaining') | int(-1) %}
  {%- if mins <= 5 -%}
    Your spa is ready!
  {%- else -%}
    Spa ready at
  {%- endif %}
secondary: |-
  {% if states(config.entity) != 'Ready' %}
    {{ states(config.entity) }}
  {% endif %}
icon: mdi:hot-tub
color: >-
  {% set d = state_attr(config.entity, 'direction') %}
  {% set mins = state_attr(config.entity, 'minutes_remaining') | int(-1) %}
  {% if mins <= 5 %}
    green
  {% elif d == 'heating' %}
    red
  {% elif d == 'cooling' %}
    blue
  {% else %}
    green
  {% endif %}
grid_options:
  columns: full
  rows: 1
```

![example card](img/spa_ready_card.png)


## Knowing when the spa goes offline

Every entity here becomes `unavailable` when the spa stops answering, which is the one
state an automation cannot usefully trigger on — it looks the same as a restart, a reload,
or Home Assistant starting up.

`binary_sensor.mspa_connectivity` exists for that. It is the only entity that stays
available when the spa is not, so it can be the trigger:

```yaml
automation:
  - alias: MSpa has gone offline
    trigger:
      - platform: state
        entity_id: binary_sensor.mspa_connectivity
        to: "off"
    action:
      - service: notify.mobile_app_phone
        data:
          message: >-
            MSpa offline since
            {{ state_attr('binary_sensor.mspa_connectivity', 'last_seen') }}
```

| Attribute | Meaning |
|---|---|
| `last_seen` | ISO 8601 UTC time the spa last answered. Survives a restart. |
| `offline_minutes` | How long it has been silent. `null` if never seen. |
| `grace_minutes` | The configured window. |

Brief gaps are not outages, so the sensor waits before reporting one: a broadband blip or
a single missed cloud poll clears in well under a minute. The default window is 10 minutes,
set under **⚙️ Configure → Call the spa offline after**. The state is `unknown`, not `off`,
until the spa has been seen at least once, so a fresh install with wrong credentials does
not look like an outage.

## Ready at Sensor

The **Ready at** sensor gives a single, human-readable answer to "is the spa ready, and if not, when?".

| State | Meaning |
|-------|---------|
| `Ready` | The spa is at the temperature that currently matters (see below) |
| `HH:MM` | Estimated ready time today |
| `HH:MM +Nd` | Estimated ready time with a day offset (e.g. `+1d` = tomorrow) |
| `unavailable` | No rate data yet, or nothing is heating and the spa is not at target |

### Why it still says `Ready` after you turn the thermostat down

Once the spa reaches temperature, `Ready` **stays** showing even if you then lower the thermostat well below the current water temperature. This is deliberate: after a soak you typically drop the setpoint to save energy, and the water stays hot for hours — so if you fancy a late-night second dip, the sensor should tell you the tub is ready *now*, not that it is busy cooling.

`Ready` is released when there is genuinely something to wait for:

- **the water cools more than 3 °C** below the warmest point it reached — the tub is no longer dip-warm, whatever the thermostat is set to. This is what stops `Ready` outliving the heat: drop the setpoint to 20 °C with the water at 40 °C and the sensor keeps saying `Ready` for the first couple of hours, then withdraws it, rather than still claiming the tub is usable two days later at 24 °C.
- the setpoint moves more than 2 °C **above** the water (a real heating session — the sensor switches to a live ETA),
- a scheduled session's ready time passes, a schedule triggers,
- or you set a new schedule.

One side effect worth knowing if you sit and experiment with the thermostat: with the water above the setpoint, the sensor reads `Ready` if the spa recently reached its setpoint, and `unknown` if it has not — the same water temperature can show either, depending on that history. It looks inconsistent in isolation, but the `Ready` behaviour is the useful one and it is kept on purpose.

### Which target is it talking about?

The sensor identifies its **context** before estimating anything — this matters because a pending schedule may target a different temperature than the thermostat is currently set to.

| Context | When | Shows |
|---------|------|-------|
| **Schedule pending** | A future schedule is set but has not fired yet | The scheduled ready time — or `Ready` if the water is already at the scheduled temperature |
| **Scheduled heating** | The schedule has fired and the spa is heating | A live estimate to the **scheduled** temperature, measured from actual progress rather than the original plan |
| **Free** | No schedule set | An estimate to the current thermostat set-point, or `Ready` when at target |

Live estimates are anchored on the last 0.5 °C crossing — a known temperature at a known
time — rather than re-derived from the current reading on every poll, so the displayed time
holds steady between crossings and moves only when there is genuinely new information. If
the next crossing is overdue the estimate is pushed out, so a heat-up that stalls does not
leave a finish time standing still. See
[Nowcasting the live Ready at time](#nowcasting-the-live-ready-at-time).

### Attributes

| Attribute | Description |
|-----------|-------------|
| `direction` | `heating`, `cooling`, or `at_target` |
| `minutes_remaining` | Integer countdown (null when ready or unavailable) |
| `color` | `green` (ready/at_target), `red` (heating), `light-blue` (cooling) |
| `ready_at` | ISO 8601 timestamp of the estimated ready time (null when ready or unavailable) |

**Ready at time** carries considerably more — the window, rate and parameters the estimate
was measured from. See [Sensor attributes](#sensor-attributes).

## Heat Schedule Sensor

The **Heat Schedule** sensor tells you when to start heating the spa for your next planned session. Set the **Ready at** datetime entity on the device to when you want the spa ready, and the sensor works out the heating start time automatically — for both heating up and cooling down.

### Configuration

The integration creates a **Scheduled for** datetime entity directly on the device — no external helper needed. It appears under **Configuration** in the device panel.

- Set it to when you want the spa to be ready.
- In the integration options (**Settings → Devices & Services → MSpa → ⚙️ Configure**), set **Schedule: Target Temperature** — the temperature to reach by the target time (default 40 °C).

Update the **Scheduled for** entity whenever you plan a session. The Heat Schedule sensor recalculates automatically.

### Dashboard card

A simple tile card works well for setting the schedule from a dashboard:

```yaml
type: tile
entity: datetime.mspa_scheduled_for
name: Hot tub ready at
icon: mdi:calendar-clock
```

Replace `datetime.mspa_scheduled_for` with your actual entity ID. Clicking the tile opens a popup datetime picker.

> **For custom cards**: the **Ready at** sensor exposes a `color` attribute (`red` for heating, `light-blue` for cooling, `green` for ready) that can drive icon colour or card styling in a Mushroom Template Card or similar. See the [Ready at Sensor](#ready-at-sensor) section for an example.

### States

| State | Meaning |
|-------|---------|
| `Not scheduled` | No target time set, or the set time has passed |
| `Scheduled +Nd` | A schedule exists but is beyond the lookahead horizon — too far out to compute a start time |
| `Ready` | The spa is at the scheduled temperature — same definition the Ready at sensor uses |
| `Heating` | The schedule has fired and the spa is working toward the target |
| `Start at HH:MM` | Conditioning will start at this time today |
| `Start at HH:MM +Nd` | Conditioning will start in N days at this time |
| `Start now` | The start moment has arrived but the heater has not been commanded yet — normally invisible |

> **`Not scheduled` means you have not set one.** Beyond the lookahead horizon (default 5 days, configurable in the integration options) the sensor shows `Scheduled +14d` instead — it will not project a start time that far ahead, because the water temperature and the learned rates will both have moved by then, but it does confirm the schedule exists. That keeps the two states meaningfully different: if you plan sessions weeks in advance, `Not scheduled` genuinely tells you the calendar entry is missing.

> **The two sensors agree by construction.** `Ready` here is not a separate rule — the Heat Schedule sensor asks the Ready at sensor's own readiness function. Earlier versions applied an independent "within 1 °C" shortcut here, which could declare the spa ready up to an hour before the Ready at sensor agreed. Both entities now flip to `Ready` at the same moment.

Once the schedule has fired the sensor holds a steady `Heating` rather than flickering between `Start now` and `Start at HH:MM` as the water temperature oscillates during thermostat cycling. The normal progression is therefore `Start at HH:MM` → `Heating` → `Ready` → `Not scheduled`; `Start now` appears only if the start command failed to reach the spa, and clears on the next successful poll.

The sensor works in both directions: if the spa needs to heat up it uses the learned bucket heating rates; if it needs to cool down it uses the learned cooling rate.

### Keep the circulation pump running for accurate scheduling

**This is the single most important thing you can do for scheduling accuracy.**

The spa reports water temperature in **0.5 °C steps** — that is the whole resolution available. So the true temperature is known exactly only at the moment the reading *changes*; in between, the water is somewhere inside a 0.5 °C band.

One step of the thermometer is worth a whole band of heating: **27–44 minutes** depending on how fast the spa heats in that range. If the planned start were recomputed from the reading alone, each step down would shove it earlier in a lump that size — and a step landing shortly before the planned start would make the plan one that should *already* have begun, with no way to start in the past. The session would then start late by up to a band.

The integration avoids that by tracking where the water sits *inside* its band, extrapolating from the crossing that entered it at the learned cooling rate. The planned start then ramps smoothly instead of lurching, and there is no lump left to be caught out by. It is clamped to one band, which is a deduction rather than a safety margin: the reading has not changed, so the next threshold cannot have been crossed. That also makes the estimate continuous — a full band of drift lands exactly on the anchor the next crossing will set.

Averaged over a dwell this gives nothing away: it runs half a band warm just after a crossing and half a band cold just before the next, and the reported reading is the mean of the two.

**But it only works while the circulation pump is running**, because only then is the probe measuring tub water at all (see below). With the pump off the integration falls back to the reported reading — the original lumpy behaviour — because there is no sound trajectory to extrapolate.

So:

- **Leave the circulation pump running** if you use scheduling. This is the recommended configuration.
- **If you prefer to leave the spa fully idle**, drive the pump off the `start_at` attribute (see the automation below). The integration will not do this for you — it never starts hardware on your behalf to take a measurement.
- **Build in margin** if the exact ready time is critical. Some residual error always remains.
- Expect any remaining miss to be *larger* close to the target, because heating is slowest there and a band therefore takes longer.
- Don't read a late finish as a broken prediction. Compare the `start_at` attribute with when heating actually began.

#### Starting the pump ahead of the schedule

`start_at` is a live timestamp, so there is no need to guess. Trigger the pump from it:

```yaml
alias: "MSpa – Circulate before the scheduled start"
description: "Give the probe time to read tub water before the plan has to be right."
mode: single
variables:
  # How far ahead to start circulating. Only has to exceed the time for tub water to
  # reach the probe, which is a few minutes — the rest is margin.
  lead_minutes: 60
triggers:
  - trigger: template
    value_template: >
      {% set s = state_attr('sensor.mspa_heat_schedule', 'start_at') %}
      {{ s is not none
         and now() >= (s | as_datetime) - timedelta(minutes=lead_minutes) }}
conditions:
  - condition: state
    entity_id: switch.mspa_filter
    state: "off"
actions:
  - action: switch.turn_on
    target:
      entity_id: switch.mspa_filter
```

**Why this is safe in the direction it matters.** While the pump is off the reading comes from the cold housing water, so the plan over-states the work and `start_at` is the *earliest* the schedule could fire. Any lead time therefore lands before the real start. Once circulation begins the reading corrects upward, `start_at` moves **later**, and the correction has arrived before it mattered.

**Use the one-sided comparison shown.** `now() >= start_at - lead` stays true once reached, so the automation cannot miss its window. A two-sided window (`... and now() <= start_at`) can be skipped entirely if `start_at` jumps past it.

Note `start_at` is `null` beyond the lookahead horizon, which is why the template checks for `none` first. Turning the pump back off afterwards is your call — it is needed during heating anyway, so the natural point is once **Ready at** reports `Ready`.

Entity ids above are shown unprefixed; yours carry your device name, as in `switch.mspa_hot_tub_filter`. Check them in **Developer tools → States**.

### The temperature probe is in the pump, not the tub

The probe sits in the **external pump housing**. While the circulation pump runs, tub water passes over it and the reading is the tub temperature. With the pump off it is measuring a small, separate, stagnant volume of water, which loses heat faster than the insulated tub — so it reads **at or below** the real tub temperature, by an amount that depends on how long it has been standing and on the weather.

This is why the reading can jump the moment circulation starts: the water did not heat, the probe started measuring different water.

The bias runs in the harmless direction. A reading that is too cold asks for more heating than is needed, so the schedule starts early and finishes early rather than late. But **the tub temperature is genuinely unknown while the pump is off, and no modelling recovers it** — housings differ between spa models, so there is no offset to calibrate. The integration therefore reports the condition instead of correcting it:

| Attribute | Meaning |
|-----------|---------|
| `circulating` | `true` when the circulation pump is running, so the reading is tub water |
| `temperature_basis` | `tub water`, or `stagnant water in the external pump housing` |

Both appear on **Ready at** and **Heat Schedule**. Use them to gate anything that needs a trustworthy temperature:

```jinja
{{ state_attr('sensor.mspa_ready_at', 'circulating') }}
```

The sensors deliberately stay **available** when the pump is off, rather than going `unavailable`. The estimate is still useful and still errs safe, and dropping the state would break history and any automation reading it. Treat the value as a lower bound, not as wrong.

> **An external floating thermometer would solve this properly**, and support for configuring one is on the roadmap. It would remove the stagnant-water problem, and with finer resolution than 0.5 °C it would also remove most of the quantization miss described above.

### The displayed start holds steady on purpose

The start time is recomputed on every poll, and two things move it: the temperature steps above, and a smaller drift as the outdoor temperature rescales the whole estimate. The second grows with how far off the start is — on 2026-08-12 a 1.5 °C outdoor rise moved a nine-hour-out estimate by 28 minutes, and a temperature step reversed it two minutes later.

So the **state** does not follow every recomputation. A change of reading is shown at once; drift alone has to exceed 10 minutes (bringing the start forward) or 60 minutes (pushing it back) before the display moves. Within **45 minutes of starting** the displayed time is always live, so it is exact when it is close enough to act on. In the measured cool-down this cut the displayed value from 31 changes to 12, and from 5 direction reversals to 1.

The `start_at` **attribute is always the live plan**, so automations act on the real time. It can therefore differ from the displayed `Start at HH:MM` while the start is still hours away — that is deliberate, not a bug.

The same attributes are published by **Heat schedule start**, whose *state* is the held time and whose `start_at` is the live one. Because the two converge within 45 minutes of starting, an automation with a lead time shorter than that can trigger on either.

### Attributes

| Attribute | Description |
|-----------|-------------|
| `target_time` | ISO 8601 timestamp of the planned ready time |
| `start_at` | ISO 8601 timestamp when heating should begin — always live, so it can differ from the displayed state while the start is far off |
| `target_temperature` | The configured target temperature (°C) |
| `circulating` | Whether the pump was running when the plan was made — see below |
| `temperature_basis` | What the water reading describes: `tub water` or the pump housing |

All of these also appear on **Heat schedule start**, which adds `compact` (the short
`19:00 +1d` form, for places a rendered timestamp will not fit).

### No automation required

The integration starts the session itself. When the computed start time arrives it sets the target temperature and turns the heater on — you do not need an automation to watch for `Start now` and act on it.

If you want to be told when things happen, trigger a notification off the sensor states instead: `sensor.mspa_heat_schedule` going to `Heating` means conditioning has begun, and `sensor.mspa_ready_at` going to `Ready` means the spa is up to temperature (see [Availability](#availability) for that example).

> **How the timing is calculated**: a temperature-segmented model — three independent EMA rates (one per temperature band), the weather-model correction for current outdoor conditions, an in-session scalar from the first live observation, and a historical bias correction over the last 10 sessions. See [How the model learns](#how-the-model-learns).

### Syncing the schedule from a calendar (optional)

If you use a Home Assistant calendar to track spa sessions, you can set **Scheduled for** automatically from the next calendar event. This automation sets the ready time a fixed margin *before* the event starts, so the spa is up to temperature by the time you arrive.

```yaml
alias: "MSpa – Sync schedule from calendar"
description: ""
mode: single
variables:
  # Ready this long before the event starts. Adjust to taste.
  margin_hours: 1
triggers:
  - trigger: state
    entity_id: calendar.your_calendar
  - trigger: homeassistant
    event: start
conditions:
  - condition: template
    value_template: >
      {% set start = state_attr('calendar.your_calendar', 'start_time') %}
      {{ start is not none
         and as_local(as_datetime(start)) > now() + timedelta(hours=margin_hours) }}
actions:
  - action: datetime.set_value
    target:
      entity_id: datetime.mspa_scheduled_for
    data:
      datetime: >
        {{ (as_local(as_datetime(state_attr('calendar.your_calendar', 'start_time')))
            - timedelta(hours=margin_hours)).strftime('%Y-%m-%d %H:%M:%S') }}
```

Replace `calendar.your_calendar` and `datetime.mspa_scheduled_for` with your actual entity IDs.

> **Why the margin is small**: the integration already works backwards from the learned heating rates to pick the start time, and keeps re-evaluating it until it fires — so the margin here is only insurance against a bad prediction, not the mechanism that gets the spa warm. Start at an hour while the model is still learning, and reduce it once you see the predictions landing accurately.
>
> **The condition guards against a past target**: it only sets the schedule if the event is at least `margin_hours` away, since a ready time in the past would be rejected. If your events are often closer than that, lower the margin.
>
> **Timezone note**: `as_local()` is required around `as_datetime()`. Home Assistant calendar integrations return start times as timezone-naive strings; without it the comparison against `now()` (always timezone-aware) raises a template error.
>
> **Cancelling your last planned session**: deleting a calendar event normally just rolls the sync on to the next one. But if you delete the only remaining event, the calendar reports no start time, the condition above is false, and **Scheduled for** keeps its previous value — so the spa would still heat for a session that is no longer planned. Add an `else` branch that presses **Cancel Heat Schedule**:
>
> ```yaml
>   - conditions: []          # no upcoming event
>     sequence:
>       - action: button.press
>         target:
>           entity_id: button.mspa_cancel_heat_schedule
> ```

---

## Power and Energy Monitoring

The integration provides comprehensive power and energy monitoring for your hot tub, including individual component sensors and total power/energy tracking that can be added directly to Home Assistant's Energy dashboard.

### Power Sensors

The integration provides the following power sensors that report real-time power consumption in watts:

- **Pump Power**: Reports pump power consumption (default: 60W when running)
- **Bubble Power**: Reports bubble blower power consumption (default: 900W when running)
- **Heater Power**: Reports heater power consumption based on heating state:
  - Preheat mode: 1500W (default)
  - Heating mode: 2000W (default)
  - Idle/off: 0W
- **Total Power**: Automatically calculates the sum of all active components and provides a breakdown in the sensor attributes

### Energy Sensor (Energy Dashboard Compatible)

The integration includes a **Total Energy** sensor that:
- Tracks cumulative energy consumption in kWh
- Uses the **Energy** device class for direct compatibility with Home Assistant's Energy dashboard
- Persists across Home Assistant restarts
- Calculates energy using trapezoidal integration for accuracy
- Can be added to the Energy dashboard under individual devices

To add the energy sensor to your Energy dashboard:
1. Go to **Settings** > **Dashboards** > **Energy**
2. Click **Add Consumption** under "Individual Devices"
3. Select your `Total Energy` sensor from the MSpa device
4. Click **Save**

### Calibrating Power Consumption Values

The default power consumption values are based on typical MSpa specifications, but actual power usage may vary by model and region. You can calibrate these values to match your specific hot tub:

1. **Find your MSpa specifications**: Check your hot tub's manual or specification plate for the actual power ratings of:
   - Filter pump (typically 40-80W)
   - Bubble blower (typically 800-1000W)
   - Heater during preheat (typically 1200-1500W)
   - Heater during normal heating (typically 1800-2200W)

2. **Adjust the values**:
   - Go to **Settings** > **Devices & Services** > **MSpa**
   - Click the **⚙️ cog wheel button** (Configure) on your MSpa integration
   - Enter the power consumption values for your specific model:
     - **Pump Power** (default: 60W)
     - **Bubble Power** (default: 900W)
     - **Heater Power (Preheat)** (default: 1500W)
     - **Heater Power (Heat)** (default: 2000W)
   - Click **Submit**
   
   ![Power consumption calibration dialog](img/power-calibration.png)

3. **Fine-tune based on experience**: If you have a way to measure actual power consumption (e.g., smart plug with power monitoring), you can further refine these values based on real-world measurements.

**Note**: The MSpa Comfort C-BE061 specifications show:
- Filter pump: 60W
- Bubble blower: 900W
- Heater: 1500W (preheat) / 2000W (heating)

These are used as defaults, but your model may differ.

## Temperature Unit Control

The MSpa hardware defaults to Fahrenheit when powered on, which can be inconvenient for users with Celsius-based systems. The integration provides automatic temperature unit management through configuration options.

### Display vs Device Temperature Units

**Display**: The integration always displays temperatures in your Home Assistant unit system (Settings → System → General). Home Assistant handles the conversion automatically.

**Device**: The MSpa device's physical display unit can be managed in two ways:
1. **Manual control**: Change the unit directly on the MSpa device or in the MSpa Link app
2. **Automatic management**: Enable the "Track temperature unit" option (see below) to automatically set the device to match your HA system on power-up

### Configuration Options

These options are available in **Settings** > **Devices & Services** > **MSpa** > **⚙️ Configure**:

#### 1. Track Temperature Unit (Optional)
When enabled, the integration will automatically set the MSpa device's temperature unit to match your Home Assistant unit system whenever the device powers on:
- HA uses Metric (Celsius) → MSpa device set to Celsius
- HA uses Imperial (Fahrenheit) → MSpa device set to Fahrenheit

This eliminates the annoyance of the MSpa resetting to Fahrenheit after power outages.

**Note**: This only affects the MSpa device's physical display. The integration always displays in your HA system unit regardless of this setting.

#### 2. Restore Previous States After Power Outage (Optional)
When enabled, the integration will attempt to detect power cycles and restore device states (see State Restoration section below).

#### 3. Keep the Filter Running When Switching UVC (Optional)
On some UVC models, switching UVC on or off while the heater is off also stops the filter pump. The spa does this itself, not Home Assistant. Turning the pump off and on often can cause an F1 fault.

When enabled, a UVC command also sends filter-on in the same command, so the pump keeps running. It is only sent when the filter is already on, so it never starts a stopped pump. It is on by default; a spa that behaves oddly with the combined command can simply be switched back off.

It is not sent while the spa's heater switch is on: the spa keeps the pump running itself then, so the command stays a single instruction.

This only covers commands sent from Home Assistant. Switching UVC — or the heater — at the spa's own control panel bypasses the integration entirely, so the pump will stop there just as it always did.

#### 4. Keep the Filter Running When the Heater Is Switched Off (Optional)
Switching the heater off does not stop the pump straight away. The spa runs a post-heat purge and stops the pump when it ends — measured at 43 and 46 seconds on an OSLO (firmware 141-410), both times at the instant the Heat State sensor reached 0. Starting the pump again *after* that holds.

Carrying filter-on inside the heater-off command was tried and measured not to work: the purge takes the pump down regardless of what that command asserted. So with this enabled the integration waits until it actually sees the pump stop, and then starts it again. The pump is briefly off in between — the poll runs at 5 s while it is watching, so typically a few seconds rather than the 30 s a normal poll would take to notice.

It waits for the stop to be *seen* rather than firing on a timer, so nothing is sent on a spa that never stops its pump, and nothing is sent into a shutdown that is still running. The watch gives up after 3 minutes.

Nothing is sent if the pump was already off when the heater was switched off (there is nothing to keep running), if you switch the pump off yourself in the meantime, if the heater comes back on (the spa holds the pump up for its own heater), or if the spa reports a fault.

This is the one place the integration starts a pump that is not running, which it otherwise never does — frequent restarts are what brings on an F1. What makes it acceptable is that it only ever puts back a pump that *was* running and that the spa stopped: one restart per heater-off, the same thing you would do by hand.

It is on by default, and turning it off leaves the spa's own behaviour alone. It is separate from the UVC option because these are separate behaviours, with separate mechanisms. Neither applies to a heater *start*, which always sends its own pump command first and waits for the spa to confirm it — heating without flow can be refused outright, so that one is never folded into a single payload.

Only the heater being switched off from Home Assistant is covered; the spa's own control panel bypasses the integration.

#### Controls While the Spa Reports a Fault
A fault is cleared at the spa's control box, not remotely, and the spa will not run through one — not from Home Assistant and not from the MSpa Link app. So while the Fault sensor reads anything other than OK, the controls that command the spa report **unavailable**: the switches, the thermostat and the bubble level. The Fault sensor and the other sensors keep reporting, and the schedule settings stay editable, so a heat-up can be set up for after the filter has been cleaned.

Home Assistant treats availability as advisory, so an explicit service call from a script or automation is still delivered — and still refused, with the reason, by the command path itself.

For the same reason, neither keep-the-filter-running behaviour acts while a fault stands: switching anything on during a fault is refused outright, and starting a pump into an F1 flow fault is what raises F1 in the first place. A faulting spa is shut down with the bare command.

### State Restoration After Power Outage

The MSpa hardware resets to default values (Fahrenheit, 40°C target temperature, all features off) when power cycled. The integration can attempt to automatically restore your previous settings:

1. Go to **Settings** > **Devices & Services** > **MSpa**
2. Click the **⚙️ cog wheel button** (Configure)
3. Enable **"Restore previous states after power outage"**
4. Click **Submit**

When enabled, the integration will attempt to:
- Detect when the MSpa powers off and on (using multiple detection methods)
- Save the current state before power loss
- Automatically restore the following when power returns:
  - Target temperature
  - Heater state
  - Filter state
  - Ozone state
  - UVC state

**Notes**: 
- Power cycle detection uses multiple methods but may not catch every scenario (e.g., very brief power interruptions)
- Check the Home Assistant logs for power cycle detection confirmations
- This option works independently of "Track temperature unit". You can enable one, both, or neither based on your preferences.

## Upgrading to v3.0.0 (Multi-Device Support)

Version 3.0.0 introduces multi-device support. When upgrading from an earlier version:

1. **Upload the new version** and restart Home Assistant.
2. **Automatic migration** — your existing device and entities will be migrated automatically. No manual action is needed in most cases.
3. **To add a second hot tub** — go to **Settings** > **Devices & Services** > **Add Integration** > **MSpa**. Enter the same account credentials, and the config flow will show only devices that are not yet configured.

### Troubleshooting Migration Issues

If you experience any of the following after upgrading:
- Duplicate entities (old and new)
- Missing entities or entities stuck as "unavailable"
- Device showing without entities

**Resolution**: Remove the MSpa integration and re-add it. Your device will be rediscovered automatically and entities will be recreated cleanly.

## Thermostat popup

![Climate entity thermostat control popup](img/thermostat-popup.png)

## Example dashboard using mushroom cards:

![Dashboard example with mushroom cards showing hot tub controls](img/dashboard-example.png)

## Limitations

- **Multi-Region Support**: The ROW (Europe) region is well-tested. US and CH regions are experimental — see the [CHANGELOG](CHANGELOG.md) for details.
- It is not currently possible to determine which features your specific MSpa hot tub supports. If you find that some features, such as jet or ozone, do not work, it may be due to the specific model of your hot tub. You can disable the relevant entities in the Home Assistant UI.
- The safety lock feature is not available in this integration. You can still operate the safety lock through the MSpa Link app.


## Troubleshooting

- Make sure you are running the latest version of HACS.
- Check the Home Assistant logs for any errors if the component does not load.
- Ensure that you have created and are using a guest account for Home Assistant with its own email and password in the MSpa Link app.
- If upgrading from a version before 3.0.0 and entities are not working correctly, remove and re-add the integration (see [Upgrading to v3.0.0](#upgrading-to-v300-multi-device-support)).


## Developer Demo Mode

A built-in demo mode lets you add virtual spa devices without any physical hardware or cloud account. This is useful for testing the integration, developing dashboards, or exercising multi-device behaviour.

### How to activate

1. Go to **Settings** > **Devices & Services** > **Add Integration** > **MSpa**.
2. Enter the following credentials:
   - **Email**: `demo@mspa.test`
   - **Password**: anything (it is ignored)
   - **Region**: any
3. Three virtual devices are available to add one at a time:

| Device alias | Series | Model |
|---|---|---|
| DemoSpa Frame | FRAME | F-TU062W |
| DemoSpa Oslo | OSLOUVC | F-OS063WAP |
| DemoSpa Alpine | ALPINE | F-AL052D |

Repeat the "Add Integration" flow to add additional demo devices (already-configured ones are filtered out automatically).

### Behaviour

- **No network calls are made** — authentication, device list, status polling and commands are all handled locally.
- **Status polls** return realistic mock data. The water temperature drifts toward the target each poll so the climate entity looks alive.
- **Commands work** — toggling heater/filter/bubble, adjusting the target temperature etc. update the mock state immediately and are reflected on the next poll.
- The mock data intentionally includes some legacy diagnostic keys so that pass-through diagnostic sensor behaviour can be verified.

### Removing demo devices

Delete each demo entry the same way as a real one: **Settings** > **Devices & Services** > **MSpa** > three-dot menu > **Delete**.


## Support

For issues or feature requests, please open an issue in this repository.

<!-- Badge definitions -->
[hacs-badge]: https://img.shields.io/badge/HACS-Default-blue.svg
[hacs-url]: https://github.com/DTekNO/mspa-homeassistant
[hacs-validation-badge]: https://github.com/DTekNO/mspa-homeassistant/actions/workflows/validate.yaml/badge.svg
[hacs-validation-url]: https://github.com/DTekNO/mspa-homeassistant/actions/workflows/validate.yaml
[maintenance-badge]: https://img.shields.io/maintenance/yes/2026.svg
[release-badge]: https://img.shields.io/github/release/DTekNO/mspa-homeassistant.svg
[release-url]: https://github.com/DTekNO/mspa-homeassistant/releases
[downloads-badge]: https://img.shields.io/github/downloads/DTekNO/mspa-homeassistant/total
[downloads-latest]: https://img.shields.io/github/downloads/DTekNO/mspa-homeassistant/latest/total
