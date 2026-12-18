"""Sensor platform for MSpa integration."""
import logging
from datetime import datetime, timezone, timedelta
from homeassistant.components.sensor import SensorStateClass, SensorDeviceClass
from homeassistant.helpers.entity import EntityCategory
from homeassistant.const import UnitOfPower, UnitOfEnergy
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    DEFAULT_PUMP_POWER,
    DEFAULT_BUBBLE_POWER,
    DEFAULT_HEATER_POWER_PREHEAT,
    DEFAULT_HEATER_POWER_HEAT,
    CONF_SCHEDULE_LOOKAHEAD_DAYS,
    DEFAULT_SCHEDULE_LOOKAHEAD_DAYS,
)
from .connection import BLUETOOTH, WIFI
from .entity import MSpaSensorEntity, MSpaBinarySensorEntity
from .predictor import (
    HEAT_BUCKET_T1,
    HEAT_BUCKET_T2,
    HeatPredictor,
    ambient_rate_factor,
)

_LOGGER = logging.getLogger(__name__)

SENSOR_TYPES = {
    "water_temperature": ["Water Temperature", "°C", SensorStateClass.MEASUREMENT, SensorDeviceClass.TEMPERATURE]
}

# Keys in coordinator._last_data that are handled by dedicated structured sensors.
# Everything else becomes a MSpaDiagnosticSensor automatically, using the payload
# key name verbatim — new/changed keys appear as new entities.
# NOTE: device_heat_perhour is intentionally NOT listed here — it still produces a
# diagnostic sensor AND is used by the temperature-reach sensors as fallback.
_STRUCTURED_KEYS = frozenset({
    "water_temperature", "target_temperature",
    "heater", "filter", "bubble", "jet", "ozone", "uvc",
    "bubble_level", "fault", "connection_type",
})

# Keys whose values are numeric measurements (affects SensorStateClass).
MEASUREMENT_KEYS = frozenset({
    "temperature_unit",
    "filter_current",
    "heat_state",
    "heat_time",
    "filter_life",
    "device_heat_perhour",
})


def _r(value, digits: int):
    """Round where there is something to round. A standard error is legitimately
    absent when there are too few observations to have one."""
    return None if value is None else round(float(value), digits)


def _get_option_int(config_entry, key: str, default: int) -> int:
    """Get a non-negative integer option from a config entry."""
    opts = getattr(config_entry, "options", {}) or {}
    val = opts.get(key, default)
    try:
        ival = int(val)
        if ival < 0:
            raise ValueError
        return ival
    except (TypeError, ValueError):
        return default


def _calculate_total_power(coordinator, config_entry) -> float:
    """Calculate total power consumption in watts from all active components."""
    total_power = 0
    data = coordinator._last_data

    pump_power = _get_option_int(config_entry, "pump_power", DEFAULT_PUMP_POWER)
    bubble_power = _get_option_int(config_entry, "bubble_power", DEFAULT_BUBBLE_POWER)
    heater_preheat_power = _get_option_int(config_entry, "heater_power_preheat", DEFAULT_HEATER_POWER_PREHEAT)
    heater_heat_power = _get_option_int(config_entry, "heater_power_heat", DEFAULT_HEATER_POWER_HEAT)

    if data.get("filter") == "on":
        total_power += pump_power
    if data.get("bubble") == "on":
        total_power += bubble_power
    if data.get("heater") == "on":
        heat_state = data.get("heat_state")
        if heat_state == 2:
            total_power += heater_preheat_power
        elif heat_state == 3:
            total_power += heater_heat_power

    return total_power

async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        MSpaSensor(coordinator, key)
        for key in SENSOR_TYPES
    ]

    async_add_entities([*entities, MSpaConnectionSensor(coordinator)])
    async_add_entities([MSpaFaultSensor(coordinator)], update_before_add=True)
    async_add_entities([MSpaAmbientLearningSensor(coordinator)], update_before_add=True)
    async_add_entities([MSpaFilterSensor(coordinator)], update_before_add=True)
    async_add_entities([MSpaHeaterTimerBinarySensor(coordinator)], update_before_add=True)
    async_add_entities([MSpaHeaterTimerTimeSensor(coordinator)], update_before_add=True)
    # Pass the config entry so the power sensors can read per-device options
    async_add_entities([MSpaHeaterPowerSensor(coordinator, entry)], update_before_add=True)
    async_add_entities([MSpaTotalPowerSensor(coordinator, entry)], update_before_add=True)
    # Energy sensors for Energy dashboard
    async_add_entities([MSpaTotalEnergySensor(coordinator, entry)], update_before_add=True)

    # Dynamically create diagnostic sensors for every key that came back in the
    # first status poll, using the payload key name directly.  This means firmware
    # renames (e.g. wifivertion → wifi_version) are followed automatically without
    # any code changes — new keys appear, removed keys disappear.
    diagnostic_sensors = [
        MSpaDiagnosticSensor(coordinator, key, key.replace("_", " ").title())
        for key in sorted(coordinator._last_data.keys())
        if key not in _STRUCTURED_KEYS
    ]

    # Firmware version: combines wifi_version + mcu_version from the device list
    # (matches the format shown in the MSpa app, e.g. "141-3A1").
    if getattr(coordinator, "wifi_version", None) or getattr(coordinator, "mcu_version", None):
        diagnostic_sensors.append(MSpaFirmwareVersionSensor(coordinator))

    async_add_entities(diagnostic_sensors)

    # Temperature-reach sensors are registered for every spa.
    # They show as unavailable until a reliable rate is established
    # (computed EMA for heating/cooling, or device_heat_perhour as fallback for heating).
    # The two text sensors, plus the localised companions that mirror them.  The
    # companions hold a reference rather than re-deriving, so they are constructed
    # from the same instances that get added.
    #
    # Order matters, mildly: the readiness sensor's ETA slew advances in its own
    # native_value, and entities in one batch are written in the order given, so
    # listing it first means the companions read a position established this update
    # rather than the previous one.  Being wrong about that costs at most one slew
    # step, which is capped at a minute — worth getting right, not worth locking.
    # The two owners first, then the entities that read them. Order matters for one
    # of them: MSpaReadyAtTimeSensor.native_value is the only caller allowed to
    # advance the ETA slew, so it must be written before anything that reads it.
    ready_time = MSpaReadyAtTimeSensor(coordinator)
    sched_start = MSpaHeatScheduleStartSensor(coordinator, entry)
    async_add_entities([
        ready_time,
        sched_start,
        MSpaReadyStatusSensor(coordinator, ready_time),
        MSpaHeatScheduleStatusSensor(coordinator, sched_start),
        MSpaReadinessSensor(coordinator, ready_time),
        MSpaHeatScheduleSensor(coordinator, sched_start),
    ])

    # Device detail sensor — exposes extended info from /api/device/detail/ as attributes
    if getattr(coordinator, "device_detail", None):
        async_add_entities([MSpaDeviceDetailSensor(coordinator)])


class MSpaSensor(MSpaSensorEntity):
    def __init__(self, coordinator, key):
        super().__init__(coordinator)

        if not key in SENSOR_TYPES:
            _LOGGER.error("Unknown sensor key: %s", key)
            return
        self._key = key
        self._attr_name = SENSOR_TYPES[key][0]
        self._attr_native_unit_of_measurement = SENSOR_TYPES[key][1]
        self._attr_unique_id = f"mspa_{key}_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_state_class = SENSOR_TYPES[key][2]
        self._attr_device_class = SENSOR_TYPES[key][3]
        self._attr_device_info = self.device_info
        # Water temperature is redundant with climate entity - make it diagnostic and disabled by default
        if key == "water_temperature":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            self._attr_entity_registry_enabled_default = False

    @property
    def entity_picture(self):
        """The spa's photo, for a picture card showing the temperature over it.

        The second of only two entities to carry one — climate is the other. It has to
        be `entity_picture` rather than an attribute of our own naming, because that is
        the key the picture cards read; the cost is that Home Assistant renders it in
        preference to the icon, so this row of the device panel shows the photo. That is
        an easy trade here: the entity is diagnostic and disabled by default, so the row
        is only present for someone who went looking for it.

        Guarded on the key so that a future addition to SENSOR_TYPES does not silently
        inherit a photograph of a hot tub.
        """
        if self._key != "water_temperature":
            return None
        return getattr(self.coordinator, "product_pic_url", None)

    @property
    def native_value(self):
        return self.coordinator._last_data.get(self._key)

class MSpaConnectionSensor(MSpaSensorEntity):
    """Show the connection that delivered the spa's live status."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_object_id = "mspa_connection_type"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_name = "Connection type"
        self._attr_options = [WIFI, BLUETOOTH]
        self._attr_unique_id = f"mspa_connection_type_{coordinator.device_id}"

    @property
    def native_value(self):
        return self.coordinator._last_data.get("connection_type")

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


class MSpaDiagnosticSensor(MSpaSensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, key, name):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info

        self.coordinator = coordinator
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"mspa_{key}_{getattr(coordinator, 'device_id', 'unknown')}"
        if key in MEASUREMENT_KEYS:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def state(self):
        return self.coordinator._last_data.get(self._key)


class MSpaFirmwareVersionSensor(MSpaDiagnosticSensor):
    """Combined firmware version, matching the MSpa app format (e.g. '141-3A1')."""

    def __init__(self, coordinator):
        super().__init__(coordinator, "__firmware_version__", "Firmware Version")
        self._attr_unique_id = f"mspa_firmware_version_{getattr(coordinator, 'device_id', 'unknown')}"

    @property
    def state(self):
        wifi = getattr(self.coordinator, "wifi_version", None) or ""
        mcu = getattr(self.coordinator, "mcu_version", None) or ""
        # Strip the 'mcu-' prefix MSpa uses internally (app shows e.g. '141-3A1', not '141-mcu-3A1')
        if mcu.startswith("mcu-"):
            mcu = mcu[4:]
        if wifi and mcu:
            return f"{wifi}-{mcu}"
        return wifi or mcu or None

def _effective_heat_rate(coordinator) -> float | None:
    """Return the best available heating rate in °C/h.

    Preference order:
    1. coordinator.computed_heat_rate  — learned from observed temperature rise
       (updated by coordinator on every poll via EMA with outlier rejection)
    2. device_heat_perhour payload key  — device-reported estimate (some models only)

    Returns None when neither source has a usable value yet.
    """
    # Prefer the learned rate — it adapts to real-world conditions
    computed = getattr(coordinator, "computed_heat_rate", None)
    if computed is not None and computed > 0:
        return computed

    # Fall back to device-reported rate (1/10 °C per hour).
    # Clamped to 0.5–2.0 °C/h — physically plausible range for MSpa units.
    # Only used as a cold-start seed until the EMA has real observations.
    raw = coordinator._last_data.get("device_heat_perhour", 0)
    try:
        raw = int(raw)
    except (TypeError, ValueError):
        return None
    if raw > 0:
        return max(0.5, min(2.0, raw / 10.0))

    return None


def _effective_cool_rate(coordinator) -> float | None:
    """Return the best available passive cooling rate in °C/h (positive).

    Only uses the computed EMA — there is no device-reported cooling rate fallback.
    Returns None until enough cooling samples have been gathered.
    """
    computed = getattr(coordinator, "computed_cool_rate", None)
    if computed is not None and computed > 0:
        return computed
    return None


# Temperature thresholds separating the three heating-rate buckets (°C).
# Bucket 0: T < _HEAT_BUCKET_T1  — cold, minimal thermal losses, fastest heating
# Bucket 1: _HEAT_BUCKET_T1 ≤ T < _HEAT_BUCKET_T2
# Bucket 2: T ≥ _HEAT_BUCKET_T2  — near setpoint, highest losses, slowest heating
_HEAT_BUCKET_T1 = HEAT_BUCKET_T1
_HEAT_BUCKET_T2 = HEAT_BUCKET_T2


def _heat_bucket_rate(coordinator, temp: float) -> float | None:
    """Best learned rate (°C/h) at a water temperature — see predictor.HeatPredictor."""
    return HeatPredictor.from_coordinator(coordinator).bucket_rate(temp)


def _segmented_heating_minutes(from_temp: float, to_temp: float, coordinator) -> float | None:
    """Heating time (minutes) between two temperatures — see predictor.HeatPredictor.

    Single implementation, shared with the coordinator's trigger. These used to be
    two separate copies that had drifted apart; see predictor.py.
    """
    # Through the coordinator, not straight to a HeatPredictor, so that the selected
    # model applies here too. This is the sensor half of the single seam that lets Ready
    # at and the Heat schedule switch models without changing entity id or meaning.
    #
    # Priced with the weather expected across the rest of the run where there is a
    # forecast. Note what this does *not* reach: a session in flight under the bucket
    # model is answered from the frozen plan rather than from here, so its ambient stays
    # the one assumed when the session opened. That freezing is deliberate — it is what
    # stops the ETA chasing every sample — but it does mean the live forecast only helps
    # the paths that recompute, which are free heating and the physical model.
    live = coordinator.live_ambient_for(from_temp, to_temp)
    return coordinator.heating_minutes(
        from_temp, to_temp, ambient=(live[0] if live else None))


def _live_eta(coordinator, target_temp, now_utc):
    """The live finish time and the regime that produced it.

    Three regimes, in order, and the order is the whole design.

    `nowcast` — the run's own last four 0.5 °C crossings, projected through the forecast.
    It owns the answer whenever it can give one, because it is the only one of the three
    measuring *this* water: on 08.10.2026 the learned model read 22:55 for a tub that was
    measurably going to make 18:50, not because the physics was wrong but because its
    parameters described 260 litres that were no longer there.

    `opening` — the held estimate, for the stretch before the window is a measurement.
    This is the scheduler's own committed finish where there is one, which is what makes
    the handover seamless: the number on screen when heating starts is the number the
    schedule was planned on, not a second opinion about it.

    `fallback` — the learned model. Reached when the nowcast cannot answer at all, which
    in practice means no outdoor temperature: the nowcast needs a gap, and without a
    weather entity there is none to compute. A blank Ready at is a broken dashboard, so
    the buckets carry it.

    Deliberately not a vote or a blend. Each regime answers alone, and the attribute says
    which did.
    """
    eta = coordinator.nowcast_finish(target_temp)
    if eta is not None:
        return eta, "nowcast"
    held = coordinator.thermal_hold_finish(target_temp)
    if held is not None:
        return held, "opening"
    return _anchor_eta_utc(coordinator, target_temp, now_utc), "fallback"


def _anchor_eta_utc(coordinator, target_temp: float, now_utc) -> "datetime | None":
    """Return the anchor-based UTC ETA to reach target_temp when heating, or None.

    Uses the last confirmed temperature anchor (set whenever water_temp or
    target_temp changes), so the ETA is stable between API readings.

    If no temperature update arrives within the expected time for 0.5°C of
    heating plus a 2-minute margin, the anchor is stale and the ETA is pushed
    forward proportionally to communicate slower-than-predicted heating.
    """
    # Before anything anchor-based. While the run has measured nothing the estimate is
    # held — at the finish the scheduler committed to, when it fired — so this must not
    # depend on the anchor at all. On 17.09.2026 the anchor was still the 13:40 cooling
    # crossing for the first poll after firing, because `heating_since` follows
    # heat_state and the device took five seconds to report it, and the estimate showed
    # 11:30 from 63 minutes of cooling counted as heating. See thermal_hold_finish.
    _hold = getattr(coordinator, "thermal_hold_finish", None)
    held = _hold(target_temp) if callable(_hold) else None
    if held is not None:
        _LOGGER.debug("ready_at anchor: holding the opening estimate at %s",
                      held.isoformat())
        return held

    anc_time = coordinator.temp_anchor_time
    anc_temp = coordinator.temp_anchor_temp

    # Measure from whichever is later: the anchor, or the moment heating began.
    #
    # The anchor marks when the temperature last *changed*.  During a cool-down that
    # is a cooling transition, so counting elapsed time from it treats minutes of
    # cooling as if they were heating progress and reports a finish far too early —
    # up to a full step of it.  Once a crossing occurs while heating the anchor
    # becomes the later of the two and takes over again, which restores the reason it
    # exists: an ETA that is stable between readings rather than drifting with the
    # clock.
    #
    # With this, at the instant the heater starts, Ready at and the Heat Schedule
    # both reduce to `now + heating_minutes(current → target)` and agree by
    # construction.
    heating_since = getattr(coordinator, "heating_since", None)
    if anc_time is not None and heating_since is not None and heating_since > anc_time:
        anc_time = heating_since

    if anc_time is None or anc_temp is None or target_temp is None:
        _LOGGER.debug("ready_at anchor: missing data (anc_time=%s anc_temp=%s target=%.1f) → None",
                      anc_time, anc_temp, target_temp or 0)
        return None

    # The shadow curve owns the displayed estimate whenever a session is running. It is
    # held between revisions rather than recomputed, so this returns a timestamp rather
    # than a span from the anchor — and it returns here, before the settle guard below,
    # which is why that guard no longer has any part in the live ETA.
    #
    # The settle guard predates the boundary-only replan and was written for a plan that
    # recomputed at every 0.5 °C crossing. That needed protecting from itself early on:
    # a recompute from a partial span is badly wrong, because a bucket rate is the chord
    # of a full traverse, and the opening crossings measure position within the 0.5 °C
    # band rather than heating. Holding the opening estimate until 90 minutes and 1.5 °C
    # had passed was the cheapest way to keep those samples out of the display.
    #
    # ShadowPlan.crossing revises only where a band completes and once with half a degree
    # to go, and at a band edge the elapsed time is fact rather than an estimate — so
    # there is no longer a partial span for a settle to guard against. What remains of
    # the guard is used in two narrower places, and only those: nulling
    # `progress_deviation` until a deviation means something, which is unaffected by any
    # of this, and the fallback below for a session whose plan was cancelled.
    #
    # Freezing the rates is the part that still carries the original measurement.
    # Recomputing with rates that move as they are learned was the shipped behaviour and
    # was worse than either alternative — 21 min mean against 10 for holding, over the
    # four recorded sessions in analysis/settle_time.py.
    # Both the frozen plan and its shadow revisions are bucket machinery: they exist
    # because a bucket rate is weeks old and needs holding steady, then correcting at the
    # few points a full traverse has been measured. The physical model re-derives from
    # the current water and outdoor temperatures every poll, so freezing it would hold it
    # back and revising it would revise towards what it already says. Skipped wholesale
    # rather than adapted, and the anchor bookkeeping below is kept because that part is
    # about when the reading was taken, not about which model reads it.
    if coordinator.uses_frozen_plan:
        shadow = coordinator.shadow_eta()
        if shadow is not None:
            return shadow

    # No shadow curve: the session's plan was cancelled, most often because the setpoint
    # moved. Here the settle guard is still doing its original job, because this path
    # does recompute from the anchor.
    plan = coordinator.session_plan() if coordinator.uses_frozen_plan else None
    if plan is not None and not coordinator.session_settled(anc_temp, now_utc):
        opening = coordinator.session_opening_eta()
        if opening is not None:
            return opening
    if plan is not None:
        mins = plan.heating_minutes(anc_temp, target_temp)
    else:
        mins = _segmented_heating_minutes(anc_temp, target_temp, coordinator)
    if mins is None:
        _LOGGER.debug("ready_at anchor: no rate for %.1f→%.1f → None", anc_temp, target_temp)
        return None
    if mins == 0.0:
        _LOGGER.debug("ready_at anchor: already at target (%.1f→%.1f)", anc_temp, target_temp)
        return anc_time

    eta_utc = anc_time + timedelta(minutes=mins)
    elapsed_mins = (now_utc - anc_time).total_seconds() / 60.0

    # Staleness: if no temp update for longer than expected 0.5°C step + 2-min margin,
    # push ETA forward proportionally to communicate slower-than-predicted heating.
    step_mins = _segmented_heating_minutes(anc_temp, min(anc_temp + 0.5, target_temp), coordinator) or 1.0
    if elapsed_mins > step_mins + 2.0:
        overrun = elapsed_mins - step_mins
        eta_utc = anc_time + timedelta(minutes=mins + overrun)
        _LOGGER.debug(
            "ready_at anchor: stale (elapsed=%.1fmin > step=%.1fmin+2) overrun=%.1fmin → eta=%s",
            elapsed_mins, step_mins, overrun, eta_utc.isoformat(),
        )
    else:
        _LOGGER.debug(
            "ready_at anchor: anc=%.1f°C target=%.1f°C total=%.1fmin elapsed=%.1fmin → eta=%s",
            anc_temp, target_temp, mins, elapsed_mins, eta_utc.isoformat(),
        )

    return eta_utc


def _relevant_target(coordinator) -> "float | None":
    """The temperature target currently driving the Ready at display.

    The schedule temperature when a schedule is pending or has triggered,
    otherwise the thermostat setpoint — mirroring _compute_ready_at's contexts.
    """
    now_utc = datetime.now(timezone.utc)
    sra = _sra_utc(coordinator)
    if coordinator._schedule_triggered or (sra is not None and sra > now_utc):
        st = coordinator.schedule_target_temp
        if st is not None:
            return float(st)
    try:
        target = float(coordinator._last_data.get("target_temperature") or 0)
    except (TypeError, ValueError):
        return None
    return target or None


def _segmented_effective_rate(coordinator, from_temp, to_temp) -> "float | None":
    """Effective heating rate (°C/h) over a span, as the estimator prices it.

    Integrates the per-bucket rates with all corrections (fresh-bucket /
    session scalar / ambient factor) and the prediction bias — i.e. the rate
    that is actually in effect for the current estimate, unlike the flat EMA.
    """
    if from_temp is None or to_temp is None or to_temp <= from_temp:
        return None
    return HeatPredictor.from_coordinator(coordinator).effective_rate(from_temp, to_temp)


def _spa_direction(coordinator) -> str | None:
    """Return 'heating', 'cooling', 'at_target', or None if data is unavailable."""
    data = coordinator._last_data
    try:
        water_temp = float(data.get("water_temperature"))
        target_temp = float(data.get("target_temperature"))
    except (TypeError, ValueError):
        return None
    if target_temp > water_temp:
        return "heating"
    if target_temp < water_temp:
        return "cooling"
    return "at_target"


# How far above the setpoint the water may sit and still count as "the spa got there".
#
# Thermostat overshoot is a fraction of a degree, so anything within this is the spa
# having heated to its target and drifted past it. More than this means the setpoint was
# moved down onto water that was already warm — the spa never reached the target it was
# asked for, and calling that Ready claims something that did not happen.
#
# The same 2 °C separates cycling from a real session in the coordinator, for the mirror
# case of a setpoint raised above the water.
_READY_OVERSHOOT_MAX = 2.0        # °C


def _overshoot(coordinator) -> "float | None":
    """How far the water sits above the setpoint, or None if either is unknown."""
    data = coordinator._last_data
    try:
        return float(data.get("water_temperature")) - float(data.get("target_temperature"))
    except (TypeError, ValueError):
        return None


def _round_or_none(value, digits: int = 1):
    """Round where there is something to round. Readings are legitimately absent."""
    return None if value is None else round(float(value), digits)


# Sentinel: distinguishes "state never yet reported" from None (no data).
_UNSET = object()

# How far the estimate must move before the display is refreshed, in minutes.
#
# **Not a rounding, and not a slew.** The time shown is always a real estimate the model
# produced, to the minute, unquantised. What this controls is only *when* the display is
# refreshed from it.
#
# The reason is that a crossing-by-crossing display re-renders on noise. The window
# measures real band-to-band variation — sun, wind, mixing — which it averages but does
# not eliminate, so the estimate jitters by a few minutes about a slowly moving truth.
# Re-rendering on every one of those spends the reader's attention on nothing.
#
# The threshold tapers with the time remaining, because the uncertainty does: the
# window's noise is a fraction of the climb still to come, so it is worth tens of minutes
# twenty hours out and a couple of minutes at the end. A fixed threshold is therefore
# wrong at one end or the other — loose enough to be quiet early is loose enough to stop
# converging late.
#
# Replayed end to end over the 15-16.10 run, counting what was actually on screen:
#
#     fixed 10 min            10 updates   mean 17 min   last 3 h: 5 min   final 10:05
#     fixed  5 min            21 updates   mean 17 min   last 3 h: 2 min   final 10:04
#     3% of remaining, 2-15    8 updates   mean 17 min   last 3 h: 2 min   final 10:04
#
# The taper is strictly better than either: fewer updates than the loose fixed threshold
# and a tighter endgame than the strict one, because it spends its refreshes where they
# change the answer. Water reached target at 10:04.
#
# What this replaces: a rounding ladder that quantised to 30/15/5 minutes by distance,
# with hysteresis on the bucket. Both are gone. They were answering a question that was
# not asked — the display does not need coarser numbers, it needs fewer changes — and the
# quantiser made it worse, turning an eleven-minute move into a visible hour by flicking
# across a half-hour boundary.
_ETA_REFRESH_FRACTION = 0.03
_ETA_REFRESH_MIN = 2.0
_ETA_REFRESH_MAX = 15.0

# Displayed schedule start (Heat Schedule sensor).  Same lesson, applied to the
# other sensor: hold the shown start steady against drift that carries no
# information.  See MSpaHeatScheduleSensor._slew_start for why cause rather than
# size does the separating.
_START_DRIFT_EARLIER_MIN = 10     # drift bringing the start forward
_START_DRIFT_LATER_MIN = 60       # drift pushing it back — see _slew_start
_START_TRACK_WITHIN_MIN = 45      # this close to starting, always show the live value


def _fmt_local(dt_utc: "datetime") -> str:
    """Format a UTC datetime as a local-time string, e.g. '14:30' or '14:30 +1d'."""
    local = dt_utc.astimezone()
    days  = (local.date() - datetime.now().date()).days
    return f"{local.strftime('%H:%M')}{f' +{days}d' if days > 0 else ''}"


def _sra_utc(coordinator) -> "datetime | None":
    """Return scheduled_ready_at as a UTC-aware datetime, or None."""
    sra = coordinator.scheduled_ready_at
    if sra is None:
        return None
    return sra.astimezone(timezone.utc) if sra.tzinfo else sra.replace(tzinfo=timezone.utc)


def _compute_ready_at(coordinator) -> "tuple[str, datetime | None, str | None]":
    """Return the Ready at state as (kind, dt, regime).

    kind is one of:
      'ready' — the spa is at the temperature that matters (dt is None)
      'none'  — no meaningful display (dt is None)
      'sched' — dt is the scheduled ready time; shown verbatim.  It moves only
                when the user moves the schedule, so it is never slewed.
      'eta'   — dt is the live estimate.  `regime` names which of the three
                produced it; see _live_eta.

    Context determines which target drives the display:

      SCHEDULE context (sra_future, not triggered):
        - If spa is within 1°C of sched_temp  → ready (already there)
        - Otherwise                            → scheduled time
        near_target/latch are thermostat-relative and irrelevant here —
        the schedule may target a higher temperature than the current setpoint.

      SCHEDULED HEATING (triggered):
        - Anchor-based ETA to sched_temp (real-time, ignores original plan)

      FREE context (no schedule, not triggered):
        - latched OR at_target OR (near_target within 2 °C) → ready
        - direction=cooling                    → none (no ETA for cooling)
        - direction=heating AND heater on      → anchor ETA to thermostat
        - otherwise                            → none
    """
    now_utc    = datetime.now(timezone.utc)
    latched    = coordinator.ready_latched
    near       = coordinator.near_target
    direction  = _spa_direction(coordinator)
    triggered  = coordinator._schedule_triggered
    sra        = _sra_utc(coordinator)
    sra_future = sra is not None and sra > now_utc
    heater_on  = coordinator._last_data.get("heater") == "on"
    sched_temp = coordinator.schedule_target_temp

    try:
        water = float(coordinator._last_data.get("water_temperature") or 0)
    except (TypeError, ValueError):
        water = None

    _LOGGER.debug(
        "ready_at eval: latched=%s near=%s direction=%s triggered=%s "
        "sra_future=%s heater=%s sched_temp=%s water=%s",
        latched, near, direction, triggered, sra_future, heater_on, sched_temp, water,
    )

    # ── SCHEDULE PENDING ──────────────────────────────────────────────────────
    # Schedule is the display driver when set and trigger not yet fired.
    # near_target is thermostat-based and may refer to a lower maintenance setpoint,
    # so we only use proximity to the schedule target here.
    if sra_future and not triggered:
        # A heat-up happening *now* outranks one scheduled for later.
        #
        # This branch used to return the scheduled time unconditionally, which shut out
        # the free-heating branch below and made a manual setpoint change look ignored:
        # raise the thermostat with a schedule pending and Ready at went on reporting the
        # scheduled day, with no way to see when the water you are actually heating will
        # be warm. The only way out was to cancel the schedule.
        #
        # Nothing was wrong underneath. The coordinator starts a real session for that
        # setpoint change like any other, builds a plan and measures it; the display
        # simply never asked. The schedule is not cancelled or altered by this — it still
        # governs once the manual session ends, and the Heat Schedule sensor goes on
        # showing it throughout.
        #
        # "Now" is the coordinator's own definition of a session rather than a second
        # opinion: a plan exists only where it decided a session had begun, which is a
        # setpoint more than _NEW_SESSION_DELTA above the water with the heater in full
        # heat. Ordinary maintenance cycling toward a low holding setpoint never
        # qualifies, which is what keeps this branch quiet for the days a schedule
        # usually spends pending.
        manual_eta, manual_regime = None, None
        if heater_on and coordinator.session_plan() is not None:
            try:
                thermostat = float(coordinator._last_data.get("target_temperature") or 0)
            except (TypeError, ValueError):
                thermostat = None
            if thermostat is not None and water is not None and thermostat > water:
                manual_eta, manual_regime = _live_eta(
                    coordinator, thermostat, now_utc)
        if manual_eta is not None:
            remaining = (manual_eta - now_utc).total_seconds()
            if remaining <= 300:
                _LOGGER.debug("ready_at → Ready (manual heat under a pending schedule)")
                return ("ready", None, None)
            _LOGGER.debug(
                "ready_at → %s (manual heat under a pending schedule, target=%.1f)",
                manual_eta.isoformat(), thermostat,
            )
            return ("eta", manual_eta, manual_regime)

        near_sched = (
            sched_temp is not None and water is not None
            and abs(water - sched_temp) <= 0.5
        )
        if near_sched:
            _LOGGER.debug(
                "ready_at → Ready (schedule_pending spa at sched_temp=%.1f water=%.1f)",
                sched_temp, water,
            )
            return ("ready", None, None)
        _LOGGER.debug("ready_at → %s (schedule_pending)", sra.isoformat())
        return ("sched", sra, "scheduled")

    # ── SCHEDULED HEATING ─────────────────────────────────────────────────────
    # Trigger fired — predict ETA to schedule target from current anchor.
    # Tracks real heating progress; independent of the original planned lead time.
    if triggered and sched_temp is not None:
        eta, regime = _live_eta(coordinator, sched_temp, now_utc)
        if eta is not None:
            remaining = (eta - now_utc).total_seconds()
            if remaining <= 300:
                _LOGGER.debug("ready_at → Ready (scheduled_heating ≤5min)")
                return ("ready", None, None)
            _LOGGER.debug(
                "ready_at → %s (scheduled_heating sched_temp=%.1f remaining=%.0fs)",
                eta.isoformat(), sched_temp, remaining,
            )
            return ("eta", eta, regime)
        _LOGGER.debug("ready_at → None (scheduled_heating no anchor/rate)")
        return ("none", None, None)

    # ── FREE CONTEXT ──────────────────────────────────────────────────────────
    # No schedule pending or triggered.  Use thermostat-relative state.

    # DELIBERATE,  please read before "fixing":
    #
    # The latch keeps "Ready" showing after you turn the thermostat DOWN while
    # the water is still hot.  That is the after-a-soak case: you have used the
    # tub, dropped the setpoint to save energy, and the water is temperature is
    # still usable.  Ready at should
    # keep saying "Ready", because the tub genuinely is.
    #
    # The consequence is that the display depends on latch history: water above
    # setpoint reads "Ready" when the spa recently reached its setpoint, and
    # unknown when it did not (that path falls through to the cooling branch
    # below).  That asymmetry looks like a bug when you sit and play with the
    # thermostat, but the latched behaviour is as designed.
    # Reviewed and kept 2026-08-03; see tests/test_schedule_scenarios.py
    # TestLatchReleaseOnSetpointRaise for the boundaries.
    #
    # The latch does NOT last forever — coordinator.py releases it when:
    #   * the setpoint moves more than _NEW_SESSION_DELTA above the water
    #     (a real heating session is needed),
    #   * the water cools _LATCH_COOL_OFF below the warmest point reached while
    #     latched — the tub is no longer dip-warm whatever the thermostat says,
    #     which is what stops "Ready" outliving the heat it advertises,
    #   * a schedule expires, a schedule triggers, or a new schedule is set.

    # READY: the spa is at its target, or got there and is still warm.
    #
    # `near` alone is not enough. It says only that the water is at or above the
    # setpoint, which is equally true of a thermostat turned down onto a warm tub —
    # stopping a session by dropping the target to 20 with the water at 28.5 read as
    # Ready, on a spa that never reached the 39.5 it had been asked for. Ordinary
    # overshoot must still count, and the latch does not survive a restart, so the test
    # is how far above: a fraction of a degree is overshoot, several degrees is a
    # setpoint that moved.
    over = _overshoot(coordinator)
    modest = over is None or over <= _READY_OVERSHOOT_MAX
    if latched or direction == "at_target" or (near and modest):
        reason = "latched" if latched else ("near_target" if near else "at_target")
        _LOGGER.debug("ready_at → Ready (free ctx: %s)", reason)
        return ("ready", None, None)

    # COOLING: spa above setpoint, no useful ETA
    if direction in ("cooling", None):
        _LOGGER.debug("ready_at → None (free ctx: direction=%s)", direction)
        return ("none", None, None)

    # FREE HEATING: heater on, predict ETA to thermostat setpoint
    if heater_on:
        try:
            thermostat = float(coordinator._last_data.get("target_temperature") or 0)
        except (TypeError, ValueError):
            thermostat = None
        if thermostat is not None:
            eta, regime = _live_eta(coordinator, thermostat, now_utc)
            if eta is not None:
                remaining = (eta - now_utc).total_seconds()
                if remaining <= 300:
                    _LOGGER.debug("ready_at → Ready (free_heating ≤5min)")
                    return ("ready", None, None)
                _LOGGER.debug(
                    "ready_at → %s (free_heating thermostat=%.1f remaining=%.0fs)",
                    eta.isoformat(), thermostat, remaining,
                )
                return ("eta", eta, regime)
        _LOGGER.debug("ready_at → None (free_heating no anchor/rate/thermostat)")
        return ("none", None, None)

    _LOGGER.debug("ready_at → None (free ctx: heater_off no applicable state)")
    return ("none", None, None)


def _compute_ready_at_value(coordinator) -> "str | None":
    """Return the Ready at display value (unsmoothed).

    Formatting wrapper over _compute_ready_at.  Used directly by the Heat
    Schedule sensor for the shared readiness definition; the Ready at sensor
    itself goes through _compute_ready_at so it can slew the live ETA.
    """
    kind, dt, _ = _compute_ready_at(coordinator)
    if kind == "ready":
        return "Ready"
    if dt is not None:
        return _fmt_local(dt)
    return None


def _rate_diagnostics(coordinator, water_f, span_target) -> str:
    """Compact rate diagnostics for log lines.

    eff     — the segmented effective rate actually driving the estimate
              (buckets + corrections + bias over the span to the display target)
    ema     — the flat EMA, for contrast (it drives nothing)
    buckets — cold/mid/hot rates; '*' marks buckets observed this session
              (used verbatim, superseding scalar and ambient corrections)
    scalar / amb / bias — the corrections in force

    Designed so a diagnostics log alone answers rate questions without
    needing the sensor attributes.
    """
    eff = _segmented_effective_rate(coordinator, water_f, span_target)
    ema = _effective_heat_rate(coordinator)
    buckets = getattr(coordinator, "heat_rate_buckets", [None, None, None])
    fresh = getattr(coordinator, "_session_fresh_buckets", set()) or set()
    b_str = "/".join(
        (f"{b:.2f}" + ("*" if i in fresh else "")) if b is not None else "-"
        for i, b in enumerate(buckets)
    )
    scalar = getattr(coordinator, "_session_scalar", 1.0)
    bias = getattr(coordinator, "prediction_bias", 1.0)
    if water_f is not None:
        idx = 0 if water_f < _HEAT_BUCKET_T1 else 1 if water_f < _HEAT_BUCKET_T2 else 2
        amb = ambient_rate_factor(
            idx,
            getattr(coordinator, "ambient_temp", None),
            getattr(coordinator, "ambient_baseline", None),
        )
        amb_str = f"{amb:.2f}"
    else:
        amb_str = "n/a"
    eff_str = f"{eff:.2f}°C/h" if eff is not None else "n/a"
    ema_str = f"{ema:.2f}" if ema is not None else "n/a"
    return (f"eff={eff_str} ema={ema_str} buckets={b_str} "
            f"scalar={scalar:.2f} amb={amb_str} bias={bias:.2f}")


def _log_temp(value) -> "tuple[float | None, str]":
    """A temperature for a log line: the float when it parses, and a string always.

    Both diagnostic log lines formatted this by hand, which is two places for one
    convention to be changed in.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None, "?"
    return f, f"{f:.1f}"


def _log_sched_context(coordinator) -> str:
    """The `sched=` field shared by the readiness and schedule log lines."""
    sched_at = getattr(coordinator, "scheduled_ready_at", None)
    sched_temp = getattr(coordinator, "schedule_target_temp", None)
    if sched_at is not None and sched_temp is not None:
        return f"sched={sched_temp:.1f}°C@{sched_at.strftime('%H:%M')}"
    if sched_temp is not None:
        return f"sched={sched_temp:.1f}°C"
    return "no-sched"


def _log_readiness_change(coordinator, old_state: object, new_state: "str | None") -> None:
    """Emit one INFO line when the Ready at sensor value transitions."""
    data = coordinator._last_data
    water_f, water = _log_temp(data.get("water_temperature"))
    _, setpoint = _log_temp(data.get("target_temperature"))
    sched_ctx = _log_sched_context(coordinator)

    heater = data.get("heater", "?")
    latched = getattr(coordinator, "ready_latched", False)
    near = getattr(coordinator, "near_target", False)
    triggered = getattr(coordinator, "_schedule_triggered", False)
    old_label = "BOOT" if old_state is _UNSET else repr(old_state)

    _LOGGER.info(
        "Ready at: %s → %s  [water=%s  sp=%s  %s  heater=%s  %s  "
        "latched=%s  near=%s  triggered=%s]",
        old_label, repr(new_state),
        water, setpoint, sched_ctx, heater,
        _rate_diagnostics(coordinator, water_f, _relevant_target(coordinator)),
        latched, near, triggered,
    )


def _temperature_basis(coordinator) -> "tuple[bool, str]":
    """Whether the reported water temperature describes the tub, and what it describes.

    The probe sits in the external pump housing rather than in the tub.  While the
    circulation pump runs, tub water passes over it and the reading is the tub
    temperature.  With the pump off it measures a small, separate, stagnant volume
    which loses heat faster than the insulated tub, so it reads at or below the
    real tub temperature — and by an amount that depends on how long it has been
    standing and on the weather, so it cannot be calibrated out.

    An estimate built on a reading that runs cold asks for more heating than is
    needed and therefore starts early, which is the harmless direction.  So this
    is reported, not corrected: no modelling recovers a temperature the hardware
    is not measuring, and a correction would only trade a safe error for a
    confident wrong one.

    Deliberately *not* surfaced by making the sensor unavailable.  The estimate is
    still useful and still errs safe, and dropping the state would break history
    and any automation reading it — an attribute says "treat this as a lower
    bound" without taking the value away.
    """
    circulating = coordinator._last_data.get("filter") == "on"
    return circulating, ("tub water" if circulating
                         else "stagnant water in the external pump housing")


def _day_offset_suffix(dt_utc) -> str:
    """' +Nd' when dt_utc falls N local days after today, else ''."""
    local = dt_util.as_local(dt_utc)
    days = (local.date() - dt_util.now().date()).days
    return f" +{days}d" if days > 0 else ""


def _fmt_compact(dt_utc) -> "str | None":
    """'14:00', or '14:00 +3d' when it falls on a later day. None stays None.

    Home Assistant's configured timezone, via dt_util — not the machine's. _fmt_local
    above predates this and uses `.astimezone()`, which is the host's idea of local time;
    the two agree on a normal install and diverge on one where HA's timezone was set to
    something other than the operating system's. New code should use this one.
    """
    if dt_utc is None:
        return None
    local = dt_util.as_local(dt_utc)
    return f"{local.strftime('%H:%M')}{_day_offset_suffix(dt_utc)}"


def _compute_schedule_value(result) -> str:
    """Return the Heat Schedule display value from a _schedule_data() result."""
    if result is None:
        return "Not scheduled"
    if result == "ready":
        return "Ready"
    if result == "triggered":
        return "Heating"
    if isinstance(result, tuple) and len(result) == 2:
        # Schedule set, but too far out to compute a meaningful start time.
        _, target_utc = result
        return f"Scheduled{_day_offset_suffix(target_utc)}"
    _, _, start_at_utc = result
    now_utc = dt_util.utcnow()
    if now_utc >= start_at_utc:
        return "Start now"
    local_start = dt_util.as_local(start_at_utc)
    return f"Start at {local_start.strftime('%H:%M')}{_day_offset_suffix(start_at_utc)}"


def _log_schedule_change(
    coordinator, old_state: object, new_state: str, schedule_data
) -> None:
    """Emit one INFO line when the Heat Schedule sensor value transitions."""
    data = coordinator._last_data
    water_f, water = _log_temp(data.get("water_temperature"))
    sched_ctx = _log_sched_context(coordinator)

    sched_temp = getattr(coordinator, "schedule_target_temp", None)
    rate_str = _rate_diagnostics(coordinator, water_f, sched_temp)
    triggered = getattr(coordinator, "_schedule_triggered", False)

    if isinstance(schedule_data, tuple) and len(schedule_data) == 3:
        _, _, start_at_utc = schedule_data
        try:
            start_local = start_at_utc.astimezone()
            extra = f"start={start_local.strftime('%H:%M')}"
        except Exception:
            extra = "start=?"
    elif isinstance(schedule_data, tuple) and len(schedule_data) == 2:
        extra = "start=beyond-horizon"
    else:
        extra = f"data={schedule_data!r}"

    old_label = "BOOT" if old_state is _UNSET else repr(old_state)
    _LOGGER.info(
        "Heat Schedule: %s → %s  [water=%s  %s  %s  %s  triggered=%s]",
        old_label, repr(new_state),
        water, sched_ctx, extra, rate_str, triggered,
    )


class MSpaReadinessSensor(MSpaSensorEntity):
    """Deprecated text mirror of Ready at time and Ready status.

    Holds no logic: the ETA, its slew and every attribute live on
    MSpaReadyAtTimeSensor now, and this renders them as the one compact string it
    always did.  Removing it is deleting this class and its line in
    async_setup_entry.

    State is 'Ready' when at or within five minutes of target, otherwise the
    expected ready-at time in local time ('19:45', '19:45 +1d').

    It reads display_ready_at rather than re-deriving, which is what keeps the two
    entities from answering "when" with different numbers.
    """

    name = "Ready at"
    _attr_icon = "mdi:hot-tub"

    def __init__(self, coordinator, ready_time):
        super().__init__(coordinator)
        self._time = ready_time
        self._attr_unique_id = f"mspa_readiness_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info

    @property
    def available(self):
        return self._time.available

    @property
    def icon(self):
        return "mdi:hot-tub"

    @property
    def native_value(self):
        kind, dt = self._time.display_ready_at()
        val = ("Ready" if kind == "ready"
               else _fmt_local(dt) if dt is not None else None)
        prev = getattr(self, "_logged_state", _UNSET)
        if val != prev:
            _log_readiness_change(self.coordinator, prev, val)
            self._logged_state = val
        return val

    @property
    def extra_state_attributes(self):
        out = dict(self._time.extra_state_attributes)
        out.pop("compact", None)
        return out


class MSpaHeatScheduleSensor(MSpaSensorEntity):
    """Deprecated text mirror of Heat schedule start and Heat schedule status.

    Holds no logic of its own: the plan, the slew and the attributes all live on
    MSpaHeatScheduleStartSensor now, and this renders them as the single compact
    string it always did.  That inversion is the point — while this class owned the
    implementation, deleting it would have deleted the feature.  Now removing it is
    deleting this class and its line in async_setup_entry, and nothing else moves.

    State: "Not scheduled" / "Ready" / "Start now" / "Start at HH:MM [+Nd]"

    The state's "HH:MM" is the held start; the `start_at` attribute is the live plan,
    because an automation acting on it needs the real time rather than a stable one.
    They can differ by up to _START_DRIFT_EARLIER_MIN while the start is still far off.
    """

    name = "Heat Schedule"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator, start):
        super().__init__(coordinator)
        self._start = start
        device_id = getattr(coordinator, "device_id", "unknown")
        self._attr_unique_id = f"mspa_heat_schedule_{device_id}"
        self._attr_device_info = self.device_info

    @property
    def native_value(self):
        # Rendered from the owner's held plan. Nothing is re-derived here — that is
        # the point of the mirror.
        result = self._start.display_plan()
        val = _compute_schedule_value(result)
        prev = getattr(self, "_logged_state", _UNSET)
        if val != prev:
            _log_schedule_change(self.coordinator, prev, val, result)
            self._logged_state = val
        return val

    @property
    def extra_state_attributes(self):
        # Everything the replacement publishes except `compact`, which is new and has
        # never been part of this sensor's contract.
        out = dict(self._start.extra_state_attributes)
        out.pop("compact", None)
        return out


# Localised companions to the two text sensors above.
#
# `sensor.mspa_ready_at` and `sensor.mspa_heat_schedule` build their own display
# strings with strftime and English literals, which pins them to a 24-hour clock and
# to English however the viewer has set up their profile.  That cannot be fixed in
# place, for a reason worth writing down: Home Assistant's time format is a per-user
# frontend preference with no server-side equivalent (there is no `time_format`
# anywhere in core's Python), and an entity state is one string shared by every
# viewer.  So the integration cannot format it correctly even in principle.
#
# Both of the frontend's own mechanisms work only on states that carry nothing else:
# a `device_class: timestamp` state is rendered through formatDateTime in the
# viewer's format and timezone, and a state translation looks up
# `component.mspa.entity.sensor.<translation_key>.state.<state>` with no placeholder
# substitution, so the whole state has to be the key.  Neither can touch
# "Start at 15:15 +1d".
#
# Hence the split: the time moves to a timestamp entity and the words to an enum
# entity, and each gets localised by the mechanism built for it.  The `+Nd` suffix
# retires with the split — a rendered timestamp carries its own date.
#
# The originals keep working unchanged.  They are the compact single-badge form and
# people have them on dashboards and in automations; they are deprecated in the
# README rather than repurposed, and can be removed in a later major.  Every value
# here comes from the sensor it mirrors rather than being recomputed, because two
# entities answering "when" with different numbers is worse than either alone.


# Both timestamp sensors carry a `compact` attribute: the same moment as the state, but
# pre-formatted as "14:00" or "14:00 +3d".
#
# It exists for one place the localised state cannot go. A picture-elements `state-label`
# renders a timestamp state through formatEntityState, which gives "11 September 2026 at
# 14:00" — correct, localised, and far too long for a corner of a photo. That element also
# accepts `attribute:`, and unlike the more-info dialog it prints an attribute *raw*, so a
# string put there arrives on screen exactly as written.
#
# It is server-formatted, so it is 24-hour and in the server's timezone for every viewer —
# the same limitation the deprecated text sensors have, and the reason it is an attribute
# rather than the state. The state stays the properly typed timestamp that Home Assistant
# localises per viewer; `compact` is the fallback for somewhere that cannot use it. Having
# both on one entity is what lets the text sensors eventually go.


class MSpaReadyAtTimeSensor(MSpaSensorEntity):
    """The Ready at time as a real timestamp, formatted by Home Assistant.

    The one prediction entity. While heating it is the nowcast: the run's own last four
    0.5 °C crossings, inverted to a trajectory through one carried constant and walked
    forward over the hourly temperature forecast. Nothing learned on another day reaches
    it — see docs/nowcast-ready-at.md, and _live_eta for the three regimes.

    None while the spa is Ready or there is nothing to predict — the Ready status
    companion is what distinguishes those two, since an absent time cannot.

    **There is no slew.** The displayed estimate used to be rate-capped at a minute per
    wall-clock minute, with a deadband, a hysteresis latch and a replan snap, because the
    estimate underneath it twitched at every sample: a bucket rate was weeks old, so each
    0.5 °C crossing re-anchored a plan built from stale numbers. Every regime that
    remains is steady by construction — the nowcast moves only when a crossing completes,
    and then by the width of a four-boundary window rather than a single reading; the
    opening estimate is held constant by definition; the scheduled time is the time that
    was asked for. Smoothing them meant a correct three-hour correction took three hours
    to appear and the next revision always overtook it — observed 19.08.2026 sitting 122
    minutes behind a plan that had been right for an hour. The honest answer arrives
    whole.
    """

    name = "Ready at time"
    _attr_icon = "mdi:clock-check-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    # Declared on the class as well as set in __init__: test fixtures build this with
    # object.__new__ and would otherwise all break on a new instance attribute.
    _shown = None

    def __init__(self, coordinator, config_entry=None):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info
        self._attr_unique_id = (
            f"mspa_ready_at_time_{getattr(coordinator, 'device_id', 'unknown')}")
        # The last value rendered, so the rounding can hold it while it stays true.
        # Idempotent, unlike the slew it replaced — see _ETA_REFRESH_MIN.
        self._shown = None

    @property
    def available(self):
        if not super().available:
            return False
        # Available whenever we have enough data to determine a state.
        return (_spa_direction(self.coordinator) is not None
                or self.coordinator.ready_latched)

    @staticmethod
    def _refresh_threshold(dt, now):
        """How far the estimate must move to be worth re-displaying. See _ETA_REFRESH_*."""
        remaining = max((dt - now).total_seconds() / 60.0, 0.0)
        return max(_ETA_REFRESH_MIN,
                   min(_ETA_REFRESH_MAX, remaining * _ETA_REFRESH_FRACTION))

    @staticmethod
    def _round_eta(dt, now=None, shown=None):
        """What to display, given the live estimate and what is already on screen.

        The estimate itself, to the minute — never quantised. What this decides is only
        *when* to refresh from it: once it has moved further than _refresh_threshold.

        Idempotent in `shown`: feeding the result back returns it unchanged, so the state
        and the attributes may evaluate it independently. That is the property the old
        wall-clock slew lacked, and the reason this is safe where that was not.
        """
        if dt is None:
            return None
        dt = dt.replace(second=0, microsecond=0)
        if shown is None:
            return dt
        now = now or datetime.now(timezone.utc)
        if abs((dt - shown).total_seconds()) / 60.0 <= MSpaReadyAtTimeSensor._refresh_threshold(dt, now):
            return shown
        return dt

    def display_ready_at(self):
        """Return (kind, timestamp) for whatever this sensor is currently showing.

        Single source of truth: the state, the `ready_at` attribute and both deprecated
        text mirrors have to agree. This used to re-derive the time independently, which
        disagreed with the display whenever a schedule was driving it — with a schedule
        pending and the spa cooling toward its maintenance setpoint the state showed
        "13:00 +1d" while ready_at reported nothing, because the old branch bailed out on
        `cooling`.
        """
        kind, dt, _ = _compute_ready_at(self.coordinator)
        if kind == "sched":
            # The time that was asked for, shown verbatim and never rounded.
            self._shown = None
            return kind, dt
        if kind == "eta":
            self._shown = self._round_eta(dt, shown=self._shown)
            return kind, self._shown
        self._shown = None
        return kind, None       # 'ready' / 'none' — there is no time to report

    @property
    def extra_state_attributes(self):
        c = self.coordinator
        direction = _spa_direction(c)
        latched = c.ready_latched
        cooling = direction == "cooling"
        kind, ready_at_utc = self.display_ready_at()
        regime = _compute_ready_at(c)[2]

        # Derived from the time on display, never computed a second way. This used to
        # fall back to the bucket model's own countdown, which could disagree with the
        # state it was sitting next to.
        if ready_at_utc is not None and not cooling:
            mins = max(0, round(
                (ready_at_utc - datetime.now(timezone.utc)).total_seconds() / 60))
        elif latched or direction == "at_target":
            mins = 0
        else:
            mins = None
        rounded = (round(mins / 5) * 5) if (mins is not None and mins > 5) else mins

        if latched:
            color = "green"
        elif direction == "heating":
            color = "red"
        elif cooling:
            color = "light-blue"
        else:
            color = "green"

        data = c._last_data
        try:
            water_temp = float(data.get("water_temperature"))
            target_temp = float(data.get("target_temperature"))
        except (TypeError, ValueError):
            water_temp = target_temp = None

        circulating, temperature_basis = _temperature_basis(c)

        out = {
            "direction": direction,
            "minutes_remaining": rounded,
            "color": color,
            # Which of the three regimes produced the time. See _live_eta.
            "regime": regime,
            # Whether the temperature this estimate is built on is the tub's at all.
            # False means the probe is sitting in stagnant water in the pump housing,
            # which reads at or below tub temperature — so the estimate is a safe
            # over-estimate of the work remaining, not a wrong one.
            "circulating": circulating,
            "temperature_basis": temperature_basis,
            # ISO 8601 UTC, or None when the state is "Ready"/unknown.  Templates:
            #   {{ state_attr('sensor..._ready_at','ready_at') | as_datetime | as_local }}
            "ready_at": ready_at_utc.isoformat() if ready_at_utc is not None else None,
            # What that timestamp means, since it has two sources: 'sched' is the
            # time you asked for, 'eta' is the live prediction.  'ready'/'none'
            # accompany a null ready_at.
            "ready_at_kind": kind,
            "current_temperature": water_temp,
            "target_temperature": target_temp,
            # Air is a term in the equation now, not a correction bolted on outside it,
            # so the reading it was priced against belongs next to the answer.
            "ambient_temp_deg_c": _round_or_none(getattr(c, "ambient_temp", None), 1),
            # The manifest version of the code actually running, which a hot deploy
            # stamps with the commit it came from ("2026.8.2-beta+hot.f6c1d54").  HACS's
            # update entity reports what HACS installed and is blind to a hot deploy, and
            # the setup log line scrolls out of the retained window, so this is the one
            # answer to "which build is this?" that is always one read away.
            "integration_version": getattr(c, "integration_version", None),
            # The short form, for somewhere a rendered timestamp will not fit.
            "compact": _fmt_compact(ready_at_utc),
        }
        # What the estimate is actually built on. Every one of these is measured this run
        # or is the single carried constant; nothing learned appears, because nothing
        # learned is used. The three bucket rates, the session scalar, the ambient factor
        # and the prediction bias all left with the model that needed them, and the
        # progress deviation left with the frozen plan it was measured against.
        out.update(c.nowcast_diagnostics(_relevant_target(c)))
        return out

    @property
    def native_value(self):
        kind, dt = self.display_ready_at()
        return dt if kind in ("eta", "sched") else None


class MSpaReadyStatusSensor(MSpaSensorEntity):
    """Which of the Ready at states is in force, as a translatable token.

    'scheduled' means the time being shown is the one that was asked for; 'heating'
    means it is a live prediction.  Unknown when there is nothing to report, which
    is a state Home Assistant already translates.
    """

    name = "Ready status"
    _attr_icon = "mdi:hot-tub"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_translation_key = "ready_status"
    _attr_options = ["ready", "heating", "scheduled"]

    # The kinds _compute_ready_at returns, mapped onto the published vocabulary.
    # 'none' is absent on purpose: it means "no opinion", which is what unknown
    # already says, and inventing a token for it would put a word on a dashboard
    # where a blank is more honest.
    _KINDS = {"ready": "ready", "eta": "heating", "sched": "scheduled"}

    def __init__(self, coordinator, ready_time):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info
        self._time = ready_time
        self._attr_unique_id = (
            f"mspa_ready_status_{getattr(coordinator, 'device_id', 'unknown')}")

    @property
    def available(self):
        return self._time.available

    @property
    def native_value(self):
        return self._KINDS.get(self._time.display_ready_at()[0])


class MSpaHeatScheduleStartSensor(MSpaSensorEntity):
    """The planned conditioning start as a real timestamp.

    The state is the held start, matching what the Heat Schedule text sensor
    displays; the `start_at` attribute here is the live plan, for automations to act
    on.  The two differ by up to _START_DRIFT_EARLIER_MIN while the start is still
    hours away and are identical for the last _START_TRACK_WITHIN_MIN before it, so
    anything triggering within three quarters of an hour can use either.

    None whenever there is no start to show: no schedule, already heating, or a
    target beyond the lookahead horizon.
    """

    name = "Heat schedule start"
    _attr_icon = "mdi:clock-start"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info
        self._config_entry = config_entry
        self._start_shown = None      # displayed start, held against ambient drift
        self._start_key = None        # plan + reading it was computed from
        self._attr_unique_id = (
            f"mspa_heat_schedule_start_{getattr(coordinator, 'device_id', 'unknown')}")

    def _plan_key(self):
        """Plan identity, plus the reading that drives real movement in the start.

        The water temperature belongs in the key because a change of reading is
        exactly what makes the start time move for a reason: it is a 0.5 °C band
        crossing, worth a band's heating either way.  Everything else that moves
        the estimate — chiefly the ambient factor rescaling it — leaves the
        reading alone, and is drift.
        """
        c = self.coordinator
        try:
            water = float(c._last_data.get("water_temperature"))
        except (TypeError, ValueError):
            water = None
        return (c.scheduled_ready_at, c.schedule_target_temp, water)

    def _slew_start(self, raw_start, now_utc):
        """Hold the displayed start steady against drift that carries no information.

        The start is recomputed every poll, and it moves in two distinct ways:

          * a lump of about a band's worth of heating each time the water reading
            crosses a 0.5 °C boundary — always earlier while cooling, and real:
            the plan genuinely does need to start sooner.
          * a smaller drift as the ambient factor rescales the whole estimate.
            This one grows with lead time, because it is a percentage of a long
            span: a 1.5 °C outdoor rise moved a 9 h estimate by 28 min on
            2026-08-12, and reversed 2 min later when the water crossed a band.

        Size cannot separate them — at the cold bucket rate a crossing is worth
        about 15 min and at the hot bucket about 40, which straddles the drift —
        so this discriminates on cause rather than on size. A change of reading is
        adopted at once; drift within one reading has to clear a wide deadband.

        The deadband is asymmetric, because during a cool-down drift in the two
        directions means different things. The water is cooling, so the start is
        marching earlier and every crossing moves it earlier again. Drift that
        pushes the start *back* is therefore running against the plan's own trend
        and the next crossing will more than cancel it: a band is worth 27-44 min
        of heating across the bucket rates, so any later-drift smaller than that
        is transient by construction. On 2026-08-12 holding at 15:45 through a
        +40 min ambient drift was closer to the eventual 15:52 than adopting the
        16:25 it briefly computed. So later-drift has to clear a full band's worth
        before it is believed; earlier-drift, which is where the plan is heading
        anyway, is adopted sooner.

        Once the start is within _START_TRACK_WITHIN_MIN the live value is shown
        regardless, so the displayed time is exact when it is close enough to act
        on, and only approximate hours out where the churn was.

        Deliberately no rate cap and no wall-clock term: unlike the ETA there is
        nothing here to ramp smoothly toward, and staying a pure function of
        (raw, held, now) keeps it idempotent — `native_value` and
        `extra_state_attributes` both evaluate the schedule on the same update.
        """
        key = self._plan_key()
        shown = self._start_shown

        if shown is None or key != self._start_key:
            shown = raw_start                     # new plan, or the reading moved
        elif raw_start - now_utc <= timedelta(minutes=_START_TRACK_WITHIN_MIN):
            shown = raw_start                     # close enough to act on
        else:
            drift_min = (raw_start - shown).total_seconds() / 60.0
            limit = (_START_DRIFT_LATER_MIN if drift_min > 0
                     else _START_DRIFT_EARLIER_MIN)
            if abs(drift_min) >= limit:
                shown = raw_start                 # too large to keep hiding

        self._start_shown = shown
        self._start_key = key
        return shown

    def _schedule_data(self):
        """Return (target_dt_utc, target_temp, start_at_utc) or a sentinel string."""
        target_dt = self.coordinator.scheduled_ready_at
        if target_dt is None:
            return None

        target_utc = dt_util.as_utc(target_dt)
        now_utc = dt_util.utcnow()

        if target_utc <= now_utc:
            return None

        target_temp = float(self.coordinator.schedule_target_temp)

        # The same estimate the trigger plans from, so the displayed start and the
        # moment it actually fires cannot disagree — the defect c5010d3 fixed for
        # Ready at, kept fixed here.  Degrades to the reported reading on its own.
        current_temp = self.coordinator.scheduling_temp()
        if current_temp is None:
            return None

        # Single source of truth: the Heat Schedule is "ready" exactly when the
        # Ready at sensor is — same code path, so the two always converge (during
        # heating this uses Ready-at's tight ETA<=5min rule, not a loose band).
        # Checked before the lookahead horizon so the two sensors cannot disagree
        # about readiness just because the session is a long way off.
        if _compute_ready_at_value(self.coordinator) == "Ready":
            return "ready"

        # Once the trigger has fired the heater is on and working toward the
        # schedule target.  Return a stable sentinel so the sensor shows
        # "Heating" rather than oscillating between "Start now" / "Start at
        # HH:MM" as the temperature fluctuates ±0.5°C during thermostat cycling.
        if self.coordinator._schedule_triggered:
            return "triggered"

        days_until = (target_utc - now_utc).total_seconds() / 86400
        options = self._config_entry.options
        lookahead = int(options.get(CONF_SCHEDULE_LOOKAHEAD_DAYS, DEFAULT_SCHEDULE_LOOKAHEAD_DAYS))
        if days_until > lookahead:
            # Beyond the horizon, deliberately do not project a start time: the
            # water temperature and the learned rates will both have moved by
            # then.  But still confirm that a schedule *exists* — reporting
            # "Not scheduled" here is indistinguishable from having forgotten to
            # set one, which is the opposite situation.
            return ("beyond", target_utc)

        if target_temp > current_temp:
            minutes_needed = _segmented_heating_minutes(current_temp, target_temp, self.coordinator)
        else:
            rate = _effective_cool_rate(self.coordinator)
            if rate is None:
                return None
            minutes_needed = ((current_temp - target_temp) / rate) * 60.0

        if minutes_needed is None:
            return None

        start_at_utc = target_utc - timedelta(minutes=minutes_needed)
        # To the minute, the precision this actually has — the same discipline cea0c15
        # applied to Ready at.  `minutes_needed` is a float, so without this the state
        # and the `start_at` attribute carry sub-second noise and change on every poll.
        # That is invisible on screen, where both render as HH:MM, and expensive
        # underneath: inside _START_TRACK_WITHIN_MIN the hold is off by design and the
        # spa is in the 30 s ACTIVE tier, so 28.10 wrote 78 states in 39 minutes, each
        # one a recorder row, a push to every open UI and a trigger for anything
        # automating on this entity.  Rounded, the same window writes about seven.
        #
        # Truncating drops seconds rather than rounding to the nearest minute, so the
        # displayed start is never later than the computed one: it errs toward starting
        # early, which is the safe direction for arriving on time.
        #
        # Display only.  The coordinator keeps full precision for the moment it actually
        # fires (`_maybe_trigger_schedule`), so the two can differ by under a minute —
        # below what either of them shows, and both still plan from the same estimate,
        # which is the property c5010d3 was about.
        start_at_utc = start_at_utc.replace(second=0, microsecond=0)
        return (target_utc, target_temp, start_at_utc)

    def display_plan(self):
        """The _schedule_data result with the start slewed for display.

        The single place the hold is applied, so the status token, the timestamp and
        the deprecated mirror's text all describe the same plan.  Safe to call more
        than once per update: _slew_start is a pure function of (raw, held, now).
        """
        result = self._schedule_data()
        if isinstance(result, tuple) and len(result) == 3:
            target_utc, target_temp, raw_start = result
            result = (target_utc, target_temp,
                      self._slew_start(raw_start, dt_util.utcnow()))
        return result

    def display_schedule(self):
        """Return (status token, displayed start) for this update.

        The status half of what `native_value` renders as text, in the fixed
        vocabulary the Heat schedule status sensor publishes; the start is the
        *held* one the text state shows, not the live plan the `start_at`
        attribute reports (see the class docstring for why they differ).

        Derived here rather than parsed back out of the rendered string so the
        companion entities cannot drift from the sensor they mirror.  Safe to call
        more than once per update: `_schedule_data` only reads, and `_slew_start`
        is a pure function of (raw, held, now) by design.
        """
        result = self.display_plan()
        if result is None:
            return "not_scheduled", None
        if result == "ready":
            return "ready", None
        if result == "triggered":
            return "heating", None
        if isinstance(result, tuple) and len(result) == 2:
            # A schedule exists but is beyond the lookahead horizon, so there is a
            # target and deliberately no start time to show.
            return "scheduled", None
        _, _, start = result
        return ("start_now" if dt_util.utcnow() >= start else "waiting"), start

    def schedule_attributes(self):
        """The schedule's own figures, as a fresh dict.

        Factored out because the Heat schedule start sensor publishes the same set:
        this sensor is deprecated, and it cannot be removed while it is the only
        entity carrying the live plan and the target.  Keeping one implementation
        means the two cannot drift apart in the meantime, and removal is then a
        matter of moving this method rather than reimplementing it.

        `start_at` is the *live* plan, deliberately — an automation acting on it
        needs the real time rather than a stable one.  The state of both sensors is
        the held value from _slew_start, so the two differ by up to
        _START_DRIFT_EARLIER_MIN while the start is still hours away, and converge
        inside _START_TRACK_WITHIN_MIN of it.
        """
        result = self._schedule_data()
        if not isinstance(result, tuple):
            return {}
        circulating, temperature_basis = _temperature_basis(self.coordinator)
        if len(result) == 2:
            # Beyond the lookahead horizon — the target is known, the start is not.
            _, target_utc = result
            return {
                "target_time": target_utc.isoformat(),
                "start_at": None,
                "target_temperature": getattr(
                    self.coordinator, "schedule_target_temp", None
                ),
                "circulating": circulating,
                "temperature_basis": temperature_basis,
            }
        target_utc, target_temp, start_at_utc = result
        return {
            "target_time": target_utc.isoformat(),
            "start_at": start_at_utc.isoformat(),
            "target_temperature": target_temp,
            # The planned start is computed from the water temperature, so it
            # inherits whatever that reading describes.  With the pump off it is
            # built on stagnant housing water and plans to start early.
            "circulating": circulating,
            "temperature_basis": temperature_basis,
        }

    @property
    def native_value(self):
        return self.display_schedule()[1]

    @property
    def extra_state_attributes(self):
        # Everything the deprecated Heat Schedule sensor publishes, so that nothing
        # has to be rewired when it goes: same keys, same meaning, same values.
        #
        # Note `start_at` is the live plan while the state is the held one — see
        # schedule_attributes.  Two timestamps on one entity reads oddly until you
        # know which is which: the state is what to look at, `start_at` is what to
        # act on, and they are identical for the last _START_TRACK_WITHIN_MIN.
        out = self.schedule_attributes()
        # The time only, with no "Start at" — the label belongs to whatever is
        # displaying it, and a caller that wants a prefix can supply its own.
        out["compact"] = _fmt_compact(self.native_value)
        return out


class MSpaHeatScheduleStatusSensor(MSpaSensorEntity):
    """What the heat schedule is doing, as a translatable token.

    'scheduled' is the beyond-the-horizon case: a schedule exists but no start time
    is projected for it yet.  'waiting' means a start time is known and still ahead,
    and is the state whose time the Heat schedule start sensor carries.
    """

    name = "Heat schedule status"
    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_translation_key = "heat_schedule_status"
    _attr_options = ["not_scheduled", "scheduled", "waiting",
                     "start_now", "heating", "ready"]

    def __init__(self, coordinator, start):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info
        self._start = start
        self._attr_unique_id = (
            f"mspa_heat_schedule_status_{getattr(coordinator, 'device_id', 'unknown')}")

    @property
    def native_value(self):
        return self._start.display_schedule()[0]


# This sensor is used to indicate faults or warnings in the MSpa system.
class MSpaAmbientLearningSensor(MSpaSensorEntity):
    """What the spa has learned about its own response to the weather.

    Disabled by default and diagnostic: this exists to be watched over weeks while the
    correction proves itself, not to sit on a dashboard. Its state is the factor
    currently applied to the near-target rate — the band that carries almost all of the
    weather sensitivity, and so the one worth charting — with the per-band fits as
    attributes.

    It also carries the physical model — Newton's law fitted to the same traverses —
    under `physical_model` and `physical_model_test`, together with how its retrospective
    predictions scored against the shipping ones on finished sessions. That model drives
    nothing. It is here so that "would two parameters have beaten three buckets and a
    weather patch" can be answered from this spa's own record rather than from the
    statistics of a different one, which needs weeks of sessions before it means
    anything — hence `sessions_compared_newton` reported next to the error it qualifies.

    The finished-session comparison is recorded in prediction_history whether or not
    this is enabled, so nothing depends on having thought to turn it on beforehand.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer-lines"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_device_info = self.device_info
        self.coordinator = coordinator
        self._attr_name = "Ambient learning"
        self._attr_unique_id = (
            f"mspa_ambient_learning_{getattr(coordinator, 'device_id', 'unknown')}")

    @property
    def native_value(self):
        """The factor now applied to the near-target band.

        1.0 rather than unknown when there is no outdoor reading, because 1.0 is what the
        model is doing: without an ambient temperature both `ambient_rate_factor` and
        `learned_ambient_factor` hand the rate back untouched, so no correction is being
        applied and this can say so exactly. Unknown claimed an ignorance the integration
        did not have, and tore a hole in a measurement statistic whose whole purpose is to
        be watched over weeks — a gap in the history is indistinguishable from the spa
        having been off.

        `ambient_source` in the attributes separates a 1.0 with no reading behind it from
        a 1.0 because conditions happen to sit on the baseline.
        """
        from .predictor import ambient_rate_factor, learned_ambient_factor
        c = self.coordinator
        if c.ambient_temp is None or c.ambient_baseline is None:
            return 1.0
        seed = ambient_rate_factor(2, c.ambient_temp, c.ambient_baseline)
        fits = c.band_fits()
        return round(learned_ambient_factor(
            c.ambient_temp, c.ambient_baseline, fits.get(2), seed), 4)

    @property
    def extra_state_attributes(self):
        from .predictor import ambient_rate_factor
        c = self.coordinator
        out = {
            # The thermal model: two parameters, their sample counts, and the sanity
            # checks they imply. This is the whole of what drives predictions now, so it
            # is the first thing to look at when one looks wrong.
            "thermal_model": (c.thermal_diagnostics()
                              if hasattr(c, "thermal_diagnostics") else None),
            "weather_entity": c.weather_entity,
            # The configured thermometer and what it reads right now. Surfaced because
            # the alternative way to find out whether it is being read is to finish a
            # heat-up and look for the air keys in the session record — and a heat-up
            # from cold is not a thing to spend on a configuration check. A null reading
            # against a named entity says the entity is there and unreadable, which is a
            # different problem from not having chosen one.
            "outdoor_sensor": c.outdoor_sensor,
            "outdoor_sensor_c": _r(c.read_outdoor_sensor(), 2),
            # What mspa_dev.yaml set, if anything. Here rather than in the log because
            # the failure this catches is a file that was written and not read — a typo
            # in a key, the wrong directory, a reload that did not happen — and the only
            # way to tell that apart from an option that is working is to see the values
            # the integration is actually using. Empty means no file, or nothing in it
            # this version knows. See dev_options.py.
            "dev_options": dict(getattr(c, "_dev_options", {}) or {}),
            # Where the number above came from. "now" is a live reading; anything else
            # means the factor is 1.0 for want of one rather than by measurement, which
            # a bare 1.0 cannot tell you.
            "ambient_source": c.effective_ambient()[1],
            "ambient_temp_deg_c": c.ambient_temp,
            "ambient_baseline_deg_c": c.ambient_baseline,
            "observations_recorded": len(getattr(c, "_band_observations", [])),
        }
        if c.ambient_temp is not None and c.ambient_baseline is not None:
            out["seed_factor_hot"] = round(
                ambient_rate_factor(2, c.ambient_temp, c.ambient_baseline), 4)
        for band, label in ((0, "cold"), (1, "mid"), (2, "hot")):
            fit = c.band_rate_fit(band)
            if not fit:
                continue
            out[f"fit_{label}"] = {
                "n": round(fit["n"], 1),
                "slope_per_deg": round(fit["slope"], 5),
                "rate_at_baseline": round(
                    fit["intercept"] + fit["slope"] * (c.ambient_baseline or 0.0), 3),
                "ambient_mean": round(fit["ambient_mean"], 1),
                "ambient_sd": round(fit["ambient_sd"], 2),
                "ambient_seen": fit.get("ambient_seen"),
            }
        errs = [(r.get("error_minutes_seed_only"), r.get("error_minutes_learned"))
                for r in getattr(c, "_prediction_history", [])]
        errs = [(a, b) for a, b in errs if a is not None and b is not None]
        if errs:
            out["sessions_compared"] = len(errs)
            out["mean_abs_error_seed_only_min"] = round(
                sum(abs(a) for a, _ in errs) / len(errs), 1)
            out["mean_abs_error_learned_min"] = round(
                sum(abs(b) for _, b in errs) / len(errs), 1)

        # ── The bucket rates, normalised, and what their shape says ──────────
        # Both sets side by side. `buckets` is what drives every prediction the user
        # sees; `buckets_normalised` is the same three rates restated at a fixed
        # reference ambient, learned in parallel and driving nothing yet.
        #
        # `shape` is the free test. Cold > mid > hot is forced by the physics, so a
        # `monotonic: false` here is proof that the stored rates are carrying the
        # weather they were learned under rather than the spa's own response — the
        # readable form of the failure `newton_fit`'s seed gate can only infer from a
        # runaway tau. `collinearity_residual` is the sharper version: under one tau the
        # three must fall on a line, and the middle band's distance from it is the
        # amount of curvature a single-tau model cannot account for.
        from .predictor import AMBIENT_REF_C as _REF, bucket_shape as _shape
        out["buckets"] = [_r(b, 4) for b in (c.heat_rate_buckets or [])]
        out["buckets_normalised"] = [
            _r(b, 4) for b in (getattr(c, "heat_rate_buckets_norm", None) or [])]
        out["buckets_normalised_ref_c"] = _REF
        _sh = _shape(c.heat_rate_buckets)
        if _sh:
            out["bucket_shape"] = _sh
        # Where each band's ambient sensitivity came from. "prior" means the cooling
        # curve is standing in because the band has not yet been measured across enough
        # of a spread of outdoor temperatures to fit its own — which will be the answer
        # for a long time, and is worth seeing rather than assuming.
        if hasattr(c, "ambient_k_for_band"):
            out["band_ambient_k"] = {
                str(i): {"k": round(k, 5), "source": src}
                for i, (k, src) in ((i, c.ambient_k_for_band(i)) for i in (0, 1, 2))
            }

        # ── The physical model, reported for comparison only ─────────────────
        # Fitted from the same traverses, scored on the same finished sessions, and
        # driving nothing. The question it answers is whether adopting it would have
        # done better — which needs weeks of sessions before it means anything, hence
        # `sessions_compared_newton` sitting next to the error it qualifies.
        fit = c.newton_fit()
        if fit:
            out["physical_model"] = {
                "n": fit["n"],
                # True while the fit is primed from the learned buckets rather than from
                # recorded traverses. A seeded fit is a starting point, not evidence.
                "seeded": fit["seeded"],
                "tau_h": round(fit["tau_h"], 2),
                "asymptote_lift_c": round(fit["asymptote_lift_c"], 2),
                "rate_at_zero_gap": round(fit["rate_at_zero_gap"], 4),
                "slope_per_deg": round(fit["slope_per_deg"], 5),
                "slope_se": _r(fit["slope_se"], 5),
                "rate_at_zero_gap_se": _r(fit["rate_at_zero_gap_se"], 4),
                "gap_mean": round(fit["gap_mean"], 1),
                "gap_sd": round(fit["gap_sd"], 2),
                "rms": _r(fit["rms"], 4),
            }
        # What the fit implies about the tub itself, now that the heater's power is
        # known rather than fitted. The equivalent volume is the check: it is derived
        # from the fit and never supplied, so holding it against the nameplate is a
        # second, independent way for the model to be caught being wrong.
        phys = c.physical_constants()
        if phys:
            out["implied_tub"] = {
                "heater_power_w": round(phys["heater_power_w"]),
                "equivalent_litres": round(phys["equivalent_litres"]),
                "equivalent_litres_se": _r(phys["equivalent_litres_se"], 0),
                "loss_w_per_k": round(phys["loss_w_per_k"], 1),
                "standing_loss_w_at_20c_gap": round(
                    phys["standing_loss_w_at_20c_gap"]),
            }
        free = c.newton_free_fit()
        if free:
            # The falsifiable part: Newton's law requires these two to be equal and
            # opposite. A ratio near 1.0 is the model holding; anything else is it
            # failing, unless corr_water_air is near +/-1, in which case the split is
            # not identified and the ratio means nothing either way.
            out["physical_model_test"] = {
                "n": free["n"],
                "coef_water": round(free["coef_water"], 5),
                "coef_air": round(free["coef_air"], 5),
                "se_water": _r(free["se_water"], 5),
                "se_air": _r(free["se_air"], 5),
                "ratio": _r(free["ratio"], 3),
                "corr_water_air": round(free["corr_water_air"], 3),
                "identified": free["identified"],
                "tau_from_water_h": _r(free["tau_from_water_h"], 2),
            }
        # The baseline is `error_minutes_biased` — what the integration actually
        # predicted, with the user's own ambient-correction setting and the bias applied.
        # `error_minutes_learned` would be the wrong comparison: it forces the learned
        # weather response on regardless of the setting, so it answers a question about a
        # variant rather than about the estimate anyone was shown.
        nerrs = [(r.get("error_minutes_biased"), r.get("error_minutes_newton"))
                 for r in getattr(c, "_prediction_history", [])]
        nerrs = [(a, b) for a, b in nerrs if a is not None and b is not None]
        if nerrs:
            out["sessions_compared_newton"] = len(nerrs)
            out["mean_abs_error_newton_min"] = round(
                sum(abs(b) for _, b in nerrs) / len(nerrs), 1)
            # Restated over the same sessions, because the two error means above are
            # computed over different sets: a session that finished before the fit
            # existed has a shipping error and no Newton one, and averaging across the
            # difference would flatter whichever model joined later.
            out["mean_abs_error_shipping_min_same_sessions"] = round(
                sum(abs(a) for a, _ in nerrs) / len(nerrs), 1)
        # And the normalised buckets, scored the same way and over their own matched set.
        # These sessions start later again than the Newton ones, so the two shipping
        # figures beside them are not interchangeable — each is restated over the rows
        # its own shadow actually covers.
        berrs = [(r.get("error_minutes_biased"), r.get("error_minutes_buckets_norm"))
                 for r in getattr(c, "_prediction_history", [])]
        berrs = [(a, b) for a, b in berrs if a is not None and b is not None]
        if berrs:
            out["sessions_compared_buckets_norm"] = len(berrs)
            out["mean_abs_error_buckets_norm_min"] = round(
                sum(abs(b) for _, b in berrs) / len(berrs), 1)
            out["mean_abs_error_shipping_min_same_sessions_norm"] = round(
                sum(abs(a) for a, _ in berrs) / len(berrs), 1)
        return out


class MSpaFaultSensor(MSpaDiagnosticSensor):
    name = "Fault"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator):
        super().__init__(coordinator, "fault", "Fault")
        self._attr_unique_id = f"mspa_fault_{getattr(coordinator, 'device_id', 'unknown')}"

    @property
    def state(self):
        return self.coordinator._last_data.get("fault", "OK")

    @property
    def icon(self):
        return "mdi:alert" if self.state != "OK" else "mdi:check-circle"

# This sensor monitors the filter status of the MSpa device.
# It checks the "warning" key in the coordinator's last data.
# If the warning is "A0", it indicates that the filter is dirty.
# Otherwise, it indicates that the filter is OK.
class MSpaFilterSensor(MSpaDiagnosticSensor):
    name = "Filter status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator):
        super().__init__(coordinator, "filter_status", "Filter status")
        self._attr_unique_id = f"mspa_filter_status_{getattr(coordinator, 'device_id', 'unknown')}"

    @property
    def state(self):
        warning = self.coordinator._last_data.get("warning", "")
        return "Dirty" if warning == "A0" else "OK"

    @property
    def icon(self):
        return "mdi:filter-remove" if self.state == "Dirty" else "mdi:filter"

class MSpaHeaterTimerBinarySensor(MSpaBinarySensorEntity):
    name = "Heater timer"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"mspa_heater_timer_enabled_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info

    @property
    def is_on(self):
        return bool(self.coordinator._last_data.get("heat_time_switch", 0))

    @property
    def icon(self):
        return "mdi:timer-outline" if self.is_on else "mdi:timer-off-outline"

class MSpaHeaterTimerTimeSensor(MSpaSensorEntity):
    name = "Heater timer remaining"
    _attr_native_unit_of_measurement = "h"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"mspa_heater_timer_remaining_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info

    @property
    def native_value(self):
        return self.coordinator._last_data.get("heat_time", 0)

class MSpaHeaterPowerSensor(MSpaSensorEntity):
    """Sensor to report current heater power consumption based on heat state and per-device options."""
    name = "Heater Power"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"mspa_heater_power_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info
        self._config_entry = config_entry

    @property
    def native_value(self):
        """Return the power consumption based on heat state using per-device options."""
        heat_state = self.coordinator._last_data.get("heat_state")
        heater_on = self.coordinator._last_data.get("heater") == "on"

        if not heater_on:
            return 0

        preheat_w = _get_option_int(self._config_entry, "heater_power_preheat", DEFAULT_HEATER_POWER_PREHEAT)
        heat_w = _get_option_int(self._config_entry, "heater_power_heat", DEFAULT_HEATER_POWER_HEAT)

        if heat_state == 2:
            return preheat_w
        elif heat_state == 3:
            return heat_w
        elif heat_state == 4:
            return 0
        else:
            return 0

    @property
    def icon(self):
        power = self.native_value
        return "mdi:lightning-bolt" if power > 0 else "mdi:power-plug-off"


class MSpaTotalPowerSensor(MSpaSensorEntity):
    """Sensor to report total power consumption based on all active components."""
    name = "Total Power"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"mspa_total_power_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info
        self._config_entry = config_entry

    @property
    def native_value(self):
        """Calculate total power consumption based on active components."""
        return _calculate_total_power(self.coordinator, self._config_entry)

    @property
    def icon(self):
        power = self.native_value
        if power == 0:
            return "mdi:power-plug-off"
        elif power < 500:
            return "mdi:gauge-low"
        elif power < 1500:
            return "mdi:gauge"
        else:
            return "mdi:gauge-full"

    @property
    def extra_state_attributes(self):
        """Return additional attributes showing breakdown of power usage."""
        pump_power = _get_option_int(self._config_entry, "pump_power", DEFAULT_PUMP_POWER)
        bubble_power = _get_option_int(self._config_entry, "bubble_power", DEFAULT_BUBBLE_POWER)
        heater_preheat_power = _get_option_int(self._config_entry, "heater_power_preheat", DEFAULT_HEATER_POWER_PREHEAT)
        heater_heat_power = _get_option_int(self._config_entry, "heater_power_heat", DEFAULT_HEATER_POWER_HEAT)
        
        filter_on = self.coordinator._last_data.get("filter") == "on"
        bubble_on = self.coordinator._last_data.get("bubble") == "on"
        heater_on = self.coordinator._last_data.get("heater") == "on"
        heat_state = self.coordinator._last_data.get("heat_state")
        
        return {
            "pump_power": pump_power if filter_on else 0,
            "bubble_power": bubble_power if bubble_on else 0,
            "heater_power": (heater_preheat_power if heat_state == 2 else heater_heat_power if heat_state == 3 else 0) if heater_on else 0,
            "configured_pump_power": pump_power,
            "configured_bubble_power": bubble_power,
            "configured_heater_preheat_power": heater_preheat_power,
            "configured_heater_heat_power": heater_heat_power,
        }


class MSpaTotalEnergySensor(MSpaSensorEntity, RestoreEntity):
    """Sensor to track total energy consumption in kWh for Energy dashboard."""
    name = "Total Energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator)
        self._attr_unique_id = f"mspa_total_energy_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info
        self._config_entry = config_entry
        self._total_energy = 0.0  # Total energy in kWh
        self._last_update_time = None
        self._last_power = 0

    async def async_added_to_hass(self):
        """Restore previous state when entity is added to hass."""
        await super().async_added_to_hass()
        
        # Restore the last known energy value
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (None, "unknown", "unavailable"):
            try:
                self._total_energy = float(last_state.state)
                _LOGGER.debug(f"Restored energy sensor state: {self._total_energy} kWh")
            except (ValueError, TypeError):
                _LOGGER.warning(f"Could not restore energy sensor state: {last_state.state}")
                self._total_energy = 0.0
        
        self._last_update_time = datetime.now()

    @property
    def native_value(self):
        """Return the total energy consumption in kWh."""
        # Calculate energy since last update using trapezoidal rule (average power * time)
        current_time = datetime.now()
        current_power = _calculate_total_power(self.coordinator, self._config_entry)
        
        if self._last_update_time is not None:
            time_diff_hours = (current_time - self._last_update_time).total_seconds() / 3600
            # Use average of last and current power (trapezoidal integration)
            avg_power = (self._last_power + current_power) / 2
            energy_increment = (avg_power * time_diff_hours) / 1000  # Convert Wh to kWh
            self._total_energy += energy_increment
            
            if energy_increment > 0:
                _LOGGER.debug(
                    f"Energy increment: {energy_increment:.6f} kWh "
                    f"(avg power: {avg_power:.1f}W over {time_diff_hours*3600:.1f}s)"
                )
        
        self._last_update_time = current_time
        self._last_power = current_power
        
        return round(self._total_energy, 3)

    @property
    def icon(self):
        return "mdi:lightning-bolt"

    @property
    def extra_state_attributes(self):
        """Return additional attributes."""
        current_power = _calculate_total_power(self.coordinator, self._config_entry)
        return {
            "current_power_w": current_power,
            "last_reset": None,  # Total increasing sensor, never resets
        }


class MSpaDeviceDetailSensor(MSpaSensorEntity):
    """Diagnostic sensor exposing extended device detail from /api/device/detail/.

    Fetched once on init. The state is the product series; all other detail
    fields are exposed as attributes so you can inspect them from the UI.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_name = "Device Detail"
        self._attr_unique_id = f"mspa_device_detail_{getattr(coordinator, 'device_id', 'unknown')}"
        self._attr_device_info = self.device_info
        self._attr_icon = "mdi:information-slab-circle-outline"

    @property
    def native_value(self):
        detail = getattr(self.coordinator, "device_detail", None) or {}
        return detail.get("product_series") or getattr(self.coordinator, "series", None)

    @property
    def extra_state_attributes(self):
        detail = getattr(self.coordinator, "device_detail", None) or {}
        # Expose the interesting fields; skip certificate (very long) and redundant IDs
        skip_keys = {"certificate", "enduser_id", "app_id"}
        attrs = {}
        for k, v in detail.items():
            if k in skip_keys:
                continue
            # Convert unix epoch to ISO timestamp
            if k == "warning_updated_at" and isinstance(v, (int, float)) and v > 0:
                v = datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
            attrs[k] = v
        if self.coordinator.bluetooth_status is not None:
            attrs["bluetooth_status"] = self.coordinator.bluetooth_status
        return attrs
