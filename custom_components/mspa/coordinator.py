"""DataUpdateCoordinator for MSpa integration."""
import json
import logging
import os
from datetime import timedelta, datetime, timezone
from .connection import BLUETOOTH, WIFI_RECHECK_SECONDS, spa_is_online
from .mspa_api import MSpaApiClient
from .thermal import (
    A_ALPHA,
    DEFAULT_A,
    DEFAULT_TAU_H,
    THERMAL_CHORD_MIN_C,
    THERMAL_CHORD_SKIP_CROSSINGS,
    THERMAL_HOT_CHORD_MAX_REJECTS,
    THERMAL_HOT_CHORD_TOLERANCE,
    ThermalModel,
    a_at_fixed_tau,
    fit_run,
    a_from_heating,
    blend,
    implied_litres,
    implied_loss_w_per_k,
)
from . import nowcast as nc
from .dev_options import DEV_OPTIONS_FILE, read_dev_options
from .predictor import (
    HEAT_BUCKET_LEARN_MAX,
    HEAT_BUCKET_LEARN_MIN,
    HeatPredictor,
    ShadowPlan,
    in_learning_range,
    learning_anchor_zone,
    ambient_rate_factor,
    bucket_index,
    extrapolate_within_band,
    newton_fit,
    newton_free_fit,
    seed_rows_from_buckets,
    forecast_window_mean,
    AMBIENT_REF_C,
    band_ambient_k,
    bucket_shape,
    expand_rate,
    normalise_rate,
    sol_air_temp,
    newton_heating_minutes,
    physical_constants,
)

from typing import Any, Dict
import asyncio

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.helpers.storage import Store
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_HEATER_POWER_HEAT,
    DOMAIN,
    DEFAULT_SCAN_INTERVAL,
    IDLE_SCAN_INTERVAL,
    ACTIVE_SCAN_INTERVAL,
    RAPID_SCAN_INTERVAL,
    RAPID_POLL_TIMEOUT,
    EXTERNAL_CHANGE_INTERVAL,
    EXTERNAL_CHANGE_TIMEOUT,
    IDLE_STABLE_THRESHOLD,
    CONF_TRACK_TEMPERATURE_UNIT,
    CONF_RESTORE_STATE,
    CONF_ALWAYS_ENFORCE_UNIT,
    CONF_HEATER_KEEP_FILTER,
    CONF_UVC_KEEP_FILTER,
    DEFAULT_HEATER_KEEP_FILTER,
    DEFAULT_UVC_KEEP_FILTER,
    PUMP_REASSERT_INTERVAL,
    PUMP_REASSERT_WINDOW,
    CONF_WEATHER_ENTITY,
    CONF_CROSSING_LOG,
    CONF_OUTDOOR_SENSOR,
    CONF_PREDICTION_MODEL,
    DEFAULT_PREDICTION_MODEL,
    PREDICTION_MODEL_BUCKETS,
    PREDICTION_MODEL_NEWTON,
    PREDICTION_MODEL_THERMAL,
    CONF_SCHEDULE_TARGET_TEMP,
    DEFAULT_SCHEDULE_TARGET_TEMP,
    AMBIENT_BASELINE_ALPHA,
    AMBIENT_BASELINE_DEFAULT,
    BIAS_EMA_ALPHA,
    BIAS_ALPHA_MAX,
    BIAS_SPAN_FULL_C,
    BIAS_CLAMP_MIN,
    BIAS_CLAMP_MAX,
    BIAS_MIN_DELTA_C,
    BIAS_RATIO_MIN,
    BIAS_RATIO_MAX,
)

import math
import time
from homeassistant.const import ATTR_STATE, ATTR_TEMPERATURE


# How far ahead a forecast's first usable row may sit before the current reading
# stops being a reasonable stand-in for the interval. Beyond this there is no
# usable forecast at all and the flat path answers instead.
_FORECAST_MAX_BRIDGE_H = 2.0

_LOGGER = logging.getLogger(__name__)

# Rate-sampling constants (heating and cooling trackers).
# Bounds are intentionally generous: even a tiny spa at max power can't exceed
# ~5 °C/h, and below the minimum the signal is just sensor noise / drift.
_MIN_RATE_SAMPLE_HOURS = 3 / 60   # 3 minutes minimum between samples

# A scheduled ready time older than this is treated as abandoned rather than as a
# window that has just opened, so it is cleared without commanding the heater.
# Generous enough not to disturb the deliberate "fire as soon as the window opens"
# behaviour, which tests pin at 5 and 10 minutes late.
_SCHEDULE_STALE_AFTER = timedelta(hours=1)

# A ready time must have been stable for this long before the scheduler may act on it.
#
# The datetime picker commits on every part. Setting the time first commits it with
# today's date assumed, and on 24.09.2026 that read as "22:00 tonight": the scheduler saw
# a start already in the past, fired within five seconds, and pushed the thermostat to
# 39 - while the user was still typing the date. The entity's own debounce is a few
# seconds and cannot cover a person taking half a minute over two fields. Ninety seconds
# after the last change is short enough not to feel broken for a deliberate "start now"
# and long enough that a half-entered value never reaches the heater.
#
# Only the trigger waits. The Heat schedule start sensor shows the plan immediately, and
# a value restored at startup counts as settled - it was set long before.
_SCHEDULE_SETTLE_S = 90

# Soft start: the circulation pump must be running before the heater is commanded.
# The spa refuses to heat without flow, and the MSpa Link app never issues a bare
# heater-on — it starts the pump first.  Our climate entity, the heater switch, the
# set_heater service and the scheduler all could, so the ordering is enforced in
# set_feature_state, the one point they all pass through.
#
# The command ack confirms the cloud accepted it, not that water is moving, so a
# short settle follows.  The API throttle already spaces consecutive commands by
# 0.4 s; this makes the margin explicit and tunable.  Set to 0 to rely on the ack
# alone.
_PUMP_SETTLE_SECONDS = 1.5


_heat_bucket_index = bucket_index      # shared with the sensor via predictor.py
_MIN_HEAT_RATE = 0.05             # °C/h — below this is noise / flat
_MAX_HEAT_RATE = 3.0              # °C/h — above this is an outlier
_EMA_ALPHA = 0.25                 # smoothing factor (lower = slower to adapt)
# Span, in °C, at which a growing-window sample earns the full _EMA_ALPHA. Shorter
# spans earn proportionally less, because they measure proportionally less of the
# bucket they are updating.
_BUCKET_SPAN_FULL_C = 4.0

# A gap this large between water and setpoint defines a genuine heating
# session, as opposed to thermostat cycling near the setpoint (±0.5–1 °C).
# Used to start prediction tracking, to reset the session scalar, and to
# release the readiness latch when the user raises the setpoint.
_NEW_SESSION_DELTA = 2.0          # °C

# How far the water may fall during a heating session before the session stops being a
# measurement of one.
#
# A spa in full heat does not cool itself: something took heat out faster than 2 kW put
# it in, which in practice means the cover is off, or cold water was added, or both.
# Either way what follows is a different tub from the one the session started on.
#
# Measured on 08.10.2026, which is why this exists. A clean run took the tub 28.0 → 38.5
# over nine hours; then it was used, then 150 L at well temperature went in, and the water
# fell to 34.5. The heater never left full heat through any of it, so nothing cancelled the
# session — the only cancellation was on the heater stopping — and when the water finally
# came back to 39.5 at 01:27 the next morning it was recorded as one eighteen-hour heat-up
# to target. That single row took the scored mean absolute error from 63 to 147 minutes and
# drove `prediction_bias` to its 1.1 ceiling, making every later estimate 10% pessimistic.
#
# 1.0 °C, because the reading is quantised to 0.5 and thermostat overshoot is one step of
# it. Two steps down while the heater is at full output is not something the spa does to
# itself. The band window already applies this test to its own spans — see
# `_window_looks_unmeasurable` — and this is the same rule at session scale, which was the
# gap: a session could span a soak and a refill while every individual band inside it was
# correctly discarded.
_SESSION_DROP_C = 1.0

# The settle guard: both must be met before a partial span is trusted.
#
# Written for a plan that recomputed the ETA at every 0.5 °C crossing, and measured
# against that over the four recorded sessions in analysis/settle_time.py — replanning
# converges to 0 min at the finish where holding carries its opening error all the way
# in (10 min mean, 35 on the worst session), while before the settle point the opposite
# is true, because a recompute from a partial span is badly wrong and the opening
# crossings measure band position rather than heating.
#
# It no longer gates the live ETA. ShadowPlan owns that, revises only at band edges
# where the elapsed time is fact, and is returned before this guard is consulted (see
# sensor.py). Two uses remain: nulling `progress_deviation` until a deviation measures
# heating rather than band position, and the fallback ETA for a session whose plan was
# cancelled, which does still recompute from the anchor.
#
# Note it is a one-shot gate — once both are past it stays true for the session — and
# that a session starting below the cold bucket passes it well before its first band
# edge at 20 °C, so it has already fallen away by the time anything can revise.
_PLAN_SETTLE_MINUTES = 90.0
_PLAN_SETTLE_DEGREES = 1.5

# How far the water may cool below the temperature at which it latched before
# "Ready" is withdrawn.  The latch advertises "still warm enough to use
# without waiting"; once the water has given up this much heat that claim is
# no longer credible, however the thermostat happens to be set.  Larger than
# _NEW_SESSION_DELTA so a lowered thermostat followed by ordinary cycling
# doesn't withdraw Ready prematurely.
_LATCH_COOL_OFF = 3.0             # °C

# How long the thermostat must hold a new value before the plan is rebuilt for it.
# The spa is polled once a second after a user action, so a dial turned from 38 to 39.5
# reports every value in between; acting on each would discard the session measurement
# over and over. A minute covers turning a dial, and is short enough that a deliberate
# change still appears while you are looking at the card.
_TARGET_SETTLE_S = 60

# Full-heat mode: the device reports heat_state 3 while actually heating
# (0 = off, 2 = preheat).  Rate sampling and prediction tracking both key off
# this so they start and stop on the same signal.
_HEAT_STATE_FULL = 3
# Observed values for the `heat_state` field.  4 is the resting state, confirmed by
# correlating a whole recorded cool-down against it; 2 precedes 3 on every heat-up.
_HEAT_STATE_NAMES = {0: "off", 1: "idle", 2: "preheat", 3: "heating", 4: "standby"}

# Reported water temperature is quantised to this step, so a reading is only ever
# accurate to half of it.
_TEMP_BAND_C = 0.5

# How long an anchor may be extrapolated from, as a multiple of the time one band
# should take at the rate being extrapolated.
#
# `extrapolate_within_band` projects from the crossing that entered the band and clamps
# the result to one band, and the clamp reads as a safety margin. It is not one. Once the
# projection saturates, the model expected a crossing that has not arrived — and the
# longer it sits at the edge the more confident it looks, because a clamped number
# carries no sign of how long it has been clamped.
#
# Measured on 10.09.2026: the water crossed *down* through 18.5 at 02:39 and the reading
# then sat there all day. At 18:50, when the heater fired, the extrapolation was still
# projecting that 02:39 cooling rate — sixteen hours and twenty-four minutes on, of which
# thirteen were spent saturated — and returned the band floor, 18.0. The water crossed
# *up* through 19.0 thirteen minutes later, so the true temperature at handover was about
# 18.9. The plan was built on a position 0.9 °C too cold and stayed built on it.
#
# A plain age cap was tried first and is wrong. Crossings during a genuine cooling dwell
# are around three hours apart (17:27, 20:54, 23:53, 02:39 on 09-10.09.2026), so any cap
# short enough to catch sixteen hours also fires inside an ordinary dwell — putting back
# the lump the extrapolation exists to remove. What separates the two cases is not
# elapsed time but how far past its own prediction the model has run, which is why this
# is a multiple of the band-crossing time rather than a constant.
#
# At 3x: a 0.166 °C/h cooling dwell is trusted for nine hours and 10.09 is still caught
# with most of a factor of two to spare; a heat-up at 1.14 °C/h is trusted for 79 minutes
# against crossings every twenty-five to thirty. 2x was tried and is too tight at the
# heating end, where a 45-minute gap between crossings is ordinary.
#
# Past the cap the fallback is the reported reading, like every other guard in
# `scheduling_temp`. The reading is biased by up to half a band in whichever direction
# the water was last moving, and the band centre would be the unbiased choice; the
# reading wins anyway because it keeps all six guards answering the same way, and a
# guard that invents a number no other guard invents is harder to reason about than a
# quarter-degree of bias.
_ANCHOR_MAX_AGE_BANDS = 3.0

# Maps coordinator _pending_changes keys (transformed names) to their raw API
# command dict keys.  Used to prune _pending_raw_command incrementally as each
# pending change is confirmed, so that a retry payload never re-sends fields
# that were already acknowledged by the spa.
_PENDING_TO_RAW_KEY: dict[str, str] = {
    "heater": "heater_state",
    "filter": "filter_state",
    "jet": "jet_state",
    "ozone": "ozone_state",
    "uvc": "uvc_state",
    "bubble": "bubble_state",
    "bubble_level": "bubble_level",
    "target_temperature": "temperature_setting",
    "temperature_unit": "temperature_unit",
}

# Status payload keys that are explicitly restructured/renamed in transformed_data.
# All other keys from the payload are passed through verbatim.
_STRUCTURED_STATUS_KEYS = frozenset({
    "water_temperature", "temperature_setting",
    "heater_state", "filter_state", "bubble_state",
    "jet_state", "ozone_state", "uvc_state",
    "bubble_level", "fault",
})

def _read_weather_condition(hass: HomeAssistant, entity_id: str | None) -> str | None:
    """The weather entity's own state, e.g. "sunny", "cloudy", "rainy".

    Separate from `_read_weather_entity` rather than a third element of its tuple: that
    contract is read in two places and asserted in tests, and this is recorded for a
    question nobody is answering yet. Nothing consumes it — see `_record_band_observation`
    for why it is kept at all.
    """
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable", ""):
        return None
    return str(state.state)


def _read_weather_entity(hass: HomeAssistant, entity_id: str | None) -> tuple[float | None, float | None]:
    """Read temperature (°C) and wind speed (m/s) from a HA weather entity.

    Returns (temp_celsius, wind_m_s).  Either value is None when unavailable.
    Normalises temperature and wind speed to SI units regardless of the HA
    unit system, so the Gaussian kernel uses consistent scales.
    """
    if not entity_id:
        return None, None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable", ""):
        return None, None

    attrs = state.attributes

    # --- Temperature → °C ---
    temp = attrs.get("temperature")
    if temp is not None:
        try:
            temp = float(temp)
            unit = attrs.get("temperature_unit", "°C")
            if unit in ("°F", "F"):
                temp = (temp - 32) * 5 / 9
        except (ValueError, TypeError):
            temp = None

    # --- Wind speed → m/s ---
    # Prefer wind_gust_speed over wind_speed: gusts disrupt the thermal
    # boundary layer around the cover more aggressively than steady wind,
    # making them the dominant driver of convective heat loss.
    # Falls back to wind_speed when gust data isn't provided by the integration.
    raw_wind = attrs.get("wind_gust_speed") or attrs.get("wind_speed")
    wind = None
    if raw_wind is not None:
        try:
            wind = float(raw_wind)
            unit = attrs.get("wind_speed_unit", "m/s")
            if unit in ("km/h", "kph"):
                wind = wind / 3.6
            elif unit in ("mph",):
                wind = wind * 0.44704
            elif unit in ("kn", "knot", "knots"):
                wind = wind * 0.514444
            # "m/s" needs no conversion
        except (ValueError, TypeError):
            wind = None

    return temp, wind



# How much of a completed run's measured lift to adopt. Slow, because the lift is the
# one quantity that should not move: a refill does not change it, so a sample far from
# the carried value is more likely to be a bad run than a changed spa.
_LIFT_ALPHA = 0.25

# Longer than this between polls is not an interval, it is an outage or a restart. The
# weather in the middle of it was never observed, so it is left out of the interval mean
# rather than having the last reading stretched across it.
_CROSSING_MAX_POLL_GAP_S = 3600.0

# And longer than this between two 0.5 °C boundaries is not a slow band, it is two
# different heating stretches with the heater off in between. Two hours across half a
# degree is 0.25 °C/h — a stalled heater rather than a cold night, which this spa crosses
# at 0.95 °C/h at worst. Used when rebuilding a window from the log after a restart: the
# log is a rolling record and holds the run before this one too, and splicing them would
# measure a rate across the gap between them.
_CROSSING_MAX_INTERVAL_S = 7200.0

# How many crossing rows to keep. At forty crossings a run and a couple of runs a week
# this is roughly three months — enough to settle whether UV and wind matter, which is
# the question it is being kept for, and small enough that the file stays trivial.
_CROSSING_LOG_MAX = 1000

# How many rows to keep when the diagnostic log is off. Restoration reads at most one
# run's worth and stops at the first fall or long gap, so this only has to span the run
# in progress — _NOWCAST_CROSSINGS_MAX is that bound, and matching it means a restart
# costs nothing whether the log is on or off.
_CROSSING_LOG_KEEP_OFF = 400

# How long the circulation pump must have been running before the heater engaged for the
# tub to count as already mixed.
#
# The settle gate exists because the probe sits in the pump housing and reads unmixed
# water. With the pump stopped that is severe: after the 07.10 power cut, nine hours
# idle, the first band ran 4.945 C/h against a settled 1.0 -- 350% out. With the pump
# running thirteen hours beforehand on 15.10 the same band ran 32% out and the excess was
# gone by the fourth. So circulation does not remove the opening transient, but it is the
# difference between one that must be waited out and one that can be dropped.
_PREMIXED_PUMP_MINUTES = 30.0

# Crossings of a run to retain. Uncapped in practice -- the window uses the whole run --
# but a bound in case a run never finishes.
_NOWCAST_CROSSINGS_MAX = 400

def _read_weather_extras(hass: HomeAssistant, entity_id: str | None):
    """UV index, wind and gust from a weather entity, for the record only.

    Returns `(uv_index, wind_m_s, gust_m_s)`, any of them None when absent. Separate
    from `_read_weather_entity` rather than widening its tuple: that contract is read in
    two places and asserted in tests, and nothing here is consumed by any model.

    Solar gain and wind are deliberately not modelled — both are suspected to matter and
    neither is understood well enough to include. These are written into every crossing
    so that in a few weeks the question can be settled against data rather than guessed
    at now. UV index rather than cloud cover, because it is closer to the energy actually
    arriving; wind and gust kept apart, because it is not known which one correlates.
    """
    if not entity_id:
        return None, None, None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable", ""):
        return None, None, None
    attrs = state.attributes

    def _wind(raw):
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        unit = attrs.get("wind_speed_unit", "m/s")
        if unit in ("km/h", "kph"):
            return value / 3.6
        if unit == "mph":
            return value * 0.44704
        if unit in ("kn", "knot", "knots"):
            return value * 0.514444
        return value

    try:
        uv = float(attrs["uv_index"])
    except (KeyError, TypeError, ValueError):
        uv = None
    return uv, _wind(attrs.get("wind_speed")), _wind(attrs.get("wind_gust_speed"))

def _round_or_none(value, digits: int = 1):
    """Round where there is something to round. Estimates are legitimately absent."""
    return None if value is None else round(float(value), digits)


# Below this a session is a cancelled plan or a spurious trigger rather than a heat-up,
# and its error says nothing about any model. The record on 30.08 held three: two of
# 3.4 and 41.7 minutes against estimates near 680, and one that finished in 0.0.
_MIN_SCOREABLE_MINUTES = 60.0


def _newton_params(fit):
    """The two parameters an estimate was made with, rounded for a stored record.

    Kept with the session rather than only on the sensor because the fit moves: a
    retrospective run months later would otherwise score every past session against
    today's parameters and learn nothing about how the model behaved at the time.
    """
    if not fit:
        return None
    return {
        "tau_h": round(fit["tau_h"], 2),
        "asymptote_lift_c": round(fit["asymptote_lift_c"], 2),
        "n": fit["n"],
    }


def _error_against(estimate, actual_minutes):
    """Minutes the estimate was out by: positive is late, negative early."""
    if estimate is None or actual_minutes is None:
        return None
    return round(float(actual_minutes) - float(estimate), 1)


class MSpaUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from MSpa Hot Tub."""

    # The thermal model's state, declared on the class as well as set in __init__.
    #
    # The class-level defaults are not decoration. Several test fixtures build a
    # coordinator with `object.__new__` and populate it by hand, deliberately, to
    # exercise the learning without an event loop — and every attribute added to
    # __init__ has historically broken all of them at once until each fixture was
    # found and edited. Declaring immutable defaults here means a new instance
    # attribute cannot silently become thirty-four failures again.
    _thermal_fallback_active: bool = False
    # None, not [], and deliberately. A mutable class default is shared by every
    # instance, so the fixtures that build coordinators with object.__new__ would all
    # append to one list — which is exactly what happened, and what the tests caught.
    _thermal_points: list | None = None
    # Crossings of the chord being measured, oldest first. Same reasoning as above.
    _thermal_chord: list | None = None
    _thermal_crossings_seen: int = 0
    _thermal_hot_rejects: int = 0
    scheduled_ready_set_at: datetime | None = None
    _thermal_hold_finish: datetime | None = None
    _thermal_hold_target: float | None = None
    thermal_a: float | None = None
    thermal_tau_h: float | None = None
    thermal_a_n: int = 0
    thermal_tau_n: int = 0
    # The nowcast's own state. The collections are None, not [], for the reason above;
    # the methods that use them treat None as empty.
    _nowcast_crossings: list | None = None
    _nowcast_mixed: bool = False
    _nowcast_premixed: bool = False
    _nowcast_drop_next: bool = True
    _nowcast_settled_at: int = 0
    _nowcast_last_at: datetime | None = None
    nowcast_lift_c: float | None = None
    nowcast_lift_n: int = 0
    _run_lift_c: float | None = None
    _cross_air_sum: float = 0.0
    _cross_air_secs: float = 0.0
    _cross_uv_sum: float = 0.0
    _cross_uv_secs: float = 0.0
    _cross_wind_sum: float = 0.0
    _cross_gust_sum: float = 0.0
    _cross_wind_secs: float = 0.0
    _cross_meas_sum: float = 0.0
    _cross_meas_secs: float = 0.0
    _cross_air_start: float | None = None
    _cross_last_mono: float | None = None
    ambient_temp: float | None = None
    ambient_wind: float | None = None
    measured_outdoor_temp: float | None = None
    ambient_uv: float | None = None
    ambient_gust: float | None = None
    ambient_wind_steady: float | None = None
    _dev_options: dict = {}
    _dev_options_loaded: bool = False
    _crossing_store = None
    _crossing_log: list | None = None
    _crossing_log_loaded: bool = False
    _crossing_log_dirty: bool = False
    _idle_prev_temp: float | None = None
    _idle_prev_mono: float = 0.0

    def __init__(self, hass: HomeAssistant, config_entry: Dict[str, Any]) -> None:
        """Initialize."""
        # Obfuscate sensitive data for logging
        def obfuscate_value(key, value):
            if key == "password":
                return "***"
            elif key == "account_email" and value:
                parts = value.split("@")
                if len(parts) == 2 and parts[0]:
                    return f"{parts[0][:3]}***@{parts[1]}"
                return "***"
            return value

        safe_data = {k: obfuscate_value(k, v) for k, v in config_entry.data.items()}
        _LOGGER.debug(f"MSpaUpdateCoordinator initializing {safe_data}")
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.config = config_entry.data
        self.account_email = self.config["account_email"]
        self.password = self.config["password"]  # Already MD5 hashed
        self.region = self.config.get("region", "ROW")  # Default to ROW for safety

        self._last_data = {}
        self.bluetooth_status: dict | None = None
        # When the spa last answered. Persisted, so the connectivity sensor can still
        # say how long it has been gone after a restart that happened mid-outage.
        self.last_seen_utc = None
        self.api = MSpaApiClient(
            hass=hass,
            account_email=self.account_email,
            password=self.password,
            coordinator=self,
            region=self.region,
            device_id=self.config.get("device_id"),
        )
        self._rapid_poll_until = None  # Timestamp when to stop rapid polling
        self._external_change_until = None  # Timestamp when to stop external-change polling
        self._pump_reassert_until = None  # Deadline for the post-heat pump watch
        self._pending_changes = {}  # Track expected changes (transformed keys)
        self._pending_raw_command = {}  # Raw API payload for retrying unconfirmed commands
        self._command_retry_count = 0  # Number of retries attempted for current command
        self._last_heat_state = None  # Track heat state changes
        self._last_is_online = None  # Track power on/off transitions
        self._saved_state = {}  # Store state before power off for restoration
        self._last_snapshot = {}  # Store last known state for change detection
        self._last_state_change_time: float = 0.0  # monotonic time of last detected state change
        self._power_cycle_detected = False  # Flag to track if we just detected a power cycle

        # Computed heating rate tracking (°C / hour, exponential moving average).
        # Updated on every poll where the heater is in full-heat mode (heat_state == 3)
        # and at least _MIN_RATE_SAMPLE_HOURS have elapsed since the last valid sample.
        # Outliers (caused by adding hot/cold water, sensor noise etc.) are rejected.
        self.computed_heat_rate: float | None = None  # °C/h, None until enough data
        self._rate_last_temp: float | None = None     # °C at the window anchor
        self._rate_prev_temp: float | None = None     # °C at the previous poll
        # The bucket's value when the current growing window opened.  Nested samples
        # recompute from this rather than compounding on each other — see the bucket
        # write in _track_heating_rate.
        # Ambient accumulated across the current measuring window, so an observation can
        # carry the mean conditions of the traverse rather than a snapshot at its start.
        # A band can take five hours; the weather moves over that.
        self._window_amb_sum: float = 0.0
        self._window_amb_n: int = 0
        self._window_wind_sum: float = 0.0
        self._window_wind_n: int = 0
        # Sun on the cover across the window, as a 0-1 index. Accumulated on the same
        # footing as ambient because it belongs in the same regression: solar reaches the
        # water through the insulation, not past it, so it acts as a lift on the outdoor
        # temperature the cover sees rather than as a heat path of its own.
        self._window_solar_sum: float = 0.0
        self._window_solar_n: int = 0
        # Set if anything happened during this window that makes the rate unmeasurable.
        self._window_disturbed: bool = False
        # Full-band traverses, each a clean (water span, mean ambient, realised rate)
        # observation. Kept to learn how much the weather moves each band's rate, which
        # is currently a hard-coded guess per band.
        self._band_observations: list[dict] = []
        # Running least-squares sums, one set per band, kept for the life of the spa.
        #
        # The observations above are bounded and will start forgetting after a few
        # months. These do not: five numbers per regressor recover the exact
        # least-squares fit over every traverse ever recorded, at constant storage. The
        # bounded list stays for offline analysis and for trying a different model later;
        # the fit the integration uses comes from here.
        #
        # Both regressors are accumulated. `amb` fits the form the code already applies,
        # rate = a + b x ambient, from which the existing sensitivity falls out. `delta`
        # fits rate against the water/air gap, which is the physical quantity — loss
        # scales with it — and is what a Newton's-law model would want. Keeping both
        # costs ten numbers per band and avoids discovering in the spring that the wrong
        # one was accumulated.
        self._band_stats: dict = {}
        self._bucket_base_value: float | None = None
        self._rate_last_time: float | None = None     # monotonic seconds at last sample
        # True while the rate anchor is phase-uncertain: the temperature reports
        # in 0.5 °C bands, so at heater-on the water sits at an unknown position
        # inside its band.  The FIRST crossing after heater-on measures that
        # random phase, not the heating rate (it reads ~2x fast on average), so
        # it re-anchors only; learning starts from the second crossing.
        self._rate_first_step: bool = False

        # Per-temperature-bucket heating EMAs for improved long-range accuracy.
        # Bucket 0: T < 30°C  (cold water, minimal thermal losses — fastest)
        # Bucket 1: 30 ≤ T < 37°C
        # Bucket 2: T ≥ 37°C  (near setpoint, highest losses — slowest)
        # Each bucket is updated only by observations made in that temperature
        # range, so predictions integrate the actual observed slow-down curve.
        self.heat_rate_buckets: list[float | None] = [None, None, None]

        # The same three rates, each restated as the rate that band would run at
        # AMBIENT_REF_C. Learned in parallel and not yet used for anything the user sees:
        # this is the shadow of the bucket model against itself, scored the same way the
        # physical model is, so the normalisation is adopted on evidence rather than on
        # the argument that it ought to help. See predictor.normalise_rate.
        self.heat_rate_buckets_norm: list[float | None] = [None, None, None]
        self._bucket_base_value_norm: float | None = None

        # Session-level ambient condition scalar.
        # Reset to 1.0 at the start of each genuine heating session (delta > 2°C).
        # Updated from the *first bucket* to receive observations in each session
        # (whichever bucket that is — not hardcoded to bucket-0), comparing
        # observed rate vs the stored base rate for that bucket.  Applied to
        # bucket predictions for segments not yet observed this session so that
        # a cold/warm day is reflected immediately across the whole estimate.
        self._session_scalar: float = 1.0
        self._session_scalar_bucket: int | None = None  # which bucket drives the scalar this session
        self._session_fresh_buckets: set[int] = set()   # buckets that received data this session
        self._heat_was_active: bool = False  # previous-poll heater state

        # Computed passive cooling rate (°C/h, stored positive).
        # Sampled when the heater is off and water temperature is actually dropping.
        self.computed_cool_rate: float | None = None  # °C/h, None until enough data
        self._cool_last_temp: float | None = None     # °C at last accepted sample
        self._cool_first_step: bool = False           # phase-uncertain anchor guard
        self._cool_last_time: float | None = None     # monotonic seconds at last sample

        # Persist learned rates across reloads / HA restarts.
        device_id = self.config.get("device_id", "unknown")
        self._rates_store = Store(hass, version=1, key=f"{DOMAIN}_rates_{device_id}")
        self._rates_loaded = False  # load once on first poll

        # Anchor for time-to-target sensors.
        # Set whenever water_temperature or target_temperature changes so both
        # sensors can count down to a fixed future timestamp between temp steps.
        # UTC datetime full-heat mode last engaged, or None while not heating.  The
        # ETA measures elapsed heating from here when it is later than the anchor: the
        # anchor records when the temperature last *changed*, which during a
        # cool-down is a cooling transition and says nothing about heating progress.
        self.heating_since: datetime | None = None
        # UTC datetime the circulation pump last started, or None while it is off.
        # An anchor recorded before this describes stagnant water in the pump housing
        # rather than the tub, so it cannot be extrapolated from.
        self.circulating_since: datetime | None = None
        self._last_schedule_failure: str | None = None   # dedupes the failure log
        self.temp_anchor_time: datetime | None = None    # UTC datetime of last temp/target change
        self.temp_anchor_temp: float | None = None       # water_temp at that moment
        # Direction of the crossing that set the anchor: True warming, False cooling.
        # Taken from the observed reading change rather than from heater state, because
        # water keeps moving after the heater stops and can warm with it off.
        self.temp_anchor_rising: bool | None = None
        # The raw reading the anchor was derived from.  Change detection has to compare
        # readings with readings: temp_anchor_temp is a band *midpoint*, so comparing a
        # reading against it never matches and the anchor would re-fire every poll.
        self._anchor_prev_reading: float | None = None
        # Private rate curve for the displayed ready time, recalibrated against today's
        # actual heating and discarded when the session ends.  Never feeds the stored
        # buckets, which the scheduler plans from.
        self._shadow: ShadowPlan | None = None
        self.temp_anchor_target: float | None = None     # target_temp at that moment

        # Shared hysteresis flag for the time-to-target sensors.
        # Deactivates when within _NEAR_TARGET_DEACTIVATE of target;
        # reactivates only when _NEAR_TARGET_ACTIVATE away, preventing flicker.
        # Setpoint the plan is built for, and the one waiting to become it.  See the
        # settle in _async_update_data: the dial reports every value it passes through.
        self._settled_target: float | None = None
        self._pending_target: float | None = None
        self._pending_target_at = datetime.now(timezone.utc)
        # Target as seen by the readiness latch last poll, to tell a spa that heated to
        # its setpoint from a setpoint lowered onto the spa.
        self._latch_target: float | None = None

        self.near_target: bool = False
        # Latched True on the False→True transition of near_target (spa first reaches
        # temperature).  Cleared ONLY when the user sets a new scheduled_ready_at.
        # Never cleared automatically by temperature changes — the spa staying warm
        # between sessions must not re-arm predictions.
        self.ready_latched: bool = False
        # Water temperature when the latch was set (peak while at target).  The
        # cool-off release measures against this, so "Ready" is withdrawn once
        # the spa is no longer as warm as it was when it arrived.
        self.ready_latched_temp: float | None = None
        # The thermal model's two parameters. `A` is the heater against the thermal
        # mass; `tau` the time constant of the loss. They are learned separately and at
        # different speeds because they describe different things — see
        # docs/thermal-model.md. None until the first observation, at which point the
        # seed is replaced outright rather than blended towards.
        self._thermal_fallback_active = False
        self._thermal_points: list[tuple[float, float]] = []
        self._thermal_chord: list[tuple[float, float, float | None]] = []
        self._thermal_crossings_seen: int = 0
        self._thermal_hot_rejects: int = 0
        self._thermal_hold_finish: datetime | None = None
        self._thermal_hold_target: float | None = None
        self.thermal_a: float | None = None
        self.thermal_tau_h: float | None = None
        self.thermal_a_n: int = 0
        self.thermal_tau_n: int = 0

        self.scheduled_ready_at: datetime | None = None  # set by MSpaScheduledReadyAt entity
        self.scheduled_ready_set_at: datetime | None = None  # when it last changed; None = settled
        # Target temperature the scheduler should heat to.  Exposed as a number entity
        # so the user can adjust it from the device panel without entering options.
        self.schedule_target_temp: float = float(
            config_entry.options.get(CONF_SCHEDULE_TARGET_TEMP, DEFAULT_SCHEDULE_TARGET_TEMP)
        )
        # True once the autonomous heat-start command has been sent for the current
        # schedule.  Prevents re-triggering on every poll.  Reset when schedule clears.
        self._schedule_triggered: bool = False
        # Last computed autonomous start time, tracked only to log meaningful shifts
        # in the planned start as outdoor conditions change while waiting.
        self._last_computed_start_at: datetime | None = None
        self._newton_fallback_active = False

        # ---- the nowcast -----------------------------------------------------
        # The run's own 0.5 °C crossings, oldest first, and whether the tub has mixed.
        # This is the whole input to the live estimate: no learned rate, no bias, no
        # session scalar, nothing from another day except the one carried lift.
        self._nowcast_crossings: list[nc.Crossing] = []
        self._nowcast_mixed: bool = False
        # Whether the tub was already circulating when the heater engaged, and whether
        # the next crossing is the one to discard. See record_nowcast_crossing.
        self._nowcast_premixed: bool = False
        self._nowcast_drop_next: bool = True
        # How many crossings the run had when the window became usable. The measurement
        # window grows from there and never reaches back past it.
        self._nowcast_settled_at: int = 0
        # The asymptote lift, `A * tau`. The only constant carried in, and the only one
        # that can be: four crossings cannot measure both parameters. It is also the
        # only one a refill does not disturb — see nowcast.py.
        self.nowcast_lift_c: float | None = None
        self.nowcast_lift_n: int = 0
        # The lift this run is projecting with, snapshotted at its first crossing.
        self._run_lift_c: float | None = None
        # Conditions accumulated over the interval between crossings, time-weighted on
        # the poll interval rather than counted per poll, so a slow cold hour outweighs
        # a quick warm one.
        self._cross_air_sum: float = 0.0
        self._cross_air_secs: float = 0.0
        self._cross_uv_sum: float = 0.0
        self._cross_uv_secs: float = 0.0
        self._cross_wind_sum: float = 0.0
        self._cross_gust_sum: float = 0.0
        self._cross_wind_secs: float = 0.0
        self._cross_meas_sum: float = 0.0
        self._cross_meas_secs: float = 0.0
        self._cross_air_start: float | None = None
        self._cross_last_mono: float | None = None
        self.ambient_uv: float | None = None
        self.ambient_gust: float | None = None
        self.ambient_wind_steady: float | None = None
        # The crossing log: its own store, written only when a crossing completes.
        # Deliberately not the rates store, which is rewritten on every poll — a
        # thousand-row log there would mean rewriting about a hundred kilobytes every
        # thirty seconds, some 300 MB a day onto the Pi's storage. This is about fifty
        # writes a day. And it has to be persisted here at all because the recorder
        # purges states after `purge_keep_days` and keeps only hourly statistics after
        # that, which destroys the crossing *times* — the one quantity the whole method
        # rests on.
        # One compact JSON object per line (JSON Lines), written here rather than
        # through Store. Store pretty-prints and gives no way not to, which turns a
        # thousand rows into fifteen thousand lines and makes the file something you
        # open in an editor instead of something you grep, tail or feed to awk. The
        # whole point of the log is being read by hand months later.
        self._crossing_path = hass.config.path(
            ".storage", f"{DOMAIN}_crossings_{device_id}.jsonl")
        # The old pretty-printed Store, kept only to migrate what it already holds.
        self._crossing_store = Store(
            hass, version=1, key=f"{DOMAIN}_crossings_{device_id}")
        self._dev_options: dict = {}
        self._dev_options_loaded = False
        self._crossing_log: list[dict] = []
        self._crossing_log_loaded = False
        self._crossing_log_dirty = False
        # The cooling recorder's own previous crossing. Separate from the heating
        # path's: a rate derived across the two would span the end of a run.
        self._idle_prev_temp: float | None = None
        self._idle_prev_mono: float = 0.0
        self._nowcast_last_at: datetime | None = None
        # Hourly forecast as [(utc datetime, °C)], refreshed on a throttle. See
        # _refresh_forecast for why this is fetched rather than read off an attribute.
        self._forecast_rows: list = []
        self._forecast_fetched_at: float | None = None
        self._forecast_next_at: float | None = None
        self._forecast_failed = False
        self._forecast_failures = 0
        self.schedule_ambient: float | None = None
        self.schedule_ambient_kind: str | None = None
        self.measured_outdoor_temp: float | None = None
        self._session_air_sum: float = 0.0
        self._session_air_n: int = 0
        self._session_air_dark_sum: float = 0.0
        self._session_air_dark_n: int = 0
        # "hourly", "twice_daily", "daily", or None. Recorded because it decides how
        # much an averaged window can mean.
        self.forecast_resolution: str | None = None

        # Current ambient conditions read from optional weather sensors.
        # None until the first successful sensor read.
        self.ambient_temp: float | None = None
        self.ambient_wind: float | None = None

        # Learned baseline outdoor temperature under which the heating rates were
        # observed.  Slow EMA updated on each accepted heat-rate sample.  Used by
        # the ambient correction to know what "normal" outdoor conditions look
        # like for this spa, so colder-than-baseline nights slow the estimate.
        self.ambient_baseline: float | None = None
        self.ambient_condition: str | None = None

        # Prediction accuracy tracker.  Records the initial estimate at the
        # start of a big heating session and compares it to the actual elapsed
        # time when the target is reached.  Results are logged at INFO level
        # (grep for "PREDICTION_RESULT") and the last 10 are persisted in the
        # rates store under the key "prediction_history".
        self._prediction: dict | None = None   # active prediction (see _start_prediction)
        self._prediction_history: list[dict] = []  # last 10 completed predictions

        # Historical bias correction for heating predictions.
        # Derived from average error_percent in prediction_history.
        # A value > 1.0 means predictions have been too optimistic (actual > estimated).
        # Learned on every finished session and applied to none of them.
        #
        # It predates the per-band correction for outdoor temperature and was the
        # catch-all for the same thing: conditions today differ from the conditions the
        # rates were learned in. Temperature is most of that, and the ambient correction
        # now does it explicitly, per band, with a mechanism — so the bias became a
        # second blind correction for a cause already being corrected.
        #
        # It also cannot tell a systematic error from a strange session, and was fed by
        # exactly the sessions it could not interpret. Across the seven real sessions in
        # the record on 30.08, mean absolute error was 44.2 minutes raw and 60.4 minutes
        # with the bias applied: on the four where the raw model was almost exact
        # (+2.3, -2.1, -0.3, +5.8 minutes) the bias added 60, 25, 15 and 75 minutes of
        # error. One anomalous run on 25.08 — 1.264 °C/h average, faster than any rate
        # the spa has ever learned — dragged it from 0.96 to 0.90, and the next accurate
        # session paid 75 minutes for it.
        #
        # Kept and measured rather than deleted, so the decision rests on finished
        # sessions rather than on this argument. `estimated_minutes_biased` records what
        # it would have said; `bias_evaluation` in the store scores it. Applying it again
        # is one line in HeatPredictor.from_coordinator.
        self.prediction_bias: float = 1.0

        # Extended device detail fetched once on init from /api/device/detail/
        self.device_detail: dict = {}

    @staticmethod
    def _plan_abandoned(prediction: dict | None, new_target) -> bool:
        """True when the setpoint has left the target this plan was made for.

        Extracted so a test can ask the question directly. `_update_near_target` was
        pulled out of `_async_update_data` for the same reason and it was the right
        call: the hand-written copy in the tests drifted from the real block and three
        tests went on passing against a rule the coordinator no longer applied.

        Unknowns answer "not abandoned", so a missing reading can never discard a
        session's measurement — the timing guard on the caller still applies.
        """
        if prediction is None:
            return False
        planned = prediction.get("target_temp")
        if planned is None or new_target is None:
            return False
        try:
            return abs(float(new_target) - float(planned)) >= _TEMP_BAND_C
        except (TypeError, ValueError):
            return False

    def bias_evaluation(self) -> dict:
        """Score the bias against the estimates it is no longer applied to.

        Reported over two sets. `all` is every scoreable session in the record, and
        `instrumented` is only those carrying a physical-model estimate — which is the
        set worth trusting, because the runs before that were made while the
        instrumentation was still being built and their conditions are not comparable.
        Both are given rather than one, so the choice of set is visible instead of
        buried here.
        """
        out = {"bias": round(self.prediction_bias, 4)}
        for label, rows in (
            ("all", [r for r in self._prediction_history
                     if (r.get("actual_minutes") or 0) >= _MIN_SCOREABLE_MINUTES]),
            ("instrumented", [r for r in self._prediction_history
                              if (r.get("actual_minutes") or 0) >= _MIN_SCOREABLE_MINUTES
                              and r.get("estimated_minutes_newton") is not None]),
        ):
            applied, shadow, newton, normed = [], [], [], []
            for r in rows:
                if r.get("error_minutes") is not None:
                    applied.append(abs(r["error_minutes"]))
                if r.get("error_minutes_biased") is not None:
                    shadow.append(abs(r["error_minutes_biased"]))
                if r.get("error_minutes_newton") is not None:
                    newton.append(abs(r["error_minutes_newton"]))
                if r.get("error_minutes_buckets_norm") is not None:
                    normed.append(abs(r["error_minutes_buckets_norm"]))
            out[label] = {
                "sessions": len(rows),
                # What the integration now ships.
                "mean_abs_error_min": _round_or_none(
                    sum(applied) / len(applied) if applied else None, 1),
                # What it would have shipped with the bias applied.
                "mean_abs_error_with_bias_min": _round_or_none(
                    sum(shadow) / len(shadow) if shadow else None, 1),
                "mean_abs_error_newton_min": _round_or_none(
                    sum(newton) / len(newton) if newton else None, 1),
                # The bucket model with its rates normalised to a reference ambient.
                # Scored over its own sessions, which start later than the others —
                # compare it against the same rows, not against the headline figure.
                "mean_abs_error_buckets_norm_min": _round_or_none(
                    sum(normed) / len(normed) if normed else None, 1),
                "sessions_buckets_norm": len(normed),
            }
        return out

    @staticmethod
    def _bias_ratio(record: dict) -> float | None:
        """actual/estimated for one session, or None if unusable for the bias.

        The ratio is taken against the *raw* segmented estimate, not the biased
        one, so the bias converges on the rate model's true error rather than
        chasing its own previous output.
        """
        est    = record.get("estimated_minutes") or 0
        actual = record.get("actual_minutes") or 0
        start  = record.get("start_temp") or 0
        target = record.get("target_temp") or 0

        if (target - start) < BIAS_MIN_DELTA_C:
            return None
        # A session starting below the bucket learning range is not evidence about the
        # bucket model's bias, because most of it was never priced by a bucket. The cold
        # bucket is a chord over 20-30; a fill from 8 °C is that chord extrapolated
        # twelve degrees past its evidence, and the ratio that comes back measures how
        # wrong the extrapolation was, not how wrong the model is.
        #
        # It matters because the bias outlives the session. Folding a fill in transfers
        # its extrapolation error to every ordinary heat-up afterwards, and the effect is
        # one-sided in a way that depends on a bucket nobody has measured down there:
        # across plausible cold-bucket rates the fill's ratio diverges from an ordinary
        # cold start's by -2% to +11%, growing as the bucket rate does.
        #
        # This is the same idea as BIAS_MIN_DELTA_C at the other end — a session has to
        # be one the model actually described before its error means anything.
        if start < HEAT_BUCKET_LEARN_MIN:
            return None
        if est <= 0 or actual <= 0:
            return None
        ratio = actual / est
        if not (BIAS_RATIO_MIN <= ratio <= BIAS_RATIO_MAX):
            return None
        return ratio

    def _apply_bias_sample(self, ratio: float, span_c: float | None = None) -> None:
        """Fold one completed session's accuracy ratio into prediction_bias.

        An incremental EMA, so the bias is monotone with respect to evidence: a
        ratio below the current bias always pulls it down and vice versa.  The
        previous implementation recomputed a weather-weighted mean over the last
        10 sessions on every call, which could move the bias *up* after a session
        that should have lowered it — and changed it on restart with no new data.

        **The step is weighted by how much the session actually measured.** The
        ratio's precision is set by the ±0.25 °C quantisation at each end of the
        span, so a 0.5 °C top-up determines it to about ±50% while a full cold
        start determines it to a few percent. A fixed step treats those as equal
        evidence, which is why a bias of 0.971 survived three consecutive sessions
        whose raw estimates were accurate to +2, −2 and −0 minutes: it was closing
        only 30% of the gap each time and costing 60, 25 and 14 minutes on the way.

        A full-span session now corrects it almost completely in one run, which is
        the point — the bias is a residual on a rate model that currently predicts
        to better than 0.1%, so a precisely measured residual should be believed.
        Extreme ratios are still bounded by BIAS_CLAMP_MIN/MAX rather than by the
        step size, so weighting up does not widen the worst case.
        """
        alpha = BIAS_EMA_ALPHA
        if span_c:
            alpha = BIAS_ALPHA_MAX * min(1.0, abs(span_c) / BIAS_SPAN_FULL_C)
            alpha = max(alpha, BIAS_EMA_ALPHA)      # never slower than before
        updated = self.prediction_bias + alpha * (ratio - self.prediction_bias)
        self.prediction_bias = max(BIAS_CLAMP_MIN, min(BIAS_CLAMP_MAX, updated))

    def _seed_prediction_bias_from_history(self) -> None:
        """Rebuild the bias by replaying stored history through the EMA.

        Used only on the upgrade path, when persisted history exists but no
        persisted bias does.  Replaying in chronological order preserves the
        accumulated learning while applying the current algorithm to it.
        """
        self.prediction_bias = 1.0
        n = 0
        for record in self._prediction_history:
            ratio = self._bias_ratio(record)
            if ratio is not None:
                self._apply_bias_sample(ratio)
                n += 1
        _LOGGER.debug(
            "Prediction bias seeded from %d historical sessions → %.3f",
            n, self.prediction_bias,
        )

    async def _async_update_data(self) -> Dict[str, Any]:
        """Update data via direct function call."""
        try:
            # Use cached status if available
            if self.api._last_status is not None:
                status_data = self.api._last_status
                self.api._last_status = None  # Clear after use
            else:
                status_data = await self.api.get_hot_tub_status()

            connection_type = self.api.connection_type
            self.bluetooth_status = dict(status_data) if connection_type == BLUETOOTH else None
            previous_transport = self._last_data.get("connection_type")
            fault_value = status_data.get("fault", "")
            transformed_data = {
                "connection_type": connection_type,
                "water_temperature": float(status_data.get("water_temperature", 0))/2,
                "target_temperature": float(status_data.get("temperature_setting", 0))/2,
                "heater": "on" if status_data.get("heater_state", 0) else "off",
                "filter": "on" if status_data.get("filter_state", 0) else "off",
                "bubble": "on" if status_data.get("bubble_state", 0) else "off",
                "jet": "on" if status_data.get("jet_state", 0) else "off",
                "ozone": "on" if status_data.get("ozone_state", 0) else "off",
                "uvc": "on" if status_data.get("uvc_state", 0) else "off",
                "bubble_level": status_data.get("bubble_level", 1),
                "fault": fault_value if fault_value else "OK",
            }

            # Pass all remaining payload keys through verbatim so new/changed
            # firmware keys appear immediately as diagnostic sensors.
            for key, value in status_data.items():
                if key not in _STRUCTURED_STATUS_KEYS:
                    transformed_data[key] = value

            self._last_data = transformed_data
            # "Seen" means the spa answered, not merely that the call returned. The
            # cloud keeps serving a payload with is_online False after the unit loses
            # power, which is the exact case the connectivity sensor exists for: on
            # 07.10.2026 a PRCD trip took the heater, the controller and the radio in
            # the same second while the API went on replying.
            if spa_is_online(transformed_data):
                self.last_seen_utc = dt_util.utcnow()
            _LOGGER.debug("Fetched MSpa transformed data: %s", transformed_data)
            if self.api.bluetooth_fallback_enabled and not spa_is_online(transformed_data):
                # A cloud shadow may contain cached states while both radios are unavailable.
                self.update_interval = timedelta(seconds=WIFI_RECHECK_SECONDS)
                return transformed_data

            # Read optional weather entity for ambient-condition bias.
            self.ambient_temp, self.ambient_wind = _read_weather_entity(
                self.hass, self.config_entry.options.get(CONF_WEATHER_ENTITY)
            )
            # The measured air, accumulated across a running session so the forecast it
            # was planned on can be scored against what actually happened outside.
            measured = self.read_outdoor_sensor()
            self.measured_outdoor_temp = measured
            if measured is not None and self._prediction is not None:
                self._session_air_sum += measured
                self._session_air_n += 1
                if self.sun_is_up() is False:
                    self._session_air_dark_sum += measured
                    self._session_air_dark_n += 1
            self.ambient_condition = _read_weather_condition(
                self.hass, self.config_entry.options.get(CONF_WEATHER_ENTITY)
            )
            # Written into every crossing, read by nothing. See _read_weather_extras.
            # `ambient_wind` above is gust-preferred, because that is what the model
            # wants; the log needs the steady wind as well, or its `wind` column is the
            # gust a second time and the question of which one correlates cannot be
            # asked of it.
            self.ambient_uv, self.ambient_wind_steady, self.ambient_gust = (
                _read_weather_extras(
                    self.hass, self.config_entry.options.get(CONF_WEATHER_ENTITY))
            )

            new_temp   = transformed_data.get("water_temperature")
            new_target = transformed_data.get("target_temperature")
            self._update_temp_anchor(new_temp, new_target)
            # Before the session-start block below, so a disturbed session is cancelled
            # and the reheat that follows is started cleanly as the new session it is.
            self._note_session_disturbance(new_temp)

            # --- Prediction accuracy tracking ---
            # Start tracking when a big heating session begins (delta > 2°C).
            # Only start after rates have been loaded from storage to avoid using
            # the unreliable device_heat_perhour fallback on the first poll.
            # Gated on full-heat mode, the same signal the cancellation below
            # uses.  Without it, a setpoint change during rapid polling created
            # and immediately cancelled a prediction on every 1 s poll, because
            # the device drops out of heat_state 3 while it recalculates.
            if (self._rates_loaded
                    and new_temp is not None and new_target is not None
                    and new_target > new_temp
                    and (new_target - new_temp) > _NEW_SESSION_DELTA
                    and transformed_data.get("heat_state") == _HEAT_STATE_FULL
                    and self._prediction is None):
                # Lazy import to reuse the sensor's segmented calculation.
                # One ambient for the whole record, and the same one the live paths
                # use. The scheduler and the Ready at path already price a run with the
                # forecast averaged across it; this block did not, so the estimate that
                # got *scored* was made from the instantaneous reading while the estimate
                # on display was made from the forecast. They were different quantities
                # wearing the same name, and on the 2026-08-28 session they disagreed by
                # an hour — the shadow said 744 minutes, the scored figure 684, the truth
                # 700. Comparing models is meaningless until both are answering the same
                # question, and so is comparing either against what was shown.
                #
                # Applied to every estimate here, not only the physical one. The bucket
                # correction is the same physics through a coarser model: a rate learned
                # in other weather, adjusted for the weather expected across this run.
                # The reading is the last threshold *crossed*, so during heating the
                # true temperature sits between it and half a degree above — about
                # 0.25 °C high on average, and always in the same direction. On the
                # session of 28.08 the record opened at 28.0 and crossed 28.5 two minutes
                # later, so the water was really near 28.47, and that half-band was worth
                # 25 minutes of over-prediction on an eleven-hour run.
                #
                # `scheduling_temp` already extrapolates within the band and the scheduler
                # and the shadow both use it; only this record does not. Recorded rather
                # than adopted for now: this is the number being scored, and changing what
                # it means in the same week as measuring it would leave neither answered.
                _extrap = self.scheduling_temp()
                _open = self.live_ambient_for(new_temp, new_target)
                _open_amb, _open_src = (
                    (_open[0], f"forecast_{_open[1]}") if _open
                    else self.effective_ambient())
                est_minutes = self._compute_heating_minutes(
                    new_temp, new_target, ambient=_open_amb)
                if est_minutes is not None:
                    # Store the raw estimate (without bias) for history tracking.
                    # The bias is derived from raw vs actual, so storing the biased
                    # value would create a feedback loop that erases the correction.
                    # est_minutes is already unbiased — the bias is no longer applied —
                    # so the counterfactual is the multiplication rather than the
                    # division this used to be.
                    raw_minutes = est_minutes
                    biased_minutes = est_minutes * (self.prediction_bias or 1.0)
                    self._prediction = {
                        "start_time": datetime.now(timezone.utc).isoformat(),
                        "start_temp": new_temp,
                        # The high-water mark, watched for the whole session. See
                        # _note_session_disturbance.
                        "peak_temp": new_temp,
                        "target_temp": new_target,
                        # What the integration actually predicts.
                        "estimated_minutes": round(raw_minutes, 1),
                        # And what it would have predicted with the bias applied, which
                        # is a shadow now rather than the shipped figure. Kept under the
                        # same key so a stored history spanning the change stays readable
                        # — the meaning moved, the arithmetic behind the name did not.
                        "estimated_minutes_biased": round(biased_minutes, 1),
                        # The same session priced both ways, so the learned weather
                        # response can be scored against the seed on real finishes.
                        "estimated_minutes_seed_only": _round_or_none(
                            self._heating_minutes_variant(
                                new_temp, new_target, use_fits=False,
                                ambient=_open_amb)),
                        "estimated_minutes_learned": _round_or_none(
                            self._heating_minutes_variant(
                                new_temp, new_target, use_fits=True,
                                ambient=_open_amb)),
                        # And the same session priced by the physical model, from the
                        # fit as it stands before this session contributes anything to
                        # it. None until enough traverses exist to fit, and None again
                        # whenever the model says the target is out of reach — both are
                        # findings, so neither is filled in with a substitute.
                        "estimated_minutes_newton": _round_or_none(
                            self.newton_minutes(new_temp, new_target,
                                                ambient=_open_amb)),
                        # And the same session priced from the normalised buckets. None
                        # until they have been learned, which takes one traverse per band.
                        "estimated_minutes_buckets_norm": _round_or_none(
                            self.normalised_minutes(new_temp, new_target,
                                                    ambient=_open_amb)),
                        "buckets_norm": [
                            round(b, 4) if b is not None else None
                            for b in self.heat_rate_buckets_norm
                        ],
                        "bucket_shape": bucket_shape(self.heat_rate_buckets),
                        # The parameters that estimate was made with, so a retrospective
                        # can tell a model that was wrong from one that had not yet
                        # learned anything.
                        "newton_params": _newton_params(self.newton_fit()),
                        # The same estimate from the in-band extrapolation instead of the
                        # quantised reading, so the half-band bias can be measured rather
                        # than argued about.
                        "start_temp_extrapolated": _round_or_none(_extrap, 2),
                        "estimated_minutes_from_extrapolated": _round_or_none(
                            self.heating_minutes(_extrap, new_target,
                                                 ambient=_open_amb)
                            if _extrap is not None else None),
                        # What the forecast said when the plan was made, to be
                        # scored against the measured mean added when the session closes.
                        "forecast_air_c": _round_or_none(_open_amb, 2),
                        # Which ambient priced that estimate: a live reading, a forecast
                        # mean across the run, or the seasonal baseline standing in for a
                        # weather source that was down. Without it a session planned
                        # during an outage is indistinguishable in the file from one
                        # planned on a good forecast, and the two deserve very different
                        # weight when the model is finally judged.
                        "ambient_source": _open_src,
                        "ambient_c": _round_or_none(_open_amb, 2),
                        "weather_entity": self.weather_entity,
                        "prediction_bias": round(self.prediction_bias, 3),
                        "session_scalar": self._session_scalar,
                        "ambient_temp": self.ambient_temp,
                        "ambient_wind": self.ambient_wind,
                        "ambient_baseline": self.ambient_baseline,
                        # Hot-bucket (near-setpoint) ambient correction at start —
                        # the dominant factor; the others are derivable from
                        # ambient_temp/baseline via ambient_rate_factor().
                        "ambient_factor_hot": round(
                            ambient_rate_factor(2, self.ambient_temp, self.ambient_baseline), 3
                        ),
                        # The rate curve as it stood when the session opened, with the
                        # ambient correction already folded in.  The live ETA integrates
                        # *this* for the duration, so mid-session learning cannot move
                        # an estimate that is already committed: rates learned today
                        # take effect on the next session, not this one.
                        # Frozen from the same ambient as the estimates above, or the
                        # curve the session runs on would disagree with the number it was
                        # promised.
                        "plan_rates": [
                            (b * ambient_rate_factor(i, _open_amb,
                                                     self.ambient_baseline))
                            if b else None
                            for i, b in enumerate(self.heat_rate_buckets)
                        ],
                    }
                    # The thermometer is optional, so its keys are absent rather than
                    # null when there is none. A record full of nulls reads as a sensor
                    # that failed; an absent key reads as one that was never configured,
                    # and a later analysis needs to tell those apart.
                    _measured = self.read_outdoor_sensor()
                    if _measured is not None:
                        self._prediction["measured_air_at_start_c"] = round(_measured, 2)
                        self._prediction["outdoor_sensor"] = self.outdoor_sensor
                    self._session_air_sum = 0.0
                    self._session_air_n = 0
                    self._session_air_dark_sum = 0.0
                    self._session_air_dark_n = 0
                    self._shadow = ShadowPlan(
                        base_rates=self._prediction["plan_rates"],
                        start_temp=new_temp,
                        target=new_target,
                        opening_eta=(datetime.now(timezone.utc)
                                     + timedelta(minutes=est_minutes)),
                        # So the final half degree has something to measure from when
                        # the session starts inside the last band and never crosses an
                        # edge. See ShadowPlan.crossing.
                        start_time=datetime.now(timezone.utc),
                    )
                    buckets_str = "/".join(
                        f"{b:.2f}" if b is not None else "-"
                        for b in self.heat_rate_buckets
                    )
                    _LOGGER.info(
                        "PREDICTION_START: %.1f°C → %.1f°C, raw=%.0f min, biased=%.0f min"
                        " (bias=%.3f, scalar=%.3f, buckets=%s, ambient=%.1f°C %.1f m/s)",
                        new_temp, new_target, raw_minutes, est_minutes,
                        self.prediction_bias, self._session_scalar, buckets_str,
                        self.ambient_temp or 0.0, self.ambient_wind or 0.0,
                    )

            # Finish tracking when near_target is newly reached.
            #
            # near_target is updated later in this same poll, so the value read
            # here is the PREVIOUS poll's.  That matters when the setpoint has
            # just been raised: a prediction created moments ago would be
            # "completed" against a stale near_target from before the change,
            # recording a zero-duration session (observed: 31.5 → 35.0 °C
            # started and finished in the same millisecond, actual 0 min,
            # error -5910280273.8%).  A real session cannot complete inside the
            # minimum sample window, so require at least that much elapsed
            # before a completion is believed.
            # A session that was abandoned did not finish, and must not be recorded
            # as though it had.
            #
            # near_target is measured against whatever the setpoint is *now*, so
            # stopping a heat-up by dropping the thermostat onto the water satisfies it
            # without a degree of progress. Observed 2026-08-20: a run aborted at 30.0 °C
            # by moving the setpoint from 39.5 to 20 was recorded as complete, giving
            # "estimated 669 min, actual 42 min | error -1505.3%" — a plan for a span the
            # spa covered less than a seventh of.
            #
            # The settle timer already cancels a plan whose target has moved, but it waits
            # a minute to survive a dial sweep, and the completion check runs first: the
            # abort is recorded a second after it happens and the cancellation arrives
            # fifty-nine seconds too late. So completion asks its own question, which is
            # not "is the water near the setpoint" but "is this still the setpoint the
            # plan was made for".
            #
            # The bias itself was never at risk — _bias_ratio rejects a ratio of 0.06
            # against BIAS_RATIO_MIN — but the record reaches _prediction_history and the
            # diagnostics dump, and a -1505% line in the log is an invitation to diagnose
            # a model that is working.
            abandoned = self._plan_abandoned(self._prediction, new_target)
            if self.near_target and abandoned:
                _LOGGER.debug(
                    "Prediction not recorded: planned for %s°C, setpoint is now %s°C "
                    "— the session was abandoned, not completed",
                    (self._prediction or {}).get("target_temp"), new_target,
                )
            if (self.near_target and self._prediction is not None
                    and not abandoned
                    and (datetime.now(timezone.utc)
                         - datetime.fromisoformat(self._prediction["start_time"])
                         ).total_seconds() / 3600 >= _MIN_RATE_SAMPLE_HOURS):
                start_iso = self._prediction["start_time"]
                start_dt = datetime.fromisoformat(start_iso)
                actual_minutes = (datetime.now(timezone.utc) - start_dt).total_seconds() / 60
                est = self._prediction["estimated_minutes"]
                error_minutes = actual_minutes - est
                # Guard the ratio too: a sub-minute duration would produce a
                # meaningless percentage even if it got this far.
                error_pct = (error_minutes / actual_minutes * 100) if actual_minutes >= 1 else 0
                est_biased = self._prediction.get("estimated_minutes_biased", est)
                error_minutes_biased = actual_minutes - est_biased
                result = {
                    **self._prediction,
                    "actual_minutes": round(actual_minutes, 1),
                    "error_minutes": round(error_minutes, 1),
                    "error_percent": round(error_pct, 1),
                    "error_minutes_biased": round(error_minutes_biased, 1),
                    "error_minutes_seed_only": _error_against(
                        self._prediction.get("estimated_minutes_seed_only"),
                        actual_minutes),
                    "error_minutes_learned": _error_against(
                        self._prediction.get("estimated_minutes_learned"),
                        actual_minutes),
                    "error_minutes_from_extrapolated": _error_against(
                        self._prediction.get("estimated_minutes_from_extrapolated"),
                        actual_minutes),
                    "error_minutes_newton": _error_against(
                        self._prediction.get("estimated_minutes_newton"),
                        actual_minutes),
                    "error_minutes_buckets_norm": _error_against(
                        self._prediction.get("estimated_minutes_buckets_norm"),
                        actual_minutes),
                    "end_time": datetime.now(timezone.utc).isoformat(),
                }
                # What the air actually did across the run, against what the forecast
                # said it would — twenty minutes per degree on a run this long, so a
                # systematic difference is worth an hour and is invisible without both
                # numbers side by side. Added only where there was a thermometer to
                # measure it with; see the note at the session-open keys.
                if self._session_air_n:
                    measured_mean = self._session_air_sum / self._session_air_n
                    result["measured_air_mean_c"] = round(measured_mean, 2)
                    result["measured_air_samples"] = self._session_air_n
                    # Split out the hours with the sun down, which is when a garden
                    # thermometer is measuring air rather than its own surroundings.
                    # Both means and both counts are kept, so the daylight figure can be
                    # recovered from them algebraically and nothing is thrown away —
                    # which matters because whether daylight readings are usable depends
                    # on the installation, not on the integration.
                    if self._session_air_dark_n:
                        result["measured_air_mean_dark_c"] = round(
                            self._session_air_dark_sum / self._session_air_dark_n, 2)
                        result["measured_air_samples_dark"] = self._session_air_dark_n
                    forecast_air = self._prediction.get("forecast_air_c")
                    if forecast_air is not None:
                        result["forecast_air_error_c"] = round(
                            forecast_air - measured_mean, 2)
                self._prediction_history.append(result)
                self._prediction_history = self._prediction_history[-10:]  # keep last 10
                # The run is over, so its crossings are now a complete lever: this is
                # the one moment tau is allowed to move. See finalise_thermal_run.
                self.finalise_thermal_run()
                self._prediction = None
                self._shadow = None
                ratio = self._bias_ratio(result)
                if ratio is not None:
                    self._apply_bias_sample(
                        ratio,
                        span_c=(result.get("target_temp", 0)
                                - result.get("start_temp", 0)),
                    )
                _LOGGER.info(
                    "PREDICTION_RESULT: %.1f°C → %.1f°C | estimated %.0f min, actual %.0f min | error %+.0f min (%+.1f%%) | bias=%.3f",
                    result["start_temp"], result["target_temp"],
                    est, actual_minutes, error_minutes, error_pct, self.prediction_bias,
                )
            # Clear prediction if target changed mid-session — but only once the new
            # target has stopped moving.
            #
            # Cancelling throws away the ShadowPlan with everything it has measured so
            # far, and the spa is polled once a second after a user action, so turning
            # the dial from 38 to 39.5 reports every value on the way. Each one would
            # discard the session's accumulated measurement and start again. Waiting for
            # the setpoint to settle costs a minute of ETA and saves the measurement.
            if new_target is not None and new_target != self._settled_target:
                if new_target != self._pending_target:
                    self._pending_target = new_target
                    self._pending_target_at = datetime.now(timezone.utc)
                elif (datetime.now(timezone.utc) - self._pending_target_at).total_seconds() \
                        >= _TARGET_SETTLE_S:
                    _LOGGER.debug("Target settled at %.1f", new_target)
                    self._settled_target = new_target
                    self._pending_target = None
                    if (self._prediction is not None
                            and new_target != self._prediction.get("target_temp")):
                        _LOGGER.debug(
                            "Prediction cancelled — target changed from %.1f to %.1f",
                            self._prediction.get("target_temp", 0), new_target)
                        self._prediction = None
                        self._shadow = None

            self._update_near_target(new_temp, new_target)
            # else: no temp data — leave flags unchanged

            # Load persisted rates on the very first poll after startup/reload.
            if not self._rates_loaded:
                self._rates_loaded = True
                await self._load_dev_options()
                await self._load_crossing_log()
                stored = await self._rates_store.async_load()
                if stored:
                    self.computed_heat_rate = stored.get("heat_rate")
                    self.computed_cool_rate = stored.get("cool_rate")
                    self.ambient_baseline = stored.get("ambient_baseline")
                    # Only adopt the stored time when nothing has been seen yet this
                    # session: the first poll may already have succeeded, and that is
                    # the more recent truth.
                    if self.last_seen_utc is None and stored.get("last_seen"):
                        try:
                            self.last_seen_utc = dt_util.parse_datetime(
                                stored["last_seen"])
                        except (TypeError, ValueError):
                            self.last_seen_utc = None
                    # Restore the temperature anchor so a restart mid-step doesn't
                    # discard the elapsed heating time and jump the ETA forward.
                    # A fresh "now" anchor was already set earlier this poll; only
                    # override it back to the persisted time when the water temp
                    # and target still match — otherwise the step advanced while
                    # HA was down and the fresh anchor is the correct one.
                    # Compare the stored *reading*, not the stored anchor: the anchor
                    # is a band midpoint and never equals a reading, so comparing it
                    # meant the persisted anchor was never actually restored.
                    anchor_iso = stored.get("temp_anchor_time")
                    stored_reading = stored.get("anchor_prev_reading",
                                                stored.get("temp_anchor_temp"))
                    if (anchor_iso is not None
                            and stored_reading == new_temp
                            and stored.get("temp_anchor_target") == new_target):
                        try:
                            self.temp_anchor_time   = datetime.fromisoformat(anchor_iso)
                            # Keep the persisted midpoint; overwriting it with the raw
                            # reading threw away the half-step correction it exists for.
                            self.temp_anchor_temp   = stored.get(
                                "temp_anchor_temp", new_temp)
                            self._anchor_prev_reading = new_temp
                            self.temp_anchor_rising = stored.get("temp_anchor_rising")
                            since = stored.get("heating_since")
                            if since:
                                try:
                                    self.heating_since = datetime.fromisoformat(since)
                                except (TypeError, ValueError):
                                    self.heating_since = None
                            self.temp_anchor_target = new_target
                            _LOGGER.debug(
                                "Restored temp anchor: %.1f°C → %.1f°C at %s",
                                new_temp or 0.0, new_target or 0.0, anchor_iso,
                            )
                        except (ValueError, TypeError):
                            pass
                    stored_buckets = stored.get("heat_rate_buckets")
                    self.heat_rate_buckets_norm = (
                        stored.get("heat_rate_buckets_norm")
                        or [None, None, None])
                    self._prediction_history = stored.get("prediction_history", [])
                    # The thermal model. Absent on a store written before it existed, or
                    # on a deliberately cleared one — either way the seeds stand until
                    # the first observation, which is the intended new-spa behaviour.
                    self.thermal_a = stored.get("thermal_a")
                    self.thermal_tau_h = stored.get("thermal_tau_h")
                    self.thermal_a_n = stored.get("thermal_a_n", 0) or 0
                    self.thermal_tau_n = stored.get("thermal_tau_n", 0) or 0
                    # Absent on a store written before the nowcast existed, and that is
                    # the whole migration: `nowcast_lift` falls back to the product of
                    # the learned pair, which is the correct starting value.
                    self.nowcast_lift_c = stored.get("lift")
                    self.nowcast_lift_n = stored.get("lift_n", 0) or 0
                    self.seed_nowcast_lift_from_learned(stored)
                    self._band_observations = stored.get("band_observations", [])
                    self._band_stats = stored.get("band_stats", {})
                    # Restore the bias as a stored value — never recompute it here.
                    # Recomputing on load made it depend on the weather at startup,
                    # so a restart alone could change every subsequent prediction.
                    stored_bias = stored.get("prediction_bias")
                    if stored_bias is not None:
                        self.prediction_bias = max(
                            BIAS_CLAMP_MIN, min(BIAS_CLAMP_MAX, float(stored_bias))
                        )
                    else:
                        self._seed_prediction_bias_from_history()
                    # Restore in-progress prediction so a restart mid-heatup doesn't
                    # drop the session from the learning history.
                    self._prediction = stored.get("active_prediction")
                    # Restore the schedule trigger state so a restart during a
                    # scheduled heat-up resumes as "Heating" rather than
                    # re-planning a start for a heater that is already running.
                    # If the schedule turns out to be gone or expired, the
                    # datetime entity's restore path clears this again.
                    self._schedule_triggered = bool(
                        stored.get("schedule_triggered", False)
                    )
                    if self._prediction:
                        _LOGGER.info(
                            "Restored in-progress prediction: %.1f°C → %.1f°C (started %s)",
                            self._prediction.get("start_temp", 0),
                            self._prediction.get("target_temp", 0),
                            self._prediction.get("start_time", "unknown"),
                        )
                        self.restore_thermal_run(stored)
                        self.restore_nowcast_run()
                    if isinstance(stored_buckets, list) and len(stored_buckets) == 3:
                        save_ts = stored.get("bucket_save_ts")
                        if save_ts is not None:
                            days_elapsed = (time.time() - save_ts) / 86400
                            # Decay each bucket toward the global flat EMA over time so
                            # stale seasonal rates don't anchor predictions indefinitely.
                            # With a weather entity, ambient_rate_factor explains some
                            # of the seasonal variation directly, so the stored rates
                            # stay useful for longer and can decay more slowly.
                            # Without weather: 0.98/day → ~75% weight at 14 days.
                            # With weather:    0.994/day → ~92% weight at 14 days.
                            has_weather = bool(
                                self.config_entry.options.get(CONF_WEATHER_ENTITY)
                            )
                            decay_rate = 0.994 if has_weather else 0.98
                            decay = max(0.4, decay_rate ** days_elapsed)
                            global_rate = self.computed_heat_rate
                            self.heat_rate_buckets = [
                                (float(b) * decay + global_rate * (1 - decay))
                                if b is not None and global_rate is not None
                                else (float(b) * decay if b is not None else None)
                                for b in stored_buckets
                            ]
                            _LOGGER.debug(
                                "Loaded buckets: %.1f days old, decay=%.3f (weather=%s) → %s",
                                days_elapsed, decay, has_weather, self.heat_rate_buckets,
                            )
                        else:
                            self.heat_rate_buckets = [
                                float(b) if b is not None else None for b in stored_buckets
                            ]
                    # Bootstrap the normalised set from the raw one, once.
                    #
                    # A spa upgrading into this has months of learned buckets and no
                    # normalised ones, and waiting a traverse per band to fill them would
                    # leave the shadow blank across exactly the sessions worth comparing.
                    # `ambient_baseline` is the only estimate available of what those
                    # rates were learned under — a slow EMA of it, which is the right
                    # shape of answer even though it cannot be the right number for any
                    # particular traverse.
                    #
                    # This runs per band, not per spa, so a band that has since learned a
                    # normalised rate of its own is never overwritten by the guess.
                    for _i in (0, 1, 2):
                        if (self.heat_rate_buckets_norm[_i] is None
                                and self.heat_rate_buckets[_i] is not None
                                and self.ambient_baseline is not None):
                            _k, _ = self.ambient_k_for_band(_i)
                            _seeded = normalise_rate(
                                self.heat_rate_buckets[_i], self.ambient_baseline, _k)
                            if _seeded is not None and _seeded > 0:
                                self.heat_rate_buckets_norm[_i] = _seeded
                                _LOGGER.debug(
                                    "Bucket[%d] normalised set bootstrapped: %.3f at "
                                    "baseline %.1f °C → %.3f at %.0f °C",
                                    _i, self.heat_rate_buckets[_i],
                                    self.ambient_baseline, _seeded, AMBIENT_REF_C)
                    _LOGGER.debug(
                        "Restored rates from storage: heat=%.3f cool=%.3f",
                        self.computed_heat_rate or 0,
                        self.computed_cool_rate or 0,
                    )

            # --- Observed heating rate tracking (see _track_heating_rate) ---
            curr_temp = transformed_data.get("water_temperature")
            heat_state = transformed_data.get("heat_state")
            now_mono = time.monotonic()

            # Detect new heating session.  Only reset the session scalar when
            # the heater newly engages AND delta-to-target is large (> 2°C).
            # This avoids false resets from thermostat cycling near setpoint.
            if self.circulating:
                if self.circulating_since is None:
                    self.circulating_since = datetime.now(timezone.utc)
            else:
                self.circulating_since = None

            heater_now_active = (heat_state == _HEAT_STATE_FULL)
            self._apply_heater_transition(heater_now_active, new_target)
            if heater_now_active and not self._heat_was_active:
                delta_to_target = abs((new_target or 0) - (curr_temp or 0))
                if delta_to_target > _NEW_SESSION_DELTA:
                    self._session_scalar = 1.0
                    self._session_scalar_bucket = None
                    self._session_fresh_buckets = set()
                    # A new run measures a new water volume, so its crossings start
                    # fresh. `A` and `tau` carry over as the running estimate; only the
                    # points this run will fit against are cleared.
                    self.reset_thermal_run()
                    _LOGGER.debug(
                        "MSpa: new heating session (delta %.1f°C) — session scalar reset",
                        delta_to_target,
                    )
            self._heat_was_active = heater_now_active

            # If the heater stops while we're still significantly below target, the
            # session has been interrupted (maintenance, power cycle, user manually
            # turning off the heater).  Cancel any active prediction so that when
            # circulation later mixes the water and near_target triggers, a spurious
            # short result isn't recorded in the history.
            if (not heater_now_active
                    and self._prediction is not None
                    and not self.near_target):
                _LOGGER.info(
                    "PREDICTION_CANCELLED: heater stopped at %.1f°C with %.1f°C to go "
                    "— session interrupted (maintenance / power cycle / manual off)",
                    curr_temp or 0,
                    abs((new_target or 0) - (curr_temp or 0)),
                )
                self._prediction = None

            self._track_heating_rate(curr_temp, heat_state, now_mono)

            # --- Observed cooling rate tracking (see _track_cooling_rate) ---
            self._track_cooling_rate(curr_temp, heat_state, now_mono)
            # --- end rate tracking ---

            # Persist updated rates so they survive reloads and HA restarts.
            # _prediction is included so an in-progress heatup is not lost on restart.
            await self._rates_store.async_save({
                "heat_rate": self.computed_heat_rate,
                "cool_rate": self.computed_cool_rate,
                # The thermal model. Two numbers and their sample counts are what it
                # needs to survive a restart between runs; the run in progress also needs
                # its chord points, or a restart mid-run costs it the end-of-run tau fit
                # — see restore_thermal_run.
                "thermal_a": self.thermal_a,
                "thermal_tau_h": self.thermal_tau_h,
                "thermal_a_n": self.thermal_a_n,
                "thermal_tau_n": self.thermal_tau_n,
                "thermal_points": list(self._thermal_points or []),
                "thermal_crossings_seen": self._thermal_crossings_seen,
                # The nowcast's one carried constant, and the only long memory in the
                # design. `thermal_tau_h` above is now the last completed run's own
                # measurement rather than a cross-run average, because tau is what
                # tracks the water level; the lift is what survives a refill. See
                # docs/nowcast-ready-at.md.
                "lift": self.nowcast_lift_c,
                "lift_n": self.nowcast_lift_n,
                "last_seen": (self.last_seen_utc.isoformat()
                              if self.last_seen_utc else None),
                "heat_rate_buckets": self.heat_rate_buckets,
                "heat_rate_buckets_norm": self.heat_rate_buckets_norm,
                # What the three learned rates say about themselves: whether they still
                # decrease as the physics requires, and how far they sit from a line a
                # single tau could draw. Written to the file rather than only computed for
                # a sensor, so a record months old can still be read for drift.
                "bucket_shape": bucket_shape(self.heat_rate_buckets),
                "bucket_shape_norm": bucket_shape(self.heat_rate_buckets_norm),
                "ambient_ref_c": AMBIENT_REF_C,
                "band_ambient_k": {
                    str(i): [round(k, 5), src]
                    for i, (k, src) in ((i, self.ambient_k_for_band(i))
                                        for i in (0, 1, 2))
                },
                "bucket_save_ts": time.time(),
                "prediction_history": self._prediction_history,
                "band_observations": self._band_observations,
                "band_stats": self._band_stats,
                # Recorded, never applied. A systematic error in a model that
                # measures the tub directly is a fault to find, not a coefficient to
                # absorb it — and this one was learned against the bucket model.
                "prediction_bias": self.prediction_bias,
                "bias_evaluation": self.bias_evaluation(),
                "active_prediction": self._prediction,
                # Persisted so a restart mid-scheduled-heating resumes as
                # "Heating" instead of dropping back to pending and re-firing.
                "schedule_triggered": self._schedule_triggered,
                "ambient_baseline": self.ambient_baseline,
                "forecast_resolution": self.forecast_resolution,
                "forecast_hours": len(getattr(self, "_forecast_rows", []) or []),
                "schedule_ambient": _round_or_none(self.schedule_ambient, 2),
                "schedule_ambient_kind": self.schedule_ambient_kind,
                "temp_anchor_time": (
                    self.temp_anchor_time.isoformat()
                    if self.temp_anchor_time is not None else None
                ),
                "heating_since": (
                    self.heating_since.isoformat()
                    if self.heating_since is not None else None
                ),
                "temp_anchor_rising": self.temp_anchor_rising,
                "anchor_prev_reading": self._anchor_prev_reading,
                "temp_anchor_temp": self.temp_anchor_temp,
                "temp_anchor_target": self.temp_anchor_target,
            })

            # Before the shadow and the trigger, both of which plan with it.
            await self._refresh_forecast()

            # The crossing log, written only on a poll that completed a crossing —
            # about fifty writes a day rather than one every thirty seconds.
            await self._save_crossing_log()

            # Trigger heating autonomously when the schedule window opens.
            # Must run BEFORE the auto-clear so the trigger fires even when the
            # schedule target is already reached and minutes_needed == 0 (the
            # start_at == target_utc edge-case that the auto-clear would otherwise
            # pre-empt by clearing scheduled_ready_at first).
            await self._check_schedule_trigger(new_temp, new_target)

            # Auto-clear the schedule once its time has passed.
            self._clear_schedule_if_expired(new_temp)

            # A transport change alone cannot establish a spa power cycle.
            if previous_transport is not None and previous_transport != connection_type:
                self._last_is_online = None
                self._last_snapshot = {}
            await self._check_power_cycle(transformed_data)
            
            # Handle temperature unit enforcement (if always_enforce_unit is enabled)
            await self._enforce_temperature_unit(transformed_data)
            
            # Check if we need to adjust polling based on heat state or pending changes
            await self._check_adaptive_polling(transformed_data)
            
            return transformed_data

        except Exception as err:
            # DEBUG, not ERROR.  DataUpdateCoordinator already logs
            # "Error fetching mspa data: <this same message>" at ERROR when an
            # UpdateFailed reaches it, so this line duplicated it in the same
            # millisecond — visible on every network blip in the logs.
            #
            # It was also worse than redundant on a sustained outage: HA logs the first
            # failure and then stays quiet until the next success, while this fired on
            # every poll.  Kept at debug because it is raised from a different place
            # than HA reports, which is occasionally useful when tracing.
            _LOGGER.debug("Update failed: %s", err, exc_info=True)
            raise UpdateFailed(f"Update failed: {err}") from err

    def _note_session_disturbance(self, new_temp) -> None:
        """Cancel the session if the water has fallen materially since its high point.

        A heating session is a measurement of one tub warming up. Water going *down*
        while the heater is at full output says that premise has failed — see
        `_SESSION_DROP_C` for the run that proved it necessary and what it cost.

        Cancelling rather than flagging, for two reasons. The session record is scored
        and feeds the bias, so a row that is not a heat-up has to be out of the set, not
        in it with a caveat; and the run's chord points now span two different water
        volumes, so they must be cleared before they can be fitted together. The reheat
        that follows is a genuine heat-up of the tub as it now stands, and the block
        below starts it as a fresh session on this same poll.
        """
        if self._prediction is None or new_temp is None:
            return
        try:
            water = float(new_temp)
        except (TypeError, ValueError):
            return
        try:
            peak = float(self._prediction.get(
                "peak_temp", self._prediction.get("start_temp")))
        except (TypeError, ValueError):
            peak = water
        if water > peak:
            self._prediction["peak_temp"] = water
            return
        if peak - water < _SESSION_DROP_C:
            return
        _LOGGER.info(
            "PREDICTION_CANCELLED: water fell %.1f → %.1f °C during the session "
            "(%.1f °C, over the %.1f °C a spa in full heat can do to itself) — the tub "
            "was used, refilled or uncovered, so this is no longer a measurement of one "
            "heat-up. The reheat starts as a new session.",
            peak, water, peak - water, _SESSION_DROP_C)
        self._prediction = None
        self._shadow = None
        # Those crossings described the tub before whatever happened to it.
        self.reset_thermal_run()
        self.reset_nowcast_run()

    def _update_near_target(self, new_temp, new_target) -> None:
        """Maintain the near-target flag and the ready latch.

        Extracted from `_async_update_data`, where it was inline and mirrored by hand
        in the tests. The copies drifted: when the 2026-08-14 overshoot bug was fixed
        in the coordinator, the test helper went on applying the old rule and three
        tests failed against a correct fix. A block this consequential should have one
        definition, and be reachable from a test directly.

        Two independent routes to "Ready", deliberately:

        * `near_target` — where the water sits relative to the setpoint right now,
          with hysteresis so thermostat cycling cannot flicker it.
        * `ready_latched` — set once the spa first arrives, so a session that has
          finished stays finished. Released by cooling off, by the setpoint being
          raised, or by the schedule being cleared.
        """
        _NEAR_TARGET_DEACTIVATE = 0.25
        _NEAR_TARGET_ACTIVATE = 0.5
        if new_temp is None or new_target is None:
            return                      # no reading — leave both flags as they were

        # The *shortfall*, signed, not the absolute gap.  Water above target is ready
        # and then some, but `abs()` treated overshoot exactly like undershoot: on
        # 2026-08-14 the spa reached 40.0 against a 39.5 target — ordinary thermostat
        # overshoot — which read as a 0.5 °C gap and cleared near_target.  The schedule
        # expired in the same window and released the latch, so both routes to "Ready"
        # went at once and the sensor fell to unknown with the spa at temperature.
        #
        # Only falling short un-readies the spa.  The hysteresis still works in that
        # direction, and near_target self-releases as the water cools.
        delta = new_target - new_temp

        # A setpoint moved below the water is not the spa becoming ready.
        #
        # The latch records "it heated to target and is still dip-warm", and holds until
        # the water gives up _LATCH_COOL_OFF from its peak. Turning the thermostat down
        # to 20 while the water sits at 32 closes the gap without a watt of heating, and
        # latched Ready on a tub that had never reached the target it was set to.
        target_moved = self._latch_target is not None and new_target != self._latch_target

        # The first reading after a restart is an observation, not an arrival.
        #
        # The latch is set on the False→True edge of near_target, and both guards on that
        # edge are vacuously true on a fresh coordinator: near_target starts False and
        # there is no previous setpoint for target_moved to compare against. So a restart
        # with the water anywhere at or above the setpoint latched Ready on the very first
        # poll — including the case the guards exist to reject, a thermostat turned down
        # onto warm water. Restarting mid-heat with the tub at 28.5 °C and the setpoint
        # parked at 20 read as Ready with ten degrees still to go.
        #
        # It cannot be answered by refusing to latch at all, because the after-a-soak
        # latch is meant to survive: water at the setpoint after a restart should still
        # say Ready. So the first sample is decided on the evidence in front of it, which
        # is how far above the setpoint the water sits — the same test the sensor applies.
        # Within ordinary overshoot the spa plausibly heated there and the latch stands;
        # several degrees above and the setpoint was plainly moved, so it does not.
        first_sample = self._latch_target is None
        self._latch_target = new_target

        if delta < _NEAR_TARGET_DEACTIVATE:
            plausible = not first_sample or -delta <= _NEW_SESSION_DELTA
            if not self.near_target and not target_moved and plausible:
                self.ready_latched = True
                # Remember how warm the water was when it latched, so the cool-off
                # release below can tell how much heat has since been given up.
                self.ready_latched_temp = new_temp
                _LOGGER.debug(
                    "ready_latched set (near_target True, shortfall=%.2f°C%s)",
                    delta, ", first sample after restart" if first_sample else "")
            elif first_sample and not plausible:
                _LOGGER.debug(
                    "ready_latched withheld on first sample: water %.1f°C is %.1f°C above "
                    "setpoint %.1f°C, so the spa did not heat there",
                    new_temp, -delta, new_target,
                )
            self.near_target = True
        elif delta >= _NEAR_TARGET_ACTIVATE:
            self.near_target = False

        # Track the warmest water seen while latched.  Thermostat cycling nudges the
        # temperature either side of the setpoint — including into the hysteresis dead
        # band, where neither branch above runs — so the cool-off must measure from the
        # peak reached, not from whatever the reading happened to be when it latched.
        if (self.ready_latched
                and (self.ready_latched_temp is None
                     or new_temp > self.ready_latched_temp)):
            self.ready_latched_temp = new_temp

        # Cool-off release: withdraw "Ready" once the water has given up
        # _LATCH_COOL_OFF degrees from where it latched.  Without this the latch
        # outlives the warmth it advertises — drop the thermostat to 20 °C with the
        # water at 40 °C and, two days later, the water is 24 °C, still "above target",
        # and the sensor would happily claim the tub is ready for a dip.  Checked
        # regardless of direction, because with a lowered thermostat the spa is
        # technically cooling yet still above setpoint.
        if (self.ready_latched
                and self.ready_latched_temp is not None
                and (self.ready_latched_temp - new_temp) >= _LATCH_COOL_OFF):
            self.ready_latched = False
            _LOGGER.info(
                "ready_latched released (water cooled %.1f°C from %.1f°C to %.1f°C — "
                "no longer warm enough to call ready)",
                self.ready_latched_temp - new_temp, self.ready_latched_temp, new_temp,
            )
            self.ready_latched_temp = None

        # Release the latch once a genuine heating gap opens.  The latch holds "Ready"
        # steady after the spa arrives, but raising the setpoint means there is real
        # heating to do and the sensor must follow the thermostat again — otherwise it
        # stays pinned on "Ready" with degrees to go.
        #
        # Heating direction only: water above the setpoint (the thermostat was lowered
        # while the spa is warm) is still legitimately "Ready".  Using the new-session
        # threshold rather than the hysteresis one means thermostat cycling cannot
        # flicker the latch off and on.
        if self.ready_latched and (new_target - new_temp) > _NEW_SESSION_DELTA:
            self.ready_latched = False
            self.ready_latched_temp = None
            _LOGGER.debug(
                "ready_latched released (setpoint %.1f°C is %.1f°C above water "
                "%.1f°C — new heating session)",
                new_target, new_target - new_temp, new_temp,
            )

    def _update_temp_anchor(self, new_temp, new_target) -> None:
        """Re-anchor when the reading or target changes, at the threshold just crossed.

        Sensors use (anchor_time, anchor_temp, anchor_target) to measure elapsed
        progress between reported temperature steps without keeping per-sensor state,
        and `scheduling_temp` extrapolates from it.  Both depend on the anchor moving
        *only* at a real change.

        A reading change is a band crossing, so at that instant the water is exactly at
        the threshold between the two reported values — an exact position, which is the
        whole reason to anchor there rather than on the reading alone. What the anchor
        records is that threshold **labelled by the upper of the two readings**: an
        up-crossing 18.5 -> 19.0 and a down-crossing 19.0 -> 18.5 both anchor at 19.0,
        because they are the same physical threshold approached from either side. A
        reading of R therefore means the water is somewhere in [R, R+0.5).

        **The label is a choice, and only one choice is consistent with the target.**
        We never learn where the threshold sits on a calibrated thermometer, and we do
        not need to: what a plan predicts is not "the water reaches 39.0 °C" but "the
        display shows 39.0", which is a threshold event carrying the label 39.0. Label
        the start the same way and whatever offset the device's quantiser applies is the
        same constant at both ends of the plan, so it cancels exactly.

        This used to record the midpoint, `(new + prev) / 2`, on the reasoning that the
        threshold lies half a step from either reading. That is true only if the device
        rounds rather than truncates, it is unknowable from the outside, and it is the
        wrong question: the midpoint shifts the start of the plan by a quarter step and
        leaves the target where it was, so the offset stops cancelling. Replayed against
        the dwell before 11.09.2026 it over-stated the run by a steady 12-13 minutes —
        a quarter step priced at the cold end of the curve, always the same sign.

        The residual error is the gap term `(water - air) / tau`, which does want an
        absolute temperature. A quarter step there is 0.25/55 = 0.005 °C/h against an
        `A` near 1.25 — 0.4%, well inside the noise on any single crossing.

        **Change detection compares readings with readings.** `temp_anchor_temp` is a
        threshold rather than a reading, so testing the reading against it never
        matches: the anchor re-fired
        on every poll, halving its way back toward the raw reading and resetting
        `temp_anchor_time` each time. That silently defeated three things at once — the
        half-step correction decayed away, elapsed-time measurement never accumulated,
        and `scheduling_temp`'s clamp was measured from a moving anchor so the estimate
        could leave the reading's band entirely. Extracted from `_async_update_data` and
        given tests precisely because none of that was visible from outside.

        With the midpoint correct, the clamp in `predictor.extrapolate_within_band`
        bounds the estimate to exactly the reported reading's own band.
        """
        if (new_temp == self._anchor_prev_reading
                and new_target == self.temp_anchor_target):
            return

        prev = self._anchor_prev_reading
        if new_temp == prev and new_temp is not None:
            # Only the target moved. The water did not, so the position and the time it
            # was observed stand; re-anchoring on the raw reading threw away the
            # extrapolated position exactly when it mattered — the scheduler commands
            # the setpoint one poll after the heater, and on 17.09.2026 that turned a
            # carried-over 17.86 back into 17.5 and cost the handover twenty minutes.
            self.temp_anchor_target = new_target
            return
        anchored = new_temp
        rising = None
        if (prev is not None and new_temp is not None
                and abs(new_temp - prev) <= _TEMP_BAND_C + 1e-9
                and new_temp != prev):
            # The upper of the two, not the mean — see the docstring. Both directions
            # name the same threshold, so a reversal does not move the anchor.
            anchored = max(new_temp, prev)
            rising = new_temp > prev
        now = datetime.now(timezone.utc)
        shadow = getattr(self, "_shadow", None)
        if (shadow is not None and prev is not None and new_temp is not None
                and new_temp != prev):
            # A reported-temperature change is a crossing: an exact position, which is
            # the only thing the shadow will measure between.
            if shadow.crossing(new_temp, now):
                _LOGGER.info(
                    "Ready at: re-anchored at %.1f °C (band edge or final approach) "
                    "— ready %s, revision %d",
                    new_temp, shadow.eta.isoformat(timespec="minutes"), shadow.revisions,
                )
        self.temp_anchor_time     = now
        self.temp_anchor_temp     = anchored
        self.temp_anchor_target   = new_target
        self.temp_anchor_rising   = rising
        self._anchor_prev_reading = new_temp

    def _apply_heater_transition(self, heater_now_active: bool, new_target) -> None:
        """Re-anchor, stamp heating_since and open or release the thermal hold as the
        heater switches. Pulled out of `_async_update_data` so the handover can be
        driven directly."""
        # One timestamp for the anchor and heating_since, and it has to be exactly
        # one: scheduling_temp's stale-direction guard is a strict `heating_since >
        # anchor`. Stamped separately, heating_since lands microseconds after the
        # anchor, the guard fires, and the carried-over position is lost.
        heater_start = datetime.now(timezone.utc)
        if heater_now_active and not self._heat_was_active:
            # R3: the estimate must not step at handover merely because the heater
            # changed state.
            self.reanchor_for_direction_change(heater_start)
        if heater_now_active and self.heating_since is None:
            self.heating_since = heater_start
            # After heating_since, so the hold is priced from the same position the
            # scheduler just handed over — the re-anchored one, not the raw reading.
            self.begin_thermal_hold(self.scheduling_temp(), new_target)
        elif not heater_now_active:
            self.heating_since = None
            if self._heat_was_active:
                # A genuine stop. Not the lag between the scheduler's setpoint
                # command and the device reporting `heating` — 30 s of `standby`
                # polls on 24.09.2026 15:12, during which this released the hold the
                # trigger had just set and the transition then priced a second
                # opinion. See thermal_hold_finish.
                self.release_thermal_hold()

    def reanchor_for_direction_change(self, now: datetime | None = None) -> None:
        """Carry the extrapolated position across a change of heating direction — R3.

        The water does not move when the heater switches on; only the direction it is
        about to move in does. But `scheduling_temp`'s guard on a stale direction
        discards the whole extrapolation and falls back to the reported reading, which
        throws away the position as well.

        Measured on 10.09.2026: the scheduler planned from 18.0 °C, extrapolated down
        through a thirteen-hour dwell. The instant the heater fired the guard returned
        the raw 18.5, and the predicted finish jumped 24 minutes earlier — a handover
        discontinuity between two callers of the same model, which is exactly what R3
        exists to prevent.

        So at the moment of the change the current estimate becomes the new anchor: the
        position is kept, the direction is refreshed, and the guard no longer has a
        stale anchor to reject. Called from the heater transition, before
        `heating_since` is set, so the extrapolation still sees the old direction.

        `now` is the caller's own stamp, so the anchor and `heating_since` carry the
        identical instant. The guard is a strict `heating_since > anchor`, so taking a
        second `now()` here would trip it and discard what this just carried over. Do
        not round either stamp to make them agree: equal is exact, and rounding to the
        second would both hide a reintroduced second `now()` and risk landing the anchor
        before `circulating_since`, which is a guard of its own.

        What it must not do is launder a stale extrapolation into a fresh anchor. That
        18.0 was itself the product of a sixteen-hour projection, and re-anchoring on it
        stamped a new timestamp on an old guess — so `scheduling_temp`'s own age guard,
        which would otherwise have caught it at the next poll, never saw it again. The
        age cap lives inside `scheduling_temp`, so the value carried over here is already
        the reading in that case and nothing is laundered.
        """
        est = self.scheduling_temp()
        if est is None:
            return
        prev = self.temp_anchor_temp
        self.temp_anchor_time = now or datetime.now(timezone.utc)
        self.temp_anchor_temp = est
        self.temp_anchor_rising = True
        _LOGGER.debug(
            "Re-anchored at %.3f °C for the start of heating (was %.3f) — the "
            "extrapolated position carries over so the estimate does not step",
            est, prev if prev is not None else float("nan"))

    def shadow_eta(self):
        """Ready time from the shadow curve, or None outside a session.

        Revised three times in a typical session rather than at every sample, and from
        the first revision — a little under halfway — it is within half an hour whether
        or not the stored rates it started from were right. See predictor.ShadowPlan.
        """
        shadow = getattr(self, "_shadow", None)
        return shadow.eta if shadow is not None else None

    def session_plan(self) -> "HeatPredictor | None":
        """The rate curve frozen at session start, or None outside a session.

        Bias and scalar are deliberately 1.0: the frozen rates already carry the
        ambient correction, and the bias was applied once to the opening estimate.
        Re-applying either here would compound a correction the plan already contains.
        """
        rates = (self._prediction or {}).get("plan_rates")
        if not rates or not any(rates):
            return None
        return HeatPredictor(buckets=tuple(rates), prediction_bias=1.0)

    def session_settled(self, at_temp, now=None) -> bool:
        """Whether the session has run long and far enough to trust a replan."""
        pred = self._prediction
        if not pred or at_temp is None:
            return False
        try:
            started = datetime.fromisoformat(pred["start_time"])
            start_temp = float(pred["start_temp"])
        except (KeyError, TypeError, ValueError):
            return False
        elapsed = ((now or datetime.now(timezone.utc)) - started).total_seconds() / 60.0
        return (elapsed >= _PLAN_SETTLE_MINUTES
                and (at_temp - start_temp) >= _PLAN_SETTLE_DEGREES)

    def session_opening_eta(self):
        """Finish time implied by the opening estimate, or None outside a session.

        From `estimated_minutes`, which is now what the integration predicts.
        `estimated_minutes_biased` used to be the shipped figure and is a counterfactual
        since the bias stopped being applied; displaying it here would have shown a time
        the integration no longer stands behind.
        """
        pred = self._prediction
        if not pred:
            return None
        try:
            started = datetime.fromisoformat(pred["start_time"])
            return started + timedelta(minutes=float(pred["estimated_minutes"]))
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def fault_code(self) -> str | None:
        """The spa's fault code, or None when healthy.

        F1 is the flow fault, raised when the pump starts with a physical problem in
        the way — blocked flow, debris, a clogged or worn pump, frozen pipes. It cannot
        be cleared remotely, so switching anything on while it stands is pointless at
        best; refusing and saying so is more useful than retrying into it.
        """
        fault = self._last_data.get("fault")
        return None if fault in (None, "", "OK") else str(fault)

    @property
    def circulating(self) -> bool:
        """Whether the circulation pump is running, so the probe reads tub water.

        The probe sits in the external pump housing.  With the pump off it measures a
        separate stagnant volume that runs at or below tub temperature, and housings
        differ between spa models, so there is no offset to calibrate.
        """
        return self._last_data.get("filter") == "on"

    def scheduling_temp(self) -> float | None:
        """Water temperature to plan from — extrapolated inside its band when sound.

        The reported value is quantised to 0.5 °C and the scheduler recomputes from it
        every poll, so a crossing moves the planned start by a whole band of heating in
        one step — 27-44 min across the bucket rates.  That lump is what makes the
        schedule "miss": a crossing landing shortly before the planned start turns the
        plan into one that should already have begun, and there is no way to start in
        the past.

        Extrapolating from the crossing that entered the band removes the lump, and it
        costs nothing: averaged over a dwell the estimate is neutral against holding the
        reading, because it runs half a band warm just after a crossing and half a band
        cold just before the next, and the reading is the mean of the two.

        Every guard falls back to the reported reading, which is exactly today's
        behaviour, so nothing here can do worse than not being here:

        * **Not circulating** — the probe is in stagnant housing water and is not
          measuring the tub at all.  This is the one guard that is about the hardware
          rather than the model, and it is why accurate scheduling wants the pump left
          running.
        * **Anchor predates circulation** — the crossing was recorded while the probe
          was reading housing water, so its threshold does not describe the tub.
        * **Heater state changed after the anchor** — the water may have reversed
          direction since, making the recorded direction stale.
        * **Direction unknown** — the anchor came from a restart or a jump of more than
          one band, not from an observed crossing.
        * **Stale anchor** — nothing has crossed in `_ANCHOR_MAX_AGE_BANDS` times the
          time a band should take at this rate.  Past that the clamp is the band edge
          asserted on no evidence, and it looks more confident the longer it sits there.
          This is the guard that 10.09.2026 was missing.
        * **No learned rate** — nothing to extrapolate along.
        """
        try:
            reading = float(self._last_data.get("water_temperature"))
        except (TypeError, ValueError):
            return None

        if not self.circulating:
            return reading
        anc_t, anc_temp = self.temp_anchor_time, self.temp_anchor_temp
        rising = self.temp_anchor_rising
        if anc_t is None or anc_temp is None or rising is None:
            return reading
        if self.circulating_since is None or anc_t < self.circulating_since:
            return reading
        if self.heating_since is not None and self.heating_since > anc_t:
            return reading

        # Warming with the heater off has no rate model, so do not invent one.
        #
        # The rise is real — sun on the tub, or heat conducted into it — but its rate
        # is nothing like the heater's. Extrapolating at bucket_rate (0.79-1.10 °C/h)
        # against a solar gain of perhaps 0.2-0.5 °C/h saturates the clamp two to five
        # times too early and then sits pinned a quarter-band above the reading. That
        # is ~19 min of false optimism at 0.8 °C/h, and it starts the session *late*,
        # which is the unsafe direction.
        #
        # It also flips sign at a band boundary: alternating crossings would swing the
        # estimate ±0.25 °C on mismatched slopes — up at the heater's rate, down at the
        # cooling rate. Bounded by the clamp, so never a runaway, but erratic.
        #
        # Cool-rate *learning* is already safe here (it only samples a falling reading),
        # so nothing else needs guarding. Falling back to the reported reading is the
        # pre-extrapolation behaviour, and conservative: it under-states the water.

        if rising and self.heating_since is None:
            return reading

        rate = (self._predictor().bucket_rate(anc_temp) if rising
                else self.computed_cool_rate)
        elapsed_h = (datetime.now(timezone.utc) - anc_t).total_seconds() / 3600.0
        if rate:
            max_age_h = _ANCHOR_MAX_AGE_BANDS * _TEMP_BAND_C / abs(rate)
            if elapsed_h > max_age_h:
                _LOGGER.debug(
                    "scheduling_temp: nothing has crossed in %.1f h at %.3f °C/h, where "
                    "a band takes %.1f h — the projection has been pinned at the edge "
                    "long enough to be a guess, so using the reading %.1f",
                    elapsed_h, rate, _TEMP_BAND_C / abs(rate), reading)
                return reading
        est = extrapolate_within_band(anc_temp, elapsed_h, rate, cooling=not rising)
        if est is None:
            return reading

        if abs(est - anc_temp) >= _TEMP_BAND_C - 1e-9:
            # Pinned at the far edge: the model expected a crossing that has not
            # arrived, so the rate is optimistic in this regime.
            _LOGGER.debug(
                "scheduling_temp: band saturated after %.0f min at %.3f °C/h "
                "(anchor %.2f, reading %.1f) — rate is optimistic",
                elapsed_h * 60, rate or 0.0, anc_temp, reading,
            )
        return est

    def _clear_schedule_if_expired(self, current_temp) -> None:
        """Retire the schedule once its ready time has passed.

        Clears the trigger state AND the readiness latch: the latch exists so
        "Ready" holds steady through the scheduled session, but once the
        session is over the Ready at sensor must be released to follow the
        thermostat again — otherwise it stays pinned on "Ready" while the
        water cools or the setpoint is lowered, until the next schedule or a
        reload happens to reset it.  If the spa genuinely is at the thermostat
        target after clearing, near_target keeps the sensor on "Ready" on its
        own merit.
        """
        if (self.scheduled_ready_at is not None
                and dt_util.utcnow() >= dt_util.as_utc(self.scheduled_ready_at)):
            self.clear_schedule("session complete", current_temp)

    def clear_schedule(self, reason: str, current_temp: float | None = None) -> None:
        """Retire the schedule and all state derived from it.

        Deliberately does NOT touch the heater or the setpoint: cancelling a plan
        for later says nothing about whether the spa should be heating now.  A
        user who wants it off turns it off.

        Shared by the expiry auto-clear and the Cancel heat schedule button so the
        two cannot drift — the latch release in particular is easy to omit, and
        forgetting it once already shipped as a bug where Ready at stayed pinned
        on "Ready" indefinitely after a session.
        """
        if self.scheduled_ready_at is None:
            return
        _LOGGER.info(
            "Heat schedule: %s — clearing  "
            "[water=%.1f°C  sched=%.1f°C  triggered=%s  latched=%s]",
            reason, current_temp or 0.0, self.schedule_target_temp or 0.0,
            self._schedule_triggered, self.ready_latched,
        )
        self.scheduled_ready_at = None
        self.scheduled_ready_set_at = None
        self._schedule_triggered = False
        self._last_computed_start_at = None
        self.ready_latched = False
        self.ready_latched_temp = None
        # The hold was this schedule's commitment; there is no schedule now.
        self.release_thermal_hold()

    # How many band traverses to keep. Three per full heat-up from cold, so roughly
    # sixty sessions — enough to span a year of weather, which is what a sensitivity
    # has to be fitted across. Bounded because this file is written on every save.
    _BAND_OBSERVATIONS_MAX = 200

    # How the running fit forgets, and why it is counted in observations rather than days.
    #
    # Decaying by elapsed time would erase a spa that sits unused over winter — and it
    # would erase exactly the cold observations that are scarcest and hardest to replace.
    # Plenty of owners do not use a spa from October to April, and any spa has gaps. Faded
    # per observation, a gap costs nothing: the evidence waits, and comes back weighted as
    # it was left.
    #
    # 0.999 per traverse is deliberately slower than it looks. Three traverses per heat-up
    # and three heat-ups a week is about 450 a year, so last winter still carries roughly
    # two thirds of its weight a year later, and half of it after about eighteen months.
    # Fading exists so a new cover or a different fill level eventually washes out, not so
    # the model chases the season.
    _BAND_FADE = 0.999
    # Nothing fades until there is something to lose. Below this the fit is short of
    # evidence already and diluting it would only slow it down.
    _BAND_FADE_AFTER = 30

    @staticmethod
    def _empty_band_stats() -> dict:
        return {"n": 0, "sum_amb": 0.0, "sum_amb2": 0.0,
                "sum_delta": 0.0, "sum_delta2": 0.0,
                "sum_rate": 0.0, "sum_amb_rate": 0.0, "sum_delta_rate": 0.0,
                "min_amb": None, "max_amb": None,
                # Solar, on the same five-number footing as ambient, plus the cross term
                # a two-regressor fit needs. Accumulated but not yet fitted: with
                # SOLAR_ALPHA_K at zero nothing downstream reads these. They are here so
                # that when there is enough of them the question "how much of the morning
                # speed-up was sun rather than air" is answerable from the record instead
                # of from a plausible argument.
                #
                # The test they exist to run: if solar acts through the cover as a lift
                # on the outdoor temperature, sum_sol_rate/sum_amb_rate must imply the
                # *same* K-per-index constant in all three bands. If it were somehow
                # bypassing the insulation the solar coefficient would instead be flat
                # in absolute terms while the ambient one scaled with each band's 1/tau.
                # That is the same shape of check `newton_free_fit` runs on water and air.
                "sum_sol": 0.0, "sum_sol2": 0.0, "sum_sol_rate": 0.0, "sum_amb_sol": 0.0}

    def _accumulate_band_stats(self, band, rate, ambient, delta, solar=None) -> None:
        """Fold one traverse into the running fit for its band.

        Also tracks the range of ambient seen, because that is what decides whether the
        fit means anything. A slope from thirty observations all taken between 12 and
        14 °C is noise wearing a number: the correction it implies is dominated by
        whatever else varied. Range is the gate, not count.
        """
        if rate is None or ambient is None:
            return
        st = self._band_stats.setdefault(str(int(band)), self._empty_band_stats())
        # Fade before adding, so the newest traverse always carries full weight.
        if st["n"] >= self._BAND_FADE_AFTER:
            f = self._BAND_FADE
            for k in ("n", "sum_amb", "sum_amb2", "sum_delta", "sum_delta2",
                      "sum_rate", "sum_amb_rate", "sum_delta_rate",
                      "sum_sol", "sum_sol2", "sum_sol_rate", "sum_amb_sol"):
                st[k] = st.get(k, 0.0) * f
        st["n"] += 1
        st["sum_amb"] += ambient
        st["sum_amb2"] += ambient * ambient
        st["sum_rate"] += rate
        st["sum_amb_rate"] += ambient * rate
        if delta is not None:
            st["sum_delta"] += delta
            st["sum_delta2"] += delta * delta
            st["sum_delta_rate"] += delta * rate
        st["min_amb"] = ambient if st["min_amb"] is None else min(st["min_amb"], ambient)
        st["max_amb"] = ambient if st["max_amb"] is None else max(st["max_amb"], ambient)
        if solar is not None:
            # setdefault, not assignment: these keys are absent from stats accumulated
            # before this existed, and a stored dict is restored as it was written.
            st["sum_sol"] = st.get("sum_sol", 0.0) + solar
            st["sum_sol2"] = st.get("sum_sol2", 0.0) + solar * solar
            st["sum_sol_rate"] = st.get("sum_sol_rate", 0.0) + solar * rate
            st["sum_amb_sol"] = st.get("sum_amb_sol", 0.0) + ambient * solar

    @property
    def outdoor_sensor(self) -> str | None:
        """The configured local thermometer, or None. See CONF_OUTDOOR_SENSOR."""
        return self.dev_option(CONF_OUTDOOR_SENSOR)

    def sun_is_up(self) -> bool | None:
        """Whether the sun is above the horizon, or None if `sun.sun` is absent.

        Used to split a session's measured air into daylight and dark rather than to
        correct anything. Which parts of a day a particular thermometer can be trusted
        in is a property of where it is mounted — this one sits above a wood wall that
        catches the morning sun, so warm air rises past it until the sun comes round —
        and that is not something an integration can know. Recording the split lets the
        judgement be made afterwards, by someone who has seen the installation.
        """
        state = self.hass.states.get("sun.sun")
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        return state.state == "above_horizon"

    # Rough clearness by weather condition, used only to scale the solar proxy. These
    # are not measurements and do not need to be: the proxy's job is to vary with the
    # sun in roughly the right way so that a coefficient can be fitted against it later.
    # Whatever error is in these constants is absorbed into that fitted coefficient.
    _SOLAR_CLEARNESS = {
        "sunny": 1.0, "windy": 0.9, "windy-variant": 0.9, "partlycloudy": 0.6,
        "exceptional": 0.5, "lightning": 0.3, "cloudy": 0.25, "snowy": 0.25,
        "lightning-rainy": 0.2, "rainy": 0.15, "snowy-rainy": 0.15, "fog": 0.15,
        "hail": 0.15, "pouring": 0.1, "clear-night": 0.0,
    }

    def solar_index(self) -> float | None:
        """Sun on the cover as a unitless 0-1 index, or None without `sun.sun`.

        Geometry times clearness. The geometric part is sin(elevation), which is how the
        beam thins as the sun drops and is zero once it is down; the clearness part comes
        from the weather entity's own condition string, which is already recorded per
        traverse for exactly this purpose.

        Deliberately a proxy and not an irradiance. Nothing here is calibrated in W/m2 —
        it only has to move with the sun so that `sum_sol_rate` can fit a coefficient
        against it. An unknown condition scores 0.5 rather than 0, because treating an
        unreported sky as darkness would bias the fit toward finding no solar effect.
        """
        # Read defensively. This is called from the rate-tracking hot path on every
        # poll, and the sun is a convenience here rather than a dependency: anything
        # that cannot be read is "no solar index", never an exception that would take
        # the heating-rate sample down with it.
        states = getattr(getattr(self, "hass", None), "states", None)
        state = states.get("sun.sun") if states is not None else None
        if state is None or getattr(state, "state", None) in (
                None, "unknown", "unavailable", ""):
            return None
        try:
            elevation = float((getattr(state, "attributes", None) or {})
                              .get("elevation"))
        except (TypeError, ValueError):
            return None
        if elevation <= 0:
            return 0.0
        condition = getattr(self, "ambient_condition", None)
        clearness = self._SOLAR_CLEARNESS.get(condition, 0.5)
        return math.sin(math.radians(min(elevation, 90.0))) * clearness

    def _window_ambient(self) -> float | None:
        """Mean air over the traverse in progress, falling back to the current reading."""
        if self._window_amb_n:
            return self._window_amb_sum / self._window_amb_n
        return self.ambient_temp

    def _window_solar(self) -> float | None:
        """Mean solar index over the traverse in progress, or None if unavailable."""
        if self._window_solar_n:
            return self._window_solar_sum / self._window_solar_n
        return self.solar_index()

    def _window_sol_air(self) -> float | None:
        """The traverse's effective outdoor temperature: air, lifted by sun on the cover.

        With SOLAR_ALPHA_K at zero this is the air temperature unchanged, so today it
        changes nothing. It is the seam the solar term will arrive through once there is
        enough of `sum_sol_rate` to fit one, and putting it in now means the normalisation
        does not have to be rewritten to accept it.
        """
        return sol_air_temp(self._window_ambient(), self._window_solar())

    def ambient_k_for_band(self, band) -> tuple[float, str]:
        """This band's rate sensitivity to ambient, and whether it was fitted or assumed.

        Fitted from `_band_stats` against air — never from the physical model, and never
        from the shape of the buckets themselves. Both would be circular: the physical fit
        is seeded from the buckets, so normalising the buckets by it closes a loop with no
        outside information in it.

        There is a second, sharper reason not to take it from the buckets' own curvature.
        That curvature is a derivative with respect to *water* temperature; what is needed
        here is the derivative with respect to *air*. They are equal only under a single
        tau, and this spa's three bands imply 57 h across cold-to-mid and 29 h across
        mid-to-hot. If that difference is an extra loss that tracks water temperature —
        evaporation is the obvious candidate — then it barely touches the air response,
        and using 1/29 h in the hot band would over-correct by a factor of two.
        """
        stats = self._band_stats.get(str(int(band))) or {}
        lo, hi = stats.get("min_amb"), stats.get("max_amb")
        amb_range = (hi - lo) if (lo is not None and hi is not None) else None
        return band_ambient_k(self.band_rate_fit(band), amb_range=amb_range)

    def read_outdoor_sensor(self) -> float | None:
        """Measured outdoor temperature in °C, or None when it cannot be read.

        Unavailable, unknown, non-numeric and absurd values all answer None rather than
        contaminating a session mean — this is being recorded to judge a forecast
        against, so a bad reading is worse than a missing one.
        """
        entity_id = self.outdoor_sensor
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit in ("°F", "F"):
            value = (value - 32.0) * 5.0 / 9.0
        return value if -80.0 <= value <= 60.0 else None

    @property
    def weather_entity(self) -> str | None:
        """The configured weather entity, which is what decides whether estimates are
        corrected for the outdoor temperature. There is no separate switch: without a
        weather entity `ambient_temp` is None and every correction already returns 1.0."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return None
        return (getattr(entry, "options", None) or {}).get(CONF_WEATHER_ENTITY)

    def band_fits(self, *, force: bool = False) -> dict:
        """Every band's fit, keyed by band index, for handing to a HeatPredictor.

        `force` is kept for the side-by-side comparison, which is recorded whether or not
        a weather entity is configured — a spa with no weather source still learns
        nothing useful here (its observations carry no ambient), but the argument is part
        of the seam and removing it would only move the decision somewhere less obvious.
        """
        return {i: self.band_rate_fit(i) for i in (0, 1, 2)
                if self.band_rate_fit(i) is not None}

    def band_rate_fit(self, band, against="amb"):
        """Least-squares slope and intercept of rate against ambient, over all history.

        Returns None where there is nothing worth fitting. `against="delta"` fits the
        water/air gap instead, for the physical form.
        """
        st = self._band_stats.get(str(int(band)))
        if not st or st["n"] < 2:
            return None
        n = st["n"]
        sx = st["sum_amb"] if against == "amb" else st["sum_delta"]
        sxx = st["sum_amb2"] if against == "amb" else st["sum_delta2"]
        sxy = st["sum_amb_rate"] if against == "amb" else st["sum_delta_rate"]
        sy = st["sum_rate"]
        denom = n * sxx - sx * sx
        if abs(denom) < 1e-9:
            return None                      # every observation at the same temperature
        slope = (n * sxy - sx * sy) / denom
        intercept = (sy - slope * sx) / n
        # Spread as a weighted standard deviation, not as min-to-max.
        #
        # min/max never fade, so a single cold night three winters ago would go on
        # claiming a wide range long after its weight had gone. It is also a poor measure
        # of evidence in its own right: two readings at the extremes and thirty in the
        # middle is not the same body of evidence as thirty spread evenly, and min/max
        # cannot tell them apart. The standard deviation decays with the sums it is
        # computed from, so the reported spread always describes the fit actually in hand.
        mean_amb = st["sum_amb"] / n
        var = max(0.0, st["sum_amb2"] / n - mean_amb * mean_amb)
        return {
            "slope": slope, "intercept": intercept, "n": n,
            # The centre of the evidence. A fit is trusted near it and handed back to the
            # seed away from it, so a caller needs to know where "near" is.
            "ambient_mean": mean_amb,
            "ambient_sd": var ** 0.5,
            # Kept for reading a log by eye. Deliberately not the gate: these do not fade.
            "ambient_seen": (st["min_amb"], st["max_amb"]),
        }

    # ── The physical model, measured alongside the one that ships ────────────
    #
    # Fitted from `_band_observations` rather than from running sums, deliberately.
    # The rows are already persisted with everything the fit needs — water mean, ambient
    # mean and rate per traverse — so this adds no state, no migration and no second
    # fading scheme, and a later analysis can refit them differently without having had
    # to decide the form in advance. Two hundred traverses is roughly a year.
    #
    # None of it drives a prediction. See predictor.py.

    def newton_fit(self) -> dict | None:
        """This spa's `τ` and asymptote, from every traverse recorded.

        Primed from the learned buckets while there are too few traverses to fit from, so
        a spa that has been learning for months does not start the physical model from
        nothing — eight traverses is several weeks of ordinary use. The seed is dropped
        the moment real observations can carry the fit, and is refused outright when the
        buckets are too flat to imply a plausible spa. See `seed_rows_from_buckets`.
        """
        return newton_fit(
            self._band_observations,
            seed=seed_rows_from_buckets(
                getattr(self, "heat_rate_buckets", None), self.ambient_baseline),
        )

    def newton_free_fit(self) -> dict | None:
        """Water and air regressed separately — the coefficients the law constrains."""
        return newton_free_fit(self._band_observations)

    @property
    def heater_power_heat_w(self) -> int:
        """Rated heater power in full-heat mode, as configured for the energy sensors.

        Unambiguously the mode-3 figure and not the pre-heat one, because rates are only
        ever learned while `heat_state == 3` — `_track_heating_rate` samples nothing else.
        """
        opts = getattr(getattr(self, "config_entry", None), "options", None) or {}
        try:
            value = int(opts.get("heater_power_heat", DEFAULT_HEATER_POWER_HEAT))
        except (TypeError, ValueError):
            return DEFAULT_HEATER_POWER_HEAT
        return value if value > 0 else DEFAULT_HEATER_POWER_HEAT

    def physical_constants(self) -> dict | None:
        """Thermal mass and loss coefficient implied by the fit and the rated power.

        The heater only. The circulation pump runs throughout but turns a pump rather
        than heating the water — see `physical_constants` for why it is not added in.
        """
        return physical_constants(self.newton_fit(), self.heater_power_heat_w)

    def normalised_bucket_rates(self, ambient=None) -> list | None:
        """The normalised buckets, expanded back out to the ambient a plan is priced for.

        The inverse of what `_track_heating_rate` does when it learns them. Returns None
        while nothing has been normalised yet, so a caller can tell "not learned" from
        "learned and slow".

        No solar term is added back here, and that asymmetry is deliberate rather than an
        oversight: sun is subtracted at learning time, where what happened is known, and
        not added at planning time, where it would rest on a cloud forecast. Leaving it
        out makes the plan predict slightly slow, so the spa arrives early rather than
        late — the forgiving direction for an error nobody can remove.
        """
        amb = ambient if ambient is not None else self.effective_ambient()[0]
        if amb is None or not any(r for r in self.heat_rate_buckets_norm):
            return None
        rates = []
        for index, stored in enumerate(self.heat_rate_buckets_norm):
            if stored is None:
                rates.append(None)
                continue
            k, _ = self.ambient_k_for_band(index)
            rates.append(expand_rate(stored, amb, k))
        return rates

    def normalised_minutes(self, from_temp, to_temp, *, ambient=None) -> float | None:
        """What the bucket model would predict if its rates had been normalised.

        The third shadow, beside the physical model. Same span, same ambient, same
        segmentation — the only difference is that each band's rate was stored at a fixed
        reference and priced back out, instead of being stored as whatever the weather
        happened to be when it was learned.

        The model's own ambient correction is switched off here rather than left running:
        the rates handed to it already carry the correction, and applying it twice is the
        one way this change can be worse than no change at all.
        """
        rates = self.normalised_bucket_rates(ambient)
        if rates is None or all(r is None for r in rates):
            return None
        predictor = HeatPredictor.from_coordinator(self)
        predictor.buckets = rates
        predictor.band_fits = {}
        predictor.ambient_temp = predictor.ambient_baseline
        # The session scalar is 1.0 at the moment a session opens, which is when this is
        # called, so pinning it changes nothing today. Pinned anyway so that the shadow
        # keeps measuring the normalisation alone if it is ever called mid-session.
        predictor.session_scalar = 1.0
        predictor.fresh_buckets = frozenset()
        return predictor.heating_minutes(from_temp, to_temp)

    def newton_minutes(self, from_temp, to_temp, *, ambient=None) -> float | None:
        """What the physical model would predict for this span, or None if it cannot.

        Uses the fit as it stands *now*, so calling it when a session opens gives a
        genuinely out-of-sample prediction: the traverses of that session have not been
        recorded yet and cannot have informed it.
        """
        fit = self.newton_fit()
        if fit is None:
            return None
        # Falls back down the chain rather than to None: the physical model needs an
        # absolute air temperature, so with none it stops answering altogether. A
        # seasonal average keeps it roughly right instead of switching it off.
        amb = ambient if ambient is not None else self.effective_ambient()[0]
        return newton_heating_minutes(
            from_temp, to_temp, amb, fit["tau_h"], fit["asymptote_lift_c"])

    # How often the forecast is re-read after a success. The call itself is cheap — see
    # below — but it crosses the service bus, and the data behind it only changes hourly.
    _FORECAST_TTL_S = 1800
    # And how soon after a *failure*, which is a different question and was briefly the
    # same one. The success interval exists to avoid asking a working API more often than
    # its data changes; it has nothing to say about how soon to retry a broken one. While
    # a failure consumed the full half hour, three consecutive failures — the point at
    # which the user is told — took an hour and a half, so disabling a weather
    # integration produced no repair notice for most of the afternoon. Found by doing
    # exactly that and waiting.
    _FORECAST_RETRY_S = 300

    async def _refresh_forecast(self) -> None:
        """Re-read the hourly forecast from the configured weather entity.

        Uses the `weather.get_forecasts` action with `return_response`, which is the only
        public route a custom integration has. The alternatives were both checked and
        rejected: `weather/subscribe_forecast` is the websocket API and is reachable from
        the frontend only, and `WeatherEntity.async_subscribe_forecast` — though public —
        is documented "Called by websocket API", is called from nowhere else in core, and
        would mean reaching another domain's entity object through the `entity_component`
        internals that no component touches cross-domain.

        **It cannot cause an upstream fetch.** `met`'s `_async_forecast_hourly` is a
        `@callback` returning `self._forecast(True)` — data its own coordinator has
        already retrieved. So this reads met's cache and never met.no, which matters
        because fetching met.no ahead of its expiry is how an installation gets banned.

        Failure is not an error. No weather entity, an entity without hourly support, or
        a service that raises all leave the previous rows in place and let planning fall
        back to the instantaneous reading, which is what it used before any of this.
        """
        entity_id = self.weather_entity
        if not entity_id:
            self._forecast_rows = []
            self.forecast_resolution = None
            return
        now = time.time()
        if self._forecast_next_at is not None and now < self._forecast_next_at:
            return
        # Assume success; the failure paths pull it back in to the retry interval.
        self._forecast_next_at = now + self._FORECAST_TTL_S
        self._forecast_fetched_at = now
        try:
            rows, resolution = [], None
            for kind in self._supported_forecast_kinds(entity_id):
                try:
                    response = await self.hass.services.async_call(
                        "weather", "get_forecasts",
                        {"entity_id": entity_id, "type": kind},
                        blocking=True, return_response=True,
                    )
                except Exception as err:                      # noqa: BLE001
                    # An entity may advertise a kind and still refuse it. Try the next.
                    _LOGGER.debug("Forecast %s from %s refused: %s", kind, entity_id, err)
                    continue
                raw = ((response or {}).get(entity_id) or {}).get("forecast") or []
                rows = self._forecast_rows_from(raw, entity_id)
                if rows:
                    resolution = kind
                    break
            self._forecast_rows = rows
            self.forecast_resolution = resolution
            if rows:
                self._forecast_failures = 0
                if self._forecast_failed:
                    self._forecast_failed = False
                    _LOGGER.info("Forecast available again from %s (%d %s entries)",
                                 entity_id, len(rows), resolution)
                self._async_update_forecast_repair(True)
            else:
                self._note_forecast_failure(
                    entity_id, "it offers no usable forecast")
        except Exception as err:                              # noqa: BLE001
            # Deliberately broad: this is an optional refinement, and no failure of it
            # may take out a schedule that worked perfectly well without it.
            self._note_forecast_failure(entity_id, str(err))

    # How many consecutive failures before the user is told.
    #
    # Not one. A weather integration is briefly unavailable at every Home Assistant
    # restart, and a repair notice that appears on every reboot and clears a minute
    # later is one people learn to ignore — which costs more than it saves, because the
    # notice only matters when the condition persists. At a half-hour refresh this is an
    # hour and a half of genuinely missing weather.
    _FORECAST_FAILURES_BEFORE_REPAIR = 3
    _REPAIR_FORECAST = "weather_forecast_unavailable"

    def _note_forecast_failure(self, entity_id, detail) -> None:
        """One failed refresh: log the first, raise the repair once it persists."""
        self._forecast_failures = getattr(self, "_forecast_failures", 0) + 1
        # Retry sooner than the success interval. See _FORECAST_RETRY_S.
        self._forecast_next_at = time.time() + self._FORECAST_RETRY_S
        if not self._forecast_failed:
            self._forecast_failed = True
            _LOGGER.info(
                "No usable forecast from %s (%s) — planning from the current outdoor "
                "temperature instead", entity_id, detail)
        if self._forecast_failures < self._FORECAST_FAILURES_BEFORE_REPAIR:
            return
        # Guarded here as well as inside the repair call, and for a specific reason:
        # this method is invoked from `_refresh_forecast`'s own except handler, so an
        # exception raised here escapes into `_async_update_data`, becomes an update
        # failure, and takes every entity of this integration unavailable at once. A
        # repair notice is the least important thing happening on the poll.
        try:
            state = self.hass.states.get(entity_id) if entity_id else None
            self._async_update_forecast_repair(
                False,
                "no weather entity is configured" if not entity_id
                else "the entity is missing" if state is None
                else f"the entity is {state.state}"
                if state.state in ("unknown", "unavailable") else detail)
        except Exception as err:                              # noqa: BLE001
            _LOGGER.debug("Could not raise the forecast repair issue: %s", err)

    def _async_update_forecast_repair(self, available: bool, detail: str = "") -> None:
        """Raise or clear a repair issue about the weather source.

        The idea is borrowed from Better Thermostat, which flags a missing outside
        temperature sensor the same way. What makes it worth having is that a degraded
        mode becomes *visible*: predictions go on working here either way — from the
        current reading, and then from the seasonal average — so this is a warning about
        accuracy and never an error about function.

        Not fixable in place. The fix is in the weather integration or in this
        integration's own options, and offering a repair flow that could do neither
        would be worse than a plain explanation.
        """
        try:
            from homeassistant.helpers import issue_registry as ir
        except ImportError:                                   # pragma: no cover
            return
        entry = getattr(self, "config_entry", None)
        issue_id = f"{self._REPAIR_FORECAST}_{getattr(entry, 'entry_id', 'mspa')}"
        try:
            if available:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                return
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=self._REPAIR_FORECAST,
                translation_placeholders={
                    "entity_id": self.weather_entity or "unknown",
                    "detail": detail or "no forecast data",
                },
            )
        except Exception as err:                              # noqa: BLE001
            # A repair notice failing must never take out a poll.
            _LOGGER.debug("Could not update the forecast repair issue: %s", err)

    # Preference order. Hourly is what the maths wants; the others are what some
    # integrations have. A daily entry still says more about tomorrow morning than this
    # evening's thermometer does.
    _FORECAST_KINDS = (("hourly", 2), ("twice_daily", 4), ("daily", 1))

    def _supported_forecast_kinds(self, entity_id):
        """Which forecast types this entity advertises, best first.

        `supported_features` is a bitfield of WeatherEntityFeature: DAILY 1, HOURLY 2,
        TWICE_DAILY 4. An entity may advertise any combination including none — a
        weather entity is not required to offer a forecast at all — so this can return
        an empty list, which is a normal outcome and not an error.

        Falls back to trying everything when the attribute is missing or unreadable
        rather than concluding there is nothing: some integrations under-declare, and a
        refused call costs one debug line.
        """
        state = self.hass.states.get(entity_id)
        if state is None:
            return []
        try:
            features = int(state.attributes.get("supported_features") or 0)
        except (TypeError, ValueError):
            features = 0
        if features <= 0:
            return [kind for kind, _bit in self._FORECAST_KINDS]
        return [kind for kind, bit in self._FORECAST_KINDS if features & bit]

    def _forecast_rows_from(self, raw, entity_id):
        """Sanitise a forecast response into [(utc datetime, °C)].

        Everything here is a real way this goes wrong rather than defensive padding:

        * **Units.** `_convert_forecast` in core converts to the *user's* display unit,
          not to Celsius. A °F household would otherwise have had Fahrenheit numbers
          treated as Celsius, which is not a small error — it is a spa that never heats.
        * **Missing temperatures.** `datetime` is the only Required key on the Forecast
          TypedDict; `temperature` is optional and explicitly nullable.
        * **Daily highs.** A daily entry's `temperature` is the day's *high*, with the
          low in `templow`. Planning a night-time heat-up from the daily high would be
          wrong in the expensive direction, so the two are averaged where both exist.
        * **Unparseable or naive datetimes**, which are skipped and normalised
          respectively.
        """
        state = self.hass.states.get(entity_id)
        unit = ((state.attributes.get("temperature_unit") if state else None) or "°C")
        fahrenheit = unit in ("°F", "F")
        rows = []
        for item in raw or ():
            if not isinstance(item, dict):
                continue
            when = item.get("datetime")
            temp = item.get("temperature")
            low = item.get("templow")
            if when is None:
                continue
            values = [v for v in (temp, low) if v is not None]
            if not values:
                continue
            try:
                value = sum(float(v) for v in values) / len(values)
                # Normalised here rather than through dt_util, so the result is a real
                # datetime under test as well as in production. A naive stamp is taken
                # as UTC, which is what Home Assistant emits when it emits one at all.
                moment = datetime.fromisoformat(str(when))
                moment = (moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None
                          else moment.astimezone(timezone.utc))
            except (TypeError, ValueError):
                continue
            if fahrenheit:
                value = (value - 32.0) * 5.0 / 9.0
            rows.append((moment, value))
        # A forecast entirely in the past is not a forecast, it is a stale response —
        # and it is the coordinator that has to notice, because the pure window function
        # has no clock. Distance past the end of a *live* forecast is a different thing
        # and is handled there.
        if rows and max(t for t, _v in rows) < datetime.now(timezone.utc):
            _LOGGER.debug("Forecast from %s is entirely in the past — discarding",
                          entity_id)
            return []
        return rows

    def forecast_ambient_for(self, finish_utc, from_temp, to_temp):
        """Mean outdoor temperature to price a heat-up with.

        Two callers, one mechanism. Pass `finish_utc` to plan a schedule, where the
        finish is fixed and the start is what has to be worked out. Pass None for a run
        already under way, where the start is now and the finish is derived — the window
        is the remainder of the run either way, so the same average answers both.

        The duration and the window it averages over each depend on the other, so this
        iterates: estimate with what it has, take the mean over the window that implies,
        re-estimate. Two rounds is enough, the second moving the answer by well under a
        minute, and it is a contraction — a warmer mean shortens the run, which pulls the
        window back into weather that is warmer again only by a fraction.

        Returns (mean_c, kind) or None when there is no forecast to work from.
        """
        rows = getattr(self, "_forecast_rows", None)
        if not rows:
            return None
        minutes = self.heating_minutes(from_temp, to_temp)
        result = None
        for _ in range(2):
            if minutes is None or minutes <= 0:
                return None
            end = finish_utc if finish_utc is not None else (
                datetime.now(timezone.utc) + timedelta(minutes=minutes))
            got = forecast_window_mean(rows, end, minutes / 60.0)
            if got is None:
                return None
            mean, _n, kind = got
            result = (mean, kind)
            minutes = self.heating_minutes(from_temp, to_temp, ambient=mean)
        return result

    def effective_ambient(self):
        """The best outdoor temperature available, and where it came from.

        A chain rather than a single reading, because each rung fails differently and
        the rung below is always better than nothing:

        1. the forecast mean, handled by the callers that know their own window;
        2. the current reading, which is what everything used before;
        3. `ambient_baseline`, the slow seasonal EMA of the conditions this spa has
           actually learned its rates under.

        Three is worth more than it looks, and only for the physical model. The bucket
        correction works on the *deviation* from the baseline, so falling back to the
        baseline gives a factor of exactly 1.0 — the same as having no reading at all.
        Newton's law needs an absolute air temperature, and with none it declines
        entirely: the shadow goes blank and a spa running on the physical model falls
        back to buckets. A seasonal average lets it keep answering, roughly, instead of
        stopping. That is the difference between degraded and off.
        """
        if self.ambient_temp is not None:
            return self.ambient_temp, "now"
        if self.ambient_baseline is not None:
            return self.ambient_baseline, "baseline"
        return None, "none"

    def live_ambient_for(self, from_temp, to_temp):
        """The rolling version, for a heat-up happening now.

        Worth more than the schedule case, not less. Mid-run at the pre-dawn minimum the
        instantaneous reading is the coldest hour of the night while every remaining hour
        is warmer: on an autumn profile that reads 40% long at 04:00, nearly five hours,
        against 1% for the rolling mean. It is also exactly when someone looks at Ready
        at, and it is what makes an estimate sit still all night and then race forward
        after dawn.

        The window shrinks as the run proceeds, so the mean converges on the near-term
        forecast of its own accord rather than needing to be told to.
        """
        return self.forecast_ambient_for(None, from_temp, to_temp)

    def _tub_is_disturbed(self) -> bool:
        """Whether the spa is in a state where its heating rate cannot be measured.

        Bubbles or jets mean the tub is in use or being cleaned — never part of a heating
        cycle. Either way the cover is off, air or water is being driven through, and
        what is being measured is the evening rather than the spa.

        The signal is one-way, and that is the whole of how it is used. A switch being
        *on* is conclusive: stop recording. A switch being *off* concludes nothing — the
        cover comes off before anyone reaches for a switch, and plenty of soaks happen
        with neither running. So this can only ever add a reason to discard; it can never
        be read as permission to trust a span.

        Everything that says a span *is* trustworthy comes from watching the water
        instead — see `_window_looks_unmeasurable`. Once either has fired the flag
        persists to the end of the band, because the pieces after a disturbance are
        measuring the recovery rather than the spa.
        """
        data = getattr(self, "_last_data", None) or {}
        return data.get("bubble") == "on" or data.get("jet") == "on"

    # A heating spa whose water is *falling* is not being measured — something is taking
    # heat out faster than a 2 kW heater puts it in, which in practice means the cover is
    # off in weather. Unambiguous, and needs no model to detect.
    #
    # Below this fraction of what the curve expects, a span is treated the same way. The
    # threshold is deliberately generous: the danger of a tighter one is circular, since a
    # model that is wrongly high would reject the very evidence that would correct it. It
    # is applied only once the band has enough observations to have a real expectation.
    _UNMEASURABLE_RATE_FRACTION = 0.4
    _EXPECTATION_NEEDS_N = 10.0

    def _window_looks_unmeasurable(self, band, from_temp, rate) -> str | None:
        """Why this span cannot be learned from, or None if it can.

        Watches the water rather than the accessories, which matters because the
        accessories lag: the cover is off for some minutes before anyone switches
        anything on. It also catches a cover simply left open, where no switch is touched
        at all.
        """
        if rate is None:
            return None
        if getattr(self, "ready_latched", False):
            # Already at temperature. Whatever the heater does now is maintenance against
            # losses, not a heat-up, and the tub is at its most likely to be in use — so
            # this is where the noisiest readings live and none of them are wanted.
            return "the spa was already up to temperature"
        if rate <= 0:
            return "the water was falling while the heater was on"
        if rate > _MAX_HEAT_RATE:
            # Faster than any heater can manage, so the water was changed rather than
            # heated — a top-up with hot water, most likely. Worth flagging rather than
            # merely discarding: a fill alters how much water there is, so the rest of
            # this band is measuring a different tub, and the mixing that follows is not
            # a heating rate at all. A cold fill shows up the other way, as a sudden fall
            # caught by the test above.
            return (f"{rate:.1f} °C/h is faster than the heater can manage — "
                    f"the water was probably topped up")
        st = self._band_stats.get(str(int(band)))
        if not st or st["n"] < self._EXPECTATION_NEEDS_N:
            return None                       # no expectation worth measuring against yet
        try:
            expected = self._predictor().bucket_rate(from_temp)
        except Exception:                     # a model that cannot answer is not evidence
            return None
        if expected and rate < expected * self._UNMEASURABLE_RATE_FRACTION:
            return (f"{rate:.2f} °C/h against about {expected:.2f} expected — "
                    f"the cover is probably off")
        return None


    @property
    def _window_condition(self) -> str | None:
        """The condition that prevailed for most of the traverse, or None.

        Modal rather than first or last: a five-hour band can start overcast and end in
        sun, and what matters for a solar confound is which it mostly was.
        """
        counts = getattr(self, "_window_condition_counts", None)
        if not counts:
            return None
        return max(counts.items(), key=lambda kv: kv[1])[0]

    def _seed_window_ambient(self, *, new_band: bool = True) -> None:
        """Start a fresh ambient window at the conditions the band is entered in.

        Zeroing instead of seeding leaves the mean covering only the polls *after* the
        anchor, which biases it toward the end of the traverse — measurably: a band
        crossed through 6, 10 and 14 °C reported 12.0 rather than 10.0, because the
        reading at the anchor was the one poll that never reached the accumulator. The
        anchor poll is the moment the band was entered and belongs in its mean.
        """
        self._window_amb_sum = float(self.ambient_temp) if self.ambient_temp is not None else 0.0
        self._window_amb_n = 1 if self.ambient_temp is not None else 0
        self._window_wind_sum = float(self.ambient_wind) if self.ambient_wind is not None else 0.0
        self._window_wind_n = 1 if self.ambient_wind is not None else 0
        _sol = self.solar_index()
        self._window_solar_sum = float(_sol) if _sol is not None else 0.0
        self._window_solar_n = 1 if _sol is not None else 0
        cond = getattr(self, "ambient_condition", None)
        self._window_condition_counts = {cond: 1} if cond else {}
        # The disturbance survives a mid-band re-anchor.
        #
        # Rejecting a sample re-anchors the window, so a spell with the cover off splits
        # one traverse into pieces — and the pieces after it would otherwise look clean.
        # They are not: the water has just been churned, the cover has only this moment
        # gone back on, and what is being measured is the recovery rather than the spa.
        # The flag is cleared when the band is genuinely left, which is also when the
        # traverse it belonged to is over.
        if new_band:
            self._window_disturbed = self._tub_is_disturbed()
        else:
            self._window_disturbed = self._window_disturbed or self._tub_is_disturbed()

    def _record_band_observation(self, band, from_temp, to_temp, hours, rate,
                                 *, usable: bool = True,
                                 bucket_learnable: bool = True):
        """Record one full band traverse, with the weather that prevailed across it.

        Each of these is a single clean point for the question the model currently
        answers with a hard-coded guess: how much does the outdoor temperature move
        *this* band's heating rate. `AMBIENT_SENSITIVITY` is (0.0, 0.02, 0.06) — three
        constants chosen from measurement on a different spa — and nothing in the
        integration has ever checked them against this one.

        The mean matters more than it looks. Ambient was previously recorded once per
        session, at the moment heating started: on 2026-08-25 that was 10.8 °C at 08:41,
        while the mid band was crossed between 12:22 and 17:58 in a warming afternoon,
        and the correction the session ran on was 20% out by the end. A band's own mean
        is the number its rate should be regressed against.

        The water span is kept rather than only the band index, because the physical
        quantity is the gap between water and air: loss scales with it, which is why the
        hot band is the weather-sensitive one. Storing both means either form can be
        fitted later without re-recording.
        """
        if not hours or hours <= 0 or rate is None:
            return
        amb = (self._window_amb_sum / self._window_amb_n
               if self._window_amb_n else self.ambient_temp)
        # Sun on the shell is an unmodelled heat input, and it is the confound most
        # likely to be mistaken for a result. A well-insulated tub can stop cooling
        # altogether on a bright afternoon, and during a *heating* traverse the same gain
        # inflates the measured rate — which pushes the fitted air coefficient up, which
        # is exactly the coefficient `newton_free_fit` tests. A ratio above 1.0 could be
        # Newton's law failing, or it could be the sun, and nothing recorded so far could
        # tell the two apart.
        #
        # Not modelled and not corrected for: the weather entity's own condition string
        # is recorded per traverse so the question becomes answerable later, on the same
        # principle as `delta_mean` — store what a fit might need rather than find out in
        # spring that it was not kept.
        condition = self._window_condition or getattr(self, "ambient_condition", None)
        wind = (self._window_wind_sum / self._window_wind_n
                if self._window_wind_n else self.ambient_wind)
        _solar = self._window_solar()
        water_mean = (float(from_temp) + float(to_temp)) / 2.0
        self._band_observations.append({
            "at": datetime.now(timezone.utc).isoformat(),
            # Kept even when it cannot be learned from. A discarded traverse still says
            # what happened, and a run of them is how a fault shows itself — an empty
            # record would look like a spa that simply was not used.
            "usable": bool(usable),
            # Whether a bucket was allowed to learn from it. False for a span outside
            # 20-39 °C, which the physical model still uses — see the call site.
            "bucket_learnable": bool(bucket_learnable),
            "disturbed": bool(self._window_disturbed),
            "band": int(band),
            "from_temp": round(float(from_temp), 2),
            "to_temp": round(float(to_temp), 2),
            "hours": round(float(hours), 4),
            "rate": round(float(rate), 4),
            "water_mean": round(water_mean, 2),
            "ambient_mean": round(float(amb), 2) if amb is not None else None,
            "wind_mean": round(float(wind), 2) if wind is not None else None,
            # The condition that prevailed for most of the traverse, e.g. "sunny".
            "condition": condition,
            # The regressor the physics actually wants, stored so a fit need not
            # reconstruct it and cannot reconstruct it differently.
            "delta_mean": (round(water_mean - float(amb), 2)
                           if amb is not None else None),
            # Sun on the cover over the traverse, 0-1. The `condition` above says what the
            # sky was called; this says how much sun that was worth at this latitude and
            # hour, which is the form a regression can use.
            "solar_mean": (round(float(_solar), 3) if _solar is not None else None),
        })
        self._band_observations = (
            self._band_observations[-self._BAND_OBSERVATIONS_MAX:])
        # The per-band running fit is the *bucket* model's weather response, so it takes
        # only spans a bucket could have learned from. A 6→20 chord belongs in the record
        # and in the physical fit, and would misdescribe the cold bucket's sensitivity.
        if usable and bucket_learnable:
            self._accumulate_band_stats(
                band, float(rate), amb if amb is None else float(amb),
                None if amb is None else water_mean - float(amb),
                None if _solar is None else float(_solar))
        _LOGGER.debug(
            "Band observation: band %d, %.1f→%.1f °C in %.2f h = %.3f °C/h, "
            "ambient mean %s °C (water-air %s)",
            band, from_temp, to_temp, hours, rate,
            f"{amb:.1f}" if amb is not None else "n/a",
            f"{water_mean - amb:.1f}" if amb is not None else "n/a",
        )

    def _track_heating_rate(self, curr_temp, heat_state, now_mono: float) -> None:
        """Sample the observed heating rate over a growing per-bucket window.

        Only samples in full-heat mode (heat_state == 3) to avoid preheat and
        cooling skew.

        The first crossing after the heater engages is phase-uncertain: the
        temperature reports in 0.5 °C bands, so the anchor set at heater-on
        sits at an unknown position inside its band and the time to the first
        crossing measures that random phase, not the rate (~2x fast on
        average, arbitrarily fast when the water started near a boundary).
        That crossing re-anchors only — the anchor is then exactly on a band
        boundary — and learning starts from the second crossing.

        From there the anchor is *held*, so each sample measures from the first
        boundary reached in this bucket to the current one rather than from the
        previous crossing.  Every crossing lands exactly on a band boundary, so
        any boundary-to-boundary span is equally phase-exact — a wider span is
        no more biased, and much less noisy, because rate is delta/elapsed and a
        few minutes of report-timing jitter matters far less over hours than
        over one 30-minute step.

        Measured on the 2026-08-06 session (22 samples): per-step sampling gave
        18% noise in the cold bucket and dragged its stored rate to 0.98 °C/h
        against a realised 1.14; the growing window gives 7% and 1.08.  In the
        mid bucket, 3% becomes 1% (0.4% once the span reaches 2 °C), converging
        on 0.958 °C/h — exactly that bucket's realised rate.  It also absorbs
        paired reporting glitches that per-step sampling cannot: that session
        contained 27.5→28.0 at 0.51 °C/h immediately followed by 28.0→28.5 at
        29.5 °C/h — one late report then one early — where the out-of-bounds
        second is rejected and the spuriously slow first is learned.

        The window closes when the water leaves the anchor's bucket (each bucket
        must be measured on its own, since they model different loss regimes) or
        when a sample is rejected (a bad span is never re-used).  Heater-off
        resets it entirely via the branch below, so a window never spans an
        interruption.

        Successive estimates from a growing window share most of their data, so
        the per-crossing EMA double-counts the early samples and its effective
        time constant is shorter than nominal.  That is harmless here — the
        sequence it averages is smooth and converging rather than noisy — but it
        is why the EMA must not be re-tuned on the assumption that samples are
        independent.
        """
        if heat_state == _HEAT_STATE_FULL and curr_temp is not None:
            # The cooling recorder's anchor cannot outlive the run that interrupts it.
            # Kept, the first crossing after the heater stops would be measured from a
            # temperature read before it started, and the log would carry a cooling row
            # with a positive rate spanning a whole heat-up. The same mistake as reusing
            # the heating path's previous crossing, from the other side.
            self._idle_prev_temp = None
            # The nowcast's weather, time-weighted over the interval between crossings.
            # Before anything else in this branch, so a poll that completes a crossing
            # has the interval it was reached through already accumulated.
            self.accumulate_nowcast_conditions(now_mono)
            if self._rate_last_temp is None:
                # First poll in heat mode — set a phase-uncertain anchor.
                self._rate_last_temp = curr_temp
                self._rate_last_time = now_mono
                self._seed_window_ambient()
                self._rate_prev_temp = curr_temp
                self._rate_first_step = True
            elif curr_temp != self._rate_prev_temp:
                # A genuine change since the previous poll.  This must be tested
                # against the previous *reading*, not against the window anchor:
                # the anchor is deliberately held across several crossings, so
                # comparing to it stays true on every poll until the next change
                # and re-learns the same span once per poll with an ever-growing
                # elapsed time.  Observed 2026-08-07: one 36.5→37.0 crossing
                # re-learned every 30 s for twelve minutes, walking bucket[2]
                # from 1.040 down to 0.822.
                self._rate_prev_temp = curr_temp
                if self._rate_first_step:
                    # First crossing: position information only.  Keep the
                    # existing learned rates driving the estimates.
                    _LOGGER.info(
                        "Heat rate: first crossing %.1f→%.1f°C after heater-on "
                        "is phase-uncertain — anchored, not learned",
                        self._rate_last_temp, curr_temp,
                    )
                    self._rate_first_step = False
                    self._rate_last_temp = curr_temp
                    self._rate_last_time = now_mono
                    self._seed_window_ambient()
                    # The thermal model counts this crossing too, but does not anchor
                    # on it — see note_thermal_crossing for why the first bands after
                    # heater-on are discarded rather than measured.
                    self.note_thermal_crossing(now_mono, curr_temp)
                    return
                # Temperature has changed — elapsed time since the window anchor
                # is the true duration of the whole boundary-to-boundary span.
                elapsed_hours = (now_mono - self._rate_last_time) / 3600
                if self._tub_is_disturbed():
                    self._window_disturbed = True
                if self.ambient_temp is not None:
                    self._window_amb_sum += float(self.ambient_temp)
                    self._window_amb_n += 1
                    _cond = getattr(self, "ambient_condition", None)
                    if _cond:
                        counts = getattr(self, "_window_condition_counts", None)
                        if counts is None:
                            counts = self._window_condition_counts = {}
                        counts[_cond] = counts.get(_cond, 0) + 1
                if self.ambient_wind is not None:
                    self._window_wind_sum += float(self.ambient_wind)
                    self._window_wind_n += 1
                _sol = self.solar_index()
                if _sol is not None:
                    self._window_solar_sum += float(_sol)
                    self._window_solar_n += 1
                anchor_bucket = _heat_bucket_index(self._rate_last_temp)
                accepted = False
                if elapsed_hours >= _MIN_RATE_SAMPLE_HOURS:
                    delta = curr_temp - self._rate_last_temp
                    rate = delta / elapsed_hours  # guarded: elapsed_hours > 0
                    # Before the branches: a span that cannot be learned from is still
                    # recorded, and the record needs to know whether it was in range.
                    _in_learn_range = in_learning_range(self._rate_last_temp, curr_temp)
                    # Bound here rather than in the accepted branch: a span that cannot
                    # be learned from still belongs to a band, and is still recorded.
                    _bi = anchor_bucket
                    _why = (self._window_looks_unmeasurable(
                                anchor_bucket, self._rate_last_temp, rate)
                            or ("the tub was in use — bubbles or jets ran"
                                if self._window_disturbed else None))
                    if _why:
                        self._window_disturbed = True
                        _LOGGER.info(
                            "Heat rate sample %.3f °C/h ignored: %s", rate, _why
                        )
                    elif _MIN_HEAT_RATE <= rate <= _MAX_HEAT_RATE:
                        accepted = True
                        if self.computed_heat_rate is None:
                            self.computed_heat_rate = rate
                        else:
                            self.computed_heat_rate = (
                                _EMA_ALPHA * rate
                                + (1 - _EMA_ALPHA) * self.computed_heat_rate
                            )
                        # The window anchor is the *start* temperature of the span.
                        # Weight the sample by how much of the bucket it measured, and
                        # recompute from the value the window started at.
                        #
                        # Samples from a growing window are nested — each shares most
                        # of its data with the last — so feeding every one into an EMA
                        # at full weight compounds the same evidence repeatedly, and
                        # weights the shortest, least representative span exactly as
                        # heavily as the longest. Measured on 2026-08-12: the first
                        # mid-bucket sample covered 0.5 °C of a 7 °C bucket and moved
                        # its rate 9.9% (0.93 → 1.02), while the tenth covered 5.0 °C,
                        # had converged on the truth, and moved it 1.3%. The bucket
                        # finished at 0.988 against a realised 0.947, and every nudge
                        # in between shifted the ETA — most of the residual wobble.
                        #
                        # Recomputing from `_bucket_base_value` makes the update
                        # idempotent with respect to nesting: ten nested samples land
                        # where the last one alone would.
                        if self._bucket_base_bucket != _bi:
                            self._bucket_base_bucket = _bi
                            self._bucket_base_value = self.heat_rate_buckets[_bi]
                            self._bucket_base_value_norm = \
                                self.heat_rate_buckets_norm[_bi]
                        _bp = self._bucket_base_value
                        _span = abs(curr_temp - self._rate_last_temp)
                        _alpha = _EMA_ALPHA * min(1.0, _span / _BUCKET_SPAN_FULL_C)
                        # The outer buckets learn over a bounded span, like the
                        # middle one.
                        #
                        # Left open-ended the hot bucket absorbed the 39-40 tail, where
                        # a session with a 40 °C setpoint spends its slowest hour, and
                        # the chord it settled on described neither half. Bounded at 39
                        # the rate above is extrapolated instead, which the recordings
                        # say costs nothing: across five sessions the final half degree
                        # runs at 1.05x the degree below it, flat within the noise of a
                        # 0.5 °C span. Errors there also fall on the forgiving side —
                        # the water is heating faster than modelled, so the spa is ready
                        # sooner than promised rather than later.
                        #
                        # The cold bucket is bounded at 20 for symmetry. Nothing in the
                        # archive goes below 22, so this only refuses to learn from a
                        # span nobody has recorded.
                        if _in_learn_range:
                            self.heat_rate_buckets[_bi] = (
                                _alpha * rate + (1 - _alpha) * _bp
                            ) if _bp is not None else rate
                            # The same sample, restated at AMBIENT_REF_C before being
                            # learned from, so what is stored describes the spa rather
                            # than the evening it was measured on. Cold crossings happen
                            # at the start of a run and hot crossings at the end, so
                            # without this the two bands are systematically learned under
                            # different weather and the curve flattens a little every
                            # session. Parallel and inert: nothing reads these yet.
                            _amb_eff = self._window_sol_air()
                            _k, _k_src = self.ambient_k_for_band(_bi)
                            _rate_norm = normalise_rate(rate, _amb_eff, _k)
                            if _rate_norm is not None and _rate_norm > 0:
                                _bpn = self._bucket_base_value_norm
                                self.heat_rate_buckets_norm[_bi] = (
                                    _alpha * _rate_norm + (1 - _alpha) * _bpn
                                ) if _bpn is not None else _rate_norm
                                _LOGGER.debug(
                                    "Bucket[%d] normalised: %.3f °C/h at %.1f °C "
                                    "→ %.3f at %.0f °C (k=%.4f, %s) → stored %.3f",
                                    _bi, rate, _amb_eff if _amb_eff is not None else 0.0,
                                    _rate_norm, AMBIENT_REF_C, _k, _k_src,
                                    self.heat_rate_buckets_norm[_bi])
                            self._session_fresh_buckets.add(_bi)
                        else:
                            _LOGGER.debug(
                                "Heat rate sample %.3f °C/h not learned: %.1f→%.1f °C "
                                "lies outside the %.0f-%.0f learning range",
                                rate, self._rate_last_temp, curr_temp,
                                HEAT_BUCKET_LEARN_MIN, HEAT_BUCKET_LEARN_MAX,
                            )
                        # Track the baseline outdoor temperature under which
                        # rates are being learned, so the ambient correction
                        # knows what "normal" looks like for this spa.  Slow
                        # EMA so it reflects the seasonal norm, not one night.
                        # Seed from a neutral default (not the first, possibly
                        # cold, reading) so a cold night registers as
                        # below-normal immediately rather than after the EMA
                        # slowly drifts up.
                        if self.ambient_temp is not None:
                            base = (
                                self.ambient_baseline
                                if self.ambient_baseline is not None
                                else AMBIENT_BASELINE_DEFAULT
                            )
                            self.ambient_baseline = (
                                AMBIENT_BASELINE_ALPHA * self.ambient_temp
                                + (1 - AMBIENT_BASELINE_ALPHA) * base
                            )
                        # The first bucket to receive data in this session becomes
                        # the scalar source.  Its observations are compared against
                        # the stored base to derive an ambient-condition factor that
                        # is applied to all *other* buckets that haven't been
                        # observed yet this session.
                        if self._session_scalar_bucket is None and _bp is not None:
                            self._session_scalar_bucket = _bi
                        if _bi == self._session_scalar_bucket and _bp is not None:
                            ratio = max(0.5, min(2.0, rate / _bp))
                            self._session_scalar = 0.4 * ratio + 0.6 * self._session_scalar
                            _LOGGER.debug(
                                "Session scalar → %.3f (bucket[%d] ratio actual/base=%.3f)",
                                self._session_scalar, _bi, ratio,
                            )
                        _LOGGER.info(
                            "Heat rate sample %.3f °C/h over %.1f °C / %.1f h "
                            "(EMA → %.3f °C/h, bucket[%d] → %.3f °C/h)",
                            rate, delta, elapsed_hours, self.computed_heat_rate,
                            _bi, self.heat_rate_buckets[_bi],
                        )
                    else:
                        _LOGGER.info(
                            "Heat rate sample %.3f °C/h rejected (out of bounds)", rate
                        )
                # Close the window only when it must be: the water has left the
                # anchor's bucket (the next bucket models a different loss regime
                # and is measured on its own), or the sample was rejected (a bad
                # span must never be re-used).  Otherwise hold the anchor so the
                # span keeps widening and the estimate keeps improving.
                #
                # The zone, not the bucket. Everything below HEAT_BUCKET_LEARN_MIN is one
                # bucket with the 20-30 range, so an anchor set at the start of a cold
                # session sat there until 30 — and in_learning_range tests the *from*
                # temperature, so every sample a session starting at 15 could offer was
                # 15→x and every one was refused, the complete 20→30 traverse included.
                # Refusing a full traverse of the cold bucket because the session began
                # below it throws away the one measurement that stretch exists to make.
                # Re-anchoring at 20 turns it back into an ordinary chord.
                _left_the_band = (learning_anchor_zone(curr_temp)
                                  != learning_anchor_zone(self._rate_last_temp))
                # Recorded whether or not a bucket may learn from it, and that split is
                # deliberate. The 20 °C floor is a *bucket* constraint: the cold bucket
                # is a flat chord over 20-30 and a span from well below it describes
                # something else, so letting one in would distort the rate other sessions
                # depend on. The physical model has no such problem — it regresses rate
                # against the water/air gap, and a span starting at 6 °C is simply a
                # measurement at a large gap, which is the observation it most wants and
                # is least likely to get.
                #
                # This costs one fresh fill to get wrong, and a fill is rare — twice a
                # year by plan on the installation this was written for, occasionally
                # once more for water quality, and reluctantly, because it is work and it
                # strains the well.
                #
                # Do not assume a fill temperature. Groundwater arrives near 6 °C, but
                # water buffered in an uninsulated outdoor tank for a week or two
                # equilibrates towards the air instead, so a fill can start anywhere from
                # a couple of degrees to the middle teens — and in late autumn it may be
                # *colder* than the well. Nothing here depends on the number; what it
                # depends on is that the span is recorded at all.
                #
                # Two things make it the best evidence this integration will ever get.
                # It varies the *water* by ten degrees or more in a single run at close
                # to constant outdoor temperature, which is what pins `tau` and separates
                # it from the air term. And it starts near a zero water/air gap, which is
                # where `rate_at_zero_gap` is measured directly rather than extrapolated
                # twenty-odd degrees beyond the data — that intercept is what carries the
                # thermal mass, so it is also what the implied volume rests on.
                # The thermal model measures its own chord. It used to share the bucket
                # window's, which meant sharing a definition neither of them wanted: the
                # bucket needs a chord that ends where its band ends, and the thermal fit
                # needs one long enough that 0.5 °C of quantisation is not half the
                # signal. See record_thermal_crossing.
                if accepted and elapsed_hours > 0:
                    self.note_thermal_crossing(now_mono, curr_temp)

                if _left_the_band and elapsed_hours > 0:
                    # A whole band, entered and left at its edges, measured against the
                    # weather that prevailed while it was crossed. That is the observation
                    # a per-band ambient sensitivity has to be fitted from, and until now
                    # it was computed, used once for the EMA, and discarded: the stored
                    # history kept one ambient temperature per *session*, taken at its
                    # start, which describes a five-hour band not at all.
                    self._record_band_observation(
                        _bi, self._rate_last_temp, curr_temp, elapsed_hours, rate,
                        usable=bool(accepted) and not self._window_disturbed,
                        bucket_learnable=bool(_in_learn_range))
                if not accepted or _left_the_band:
                    self._rate_last_temp = curr_temp
                    self._rate_last_time = now_mono
                    self._seed_window_ambient(new_band=_left_the_band)
                    # A new window measures a new chord, so the value it recomputes from
                    # must be re-read rather than carried over from the window before it.
                    self._bucket_base_bucket = None
            # else: temperature unchanged — let elapsed time accumulate, don't touch anchor
        else:
            # Not heating, so this is where a cooldown is observed. Before the resets
            # below, which are about the heating window and say nothing about cooling.
            #
            # Preheat is not a cooldown: the heater is on and the water is about to
            # climb, so a crossing there measures nothing, and an anchor held across it
            # would date the next cooling row from before the run.
            if heat_state == 2:
                self._idle_prev_temp = None
            else:
                self._note_idle_crossing(curr_temp, now_mono)
            # Heater off/preheat — reset anchor so next on-cycle starts fresh
            # (and the next first crossing is treated as phase-uncertain again).
            self._rate_last_temp = None
            self._bucket_base_bucket = None      # heater off — next window re-bases
            self._rate_last_time = None
            self._rate_prev_temp = None
            self._rate_first_step = False
            # A chord that straddles the heater going off and coming back on is not a
            # heating measurement, so drop the partial one rather than let the next run
            # complete it.
            self._thermal_chord = []
            self._thermal_crossings_seen = 0
            self._thermal_hot_rejects = 0
            # Same for the nowcast window, and for the same reason — with one more: the
            # tub may be stratified again when the heater comes back, which is what
            # happened on 08.10.2026 when the power was restored.
            if self._nowcast_crossings:
                self.reset_nowcast_run()

    def _track_cooling_rate(self, curr_temp, heat_state, now_mono: float) -> None:
        """Sample the passive cooling rate from temperature drops.

        Subject to the same phase-uncertainty rule as heating: the anchor set
        when the heater stops is a 0.5 °C band value at an unknown internal
        position, so the first crossing re-anchors only and learning starts
        from the second.  This matters more here than for heating, because
        thermostat cycling re-arms the anchor on every heater cycle — each
        cycle previously injected one phase-biased (fast) sample into the
        cooling EMA.
        """
        _MIN_COOL_RATE = 0.01  # °C/h — below this is sensor drift
        _MAX_COOL_RATE = 3.0   # °C/h — above this is unusual for an insulated spa

        if heat_state not in (2, _HEAT_STATE_FULL) and curr_temp is not None:
            if self._cool_last_temp is None:
                # First poll in cooling mode — set a phase-uncertain anchor.
                self._cool_last_temp = curr_temp
                self._cool_last_time = now_mono
                self._cool_first_step = True
            elif curr_temp != self._cool_last_temp and self._cool_first_step:
                # First crossing since the heater stopped: position only.
                _LOGGER.info(
                    "Cool rate: first crossing %.1f→%.1f°C after heater-off "
                    "is phase-uncertain — anchored, not learned",
                    self._cool_last_temp, curr_temp,
                )
                self._cool_first_step = False
                self._cool_last_temp = curr_temp
                self._cool_last_time = now_mono
            elif curr_temp != self._cool_last_temp:
                # Temperature has changed — compute rate only for drops.
                elapsed_hours = (now_mono - self._cool_last_time) / 3600
                if elapsed_hours >= _MIN_RATE_SAMPLE_HOURS:
                    delta = curr_temp - self._cool_last_temp
                    if delta < 0:  # temperature actually dropped
                        rate = -delta / elapsed_hours  # positive °C/h
                        if _MIN_COOL_RATE <= rate <= _MAX_COOL_RATE:
                            if self.computed_cool_rate is None:
                                self.computed_cool_rate = rate
                            else:
                                self.computed_cool_rate = (
                                    _EMA_ALPHA * rate
                                    + (1 - _EMA_ALPHA) * self.computed_cool_rate
                                )
                            _LOGGER.info(
                                "Cool rate sample %.3f °C/h (EMA → %.3f °C/h)",
                                rate, self.computed_cool_rate,
                            )
                        else:
                            _LOGGER.debug(
                                "Cool rate sample %.3f °C/h rejected (out of bounds)", rate
                            )
                # Always advance anchor on any temperature change (rise or drop).
                self._cool_last_temp = curr_temp
                self._cool_last_time = now_mono
            # else: temperature unchanged — let elapsed time accumulate
        else:
            # Actively heating — reset cooling anchor so next off-cycle starts
            # fresh (its first crossing will again be phase-uncertain).
            self._cool_last_temp = None
            self._cool_last_time = None
            self._cool_first_step = False

    async def _check_schedule_trigger(
        self, current_temp: float | None, current_target: float | None
    ) -> None:
        """Start the heater autonomously when the schedule window opens.

        Fires at most once per schedule (guarded by _schedule_triggered).
        Skips if the heater is already running at the right temperature.
        Also handles the case where the spa is at or above the schedule target
        (cooling direction): minutes_needed == 0, so start_at == target_utc and
        the trigger fires at the scheduled time to ensure the setpoint and heater
        state are correct for maintenance once the water reaches target.
        """
        if self.scheduled_ready_at is None or self._schedule_triggered:
            return
        if current_temp is None:
            return

        target_temp = self.schedule_target_temp
        target_utc  = dt_util.as_utc(self.scheduled_ready_at)
        now_utc     = dt_util.utcnow()

        # A target well in the past is a stale plan, not a window that just opened.
        # Firing on it starts the heater for a session the user no longer wants —
        # reported 2026-08-08, where editing the schedule's *date* to a past day
        # (the only way to clear it before the Cancel button existed) turned the
        # heater on.  Inside the grace period the existing behaviour stands: a
        # target a few minutes ago should still confirm its setpoint, since that
        # is a window opening rather than an abandoned plan.
        if now_utc - target_utc > _SCHEDULE_STALE_AFTER:
            _LOGGER.info(
                "Heat schedule: target %s is %.1f h in the past — abandoning "
                "without starting the heater",
                target_utc.isoformat(),
                (now_utc - target_utc).total_seconds() / 3600,
            )
            self.clear_schedule("stale target", current_temp)
            return
        # Still being typed? See _SCHEDULE_SETTLE_S.
        set_at = self.scheduled_ready_set_at
        if set_at is not None:
            age_s = (now_utc - set_at).total_seconds()
            if age_s < _SCHEDULE_SETTLE_S:
                _LOGGER.debug(
                    "Heat schedule: ready time changed %.0f s ago — waiting for it to "
                    "settle (%d s) before acting", age_s, _SCHEDULE_SETTLE_S)
                return
            self.scheduled_ready_set_at = None

        # Plan from the in-band estimate, not the quantised reading, so the start
        # ramps instead of lurching a whole band at each crossing.  Falls back to the
        # reading whenever the estimate is not sound — see scheduling_temp.
        plan_temp = self.scheduling_temp()
        if plan_temp is None:
            plan_temp = current_temp
        # Plan with the weather expected across the run rather than the weather outside
        # now. A start committed at 22:00 for an 09:00 finish is the case this exists
        # for: the air falls all night and rises after dawn, and the reading at the
        # moment of committing describes neither.
        forecast = self.forecast_ambient_for(target_utc, plan_temp, target_temp)
        self.schedule_ambient = forecast[0] if forecast else None
        self.schedule_ambient_kind = forecast[1] if forecast else None
        minutes_needed = self.heating_minutes(
            plan_temp, target_temp,
            ambient=self.schedule_ambient if forecast else None)
        if minutes_needed is None:
            # No learned rate data yet.  If the scheduled time has already arrived,
            # fire immediately with 0 lead time — raising the setpoint now is
            # preferable to missing the window entirely.  If the time hasn't arrived
            # yet we can't know when to start, so wait for rate data.
            if now_utc >= target_utc:
                minutes_needed = 0.0
            else:
                return  # Will retry on next poll

        start_at = target_utc - timedelta(minutes=minutes_needed)

        # Log a meaningful shift in the planned start time (e.g. as the outdoor
        # temperature changes while waiting), so the ambient-driven rescheduling
        # is visible.  Recomputed every poll; only shifts > 15 min are logged.
        prev_start = self._last_computed_start_at
        if prev_start is None or abs((start_at - prev_start).total_seconds()) > 900:
            if prev_start is not None:
                eff = (
                    (self.schedule_target_temp - plan_temp) / (minutes_needed / 60.0)
                    if minutes_needed and plan_temp is not None
                    and self.schedule_target_temp is not None else None
                )
                _LOGGER.info(
                    "Heat schedule: start time moved %s → %s (%.0f min heat @%s, "
                    "outdoor=%s°C, baseline=%s°C)",
                    prev_start.isoformat(timespec="minutes"),
                    start_at.isoformat(timespec="minutes"),
                    minutes_needed,
                    f"{eff:.2f}°C/h" if eff is not None else "n/a",
                    f"{self.ambient_temp:.1f}" if self.ambient_temp is not None else "n/a",
                    f"{self.ambient_baseline:.1f}" if self.ambient_baseline is not None else "n/a",
                )
            self._last_computed_start_at = start_at

        if now_utc < start_at:
            return  # Not yet time

        heater_on = self._last_data.get("heater") == "on"

        _LOGGER.info(
            "Heat schedule: confirming setpoint %.1f°C (water %.1f°C, %.0f min before %s)",
            target_temp, current_temp, minutes_needed, target_utc.isoformat(),
        )
        # Set the flag BEFORE the first await so that if the debounce commit for a
        # new schedule fires during the API call (resetting the flag to False and
        # updating scheduled_ready_at), the new schedule is not accidentally marked
        # as already triggered once the awaits return.
        self._schedule_triggered = True
        # A new heating session is starting — clear the latch so the Ready at
        # sensor counts down to the new target rather than showing "Ready"
        # immediately from a previous session.
        self.ready_latched = False
        self.ready_latched_temp = None
        self.near_target   = False
        # Before the heater command, so the very first Ready at poll after firing
        # already shows this — not a stale-anchor estimate while heat_state catches up.
        self.adopt_thermal_hold(target_utc, target_temp)
        try:
            # Always confirm the setpoint at the scheduled time regardless of current
            # state — the setpoint must match the schedule target even when no heating
            # was needed (spa already warm, or warm-day epsilon case).
            await self.api.set_temperature_setting(target_temp)
            if not heater_on:
                await self.set_feature_state("heater", "on")
        except Exception as err:
            self._schedule_triggered = False  # allow retry on next poll
            # A fault does not clear by retrying, so the same message would otherwise
            # land at ERROR on every poll for as long as it persists.  Report each
            # distinct reason once and drop repeats to debug.
            msg = str(err)
            if msg != getattr(self, "_last_schedule_failure", None):
                self._last_schedule_failure = msg
                _LOGGER.error("Heat schedule: failed to start conditioning: %s", err)
            else:
                _LOGGER.debug(
                    "Heat schedule: still failing to start conditioning: %s", err
                )
        else:
            self._last_schedule_failure = None

    def thermal_model(self) -> ThermalModel:
        """The two-parameter model, seeded until this spa has measured its own.

        Seeds are measurements from a real installation rather than guesses, so a new
        spa starts somewhere physically sensible; both are replaced by the first
        observation. See docs/thermal-model.md.
        """
        return ThermalModel(
            self.thermal_a if self.thermal_a is not None else DEFAULT_A,
            self.thermal_tau_h if self.thermal_tau_h is not None else DEFAULT_TAU_H,
        )

    def forecast_segments(self, start_utc=None, max_hours=48.0):
        """The forecast as [(duration_hours, air_c)] from `start_utc` onward — R5.

        Built from the forecast's own rows, so the segment lengths are whatever the
        weather integration provides — hourly for most, six-hourly or daily for some.
        The first segment is trimmed to begin at `start_utc` rather than at the row
        boundary, which is the case the averaging approach gets wrong: a run beginning
        two hours into a six-hour block should be priced on the four hours it will
        actually spend there.

        The current reading is prepended as a short bridging segment when the forecast's
        first row starts later than now, so the opening minutes are priced on what is
        outside rather than on what is expected an hour hence.
        """
        rows = getattr(self, "_forecast_rows", None)
        if not rows:
            return []
        start = start_utc or dt_util.utcnow()
        if not isinstance(start, datetime):
            # Segments are placed in time, so without a real clock there are none to
            # place. Callers fall back to a flat air temperature, which is the same
            # thing this returns for an installation with no forecast at all.
            return []
        out, total = [], 0.0
        for i, (when, temp) in enumerate(rows):
            nxt = rows[i + 1][0] if i + 1 < len(rows) else None
            end = nxt if nxt is not None else when + timedelta(hours=1)
            if end <= start:
                continue
            begin = max(when, start)
            hours = (end - begin).total_seconds() / 3600.0
            if hours <= 0:
                continue
            if not out and begin > start and self.ambient_temp is not None:
                # Bridge the gap between now and the first row we can use, but only a
                # short one. A forecast whose first usable row is hours away is stale or
                # misaligned, and holding the current reading across that gap would
                # quietly price most of a run on a single instantaneous measurement —
                # the very thing R5 exists to prevent.
                bridge = (begin - start).total_seconds() / 3600.0
                if bridge > _FORECAST_MAX_BRIDGE_H:
                    return []
                if bridge > 0:
                    out.append((bridge, self.ambient_temp))
                    total += bridge
            out.append((hours, temp))
            total += hours
            if total >= max_hours:
                break
        return out

    def thermal_minutes(self, from_temp, to_temp, *, ambient=None) -> float | None:
        """Minutes to heat, under the thermal model.

        Walks the forecast segment by segment where one is available (R5), so a run
        spanning dawn is priced against the curve it will meet rather than against a
        single average of it. Falls back to a flat air temperature when there is no
        forecast, or when the run runs off the end of the one there is.

        `ambient` overrides the air used for the flat fallback. It does not suppress the
        piecewise walk: a caller passing a forecast mean wants the best answer
        available, and segments are strictly better than their own average.
        """
        model = self.thermal_model()
        segments = self.forecast_segments()
        if segments:
            minutes = model.heating_minutes_piecewise(from_temp, to_temp, segments)
            if minutes is not None:
                return minutes
        air = ambient if ambient is not None else self.ambient_temp
        if air is None:
            return None
        return model.heating_minutes(from_temp, to_temp, air)

    def learn_from_crossing(self, rate, water_mean, ambient) -> None:
        """One heating crossing. Both parameters come from here — R2, heating only.

        The run's crossings accumulate as (gap, rate) pairs. `A` is the intercept and is
        constrained by a single point, so it updates every crossing. `tau` is the slope
        and needs a lever: it updates only once the run has swung far enough in gap
        (R6), because a short lever gives a confident wrong answer silently — fitted on
        the first eight crossings of 11.09.2026 the slope says 18 h, and on all forty it
        says 65.6 h.
        """
        if None in (rate, water_mean, ambient):
            return
        gap = water_mean - ambient
        # R7: a crossing implying an impossible `A` is discarded here, before it can
        # enter the run's points. Rejecting it later would be too late — it would
        # already be inside the average and the slope.
        if a_from_heating(rate, water_mean, ambient, self.thermal_model().tau_h) is None:
            _LOGGER.debug(
                "Thermal: crossing rejected (rate %.3f at gap %.1f implies an "
                "impossible A)", rate, gap)
            return
        if self._thermal_points is None:
            self._thermal_points = []
        self._thermal_points.append((gap, rate))

        # `tau` is deliberately NOT updated here. Mid-run it is fitted to a partial
        # lever and gets it badly wrong: replaying 11.09.2026 from the seeds, the first
        # update lands at 37 h against 66 h for the same run's complete crossings and
        # 54-61 h measured from cooling — and it arrives as a 101-minute jump in the
        # displayed finish. The whole run is the smallest honest lever, so the fit
        # happens once, at the end, in finalise_thermal_run.
        sample = a_at_fixed_tau(self._thermal_points, self.thermal_model().tau_h)
        if sample is None:
            return
        self.thermal_a = blend(self.thermal_a, sample, A_ALPHA)
        self.thermal_a_n += 1
        # Deliberately not release_thermal_hold(). A completed chord is no longer what
        # ends the hold — the nowcast window settling is, because a chord can be measured
        # through water that has not mixed. See thermal_hold_finish.
        litres = implied_litres(self.thermal_a, self.heater_power_heat_w)
        _LOGGER.info(
            "Thermal A: %.3f °C/h from %d crossing(s) (rate %.3f at gap %.1f, "
            "tau %.1f) [n=%d%s]", self.thermal_a, len(self._thermal_points),
            rate, gap, self.thermal_model().tau_h, self.thermal_a_n,
            f", ≈{litres:.0f} L" if litres else "")

    def finalise_thermal_run(self) -> None:
        """Measure `tau` and the lift from the completed run, then clear its points — R6.

        The whole run is the smallest lever that produces an honest slope. A partial one
        is not merely noisier, it is biased: on 11.09.2026 the first twelve crossings
        imply 37 h where all twenty imply 66 h, against 54-61 h measured independently
        from cooling. So this happens once per run and never during one, which also means
        the displayed finish cannot jump because the model changed underneath it.

        `tau` is **adopted outright, not blended.** It used to be an EMA across runs, and
        that was the wrong memory on the wrong quantity: `tau` scales with the water
        mass, so it is precisely what a refill changes, and smoothing it meant a drained
        tub took several runs to be believed. On 08.10.2026 the carried 36.68 h described
        1257 litres while the run measured about 1000. The guards in `fit_run` — ten
        points, a 12 K spread, a plausible range — are what protect it; an average over
        runs that described different tubs never was.

        The memory moves to the **lift**, `A * tau`, which is the one quantity a refill
        does not disturb. See learn_nowcast_lift.
        """
        pts = self._thermal_points or []
        _, fitted = fit_run(pts)
        if fitted is None:
            if pts:
                gaps = [g for g, _ in pts]
                _LOGGER.debug(
                    "Thermal tau: run of %d crossings spanning %.1f K did not earn a "
                    "fit — tau stays at %.1f h", len(pts), max(gaps) - min(gaps),
                    self.thermal_model().tau_h)
            self.reset_thermal_run()
            return
        previous = self.thermal_tau_h
        self.thermal_tau_h = fitted
        self.thermal_tau_n += 1
        # `A` must move with `tau`. Every crossing this run learned `A` as
        # rate + gap/tau at the *old* tau, so the two are a pair — the collinear pair
        # the fit finds, not two independent truths. Moving tau alone left `A` describing
        # a slope the model no longer has. Measured 18.09.2026: tau moved 55 → 30.7 with
        # A left at 1.243, and that pair predicted the run it was fitted on at 1995
        # minutes against 1411 actual — 584 long — where the same A at the old tau was
        # 26 short and the joint fit 67 long. Re-derive `A` at the tau we are keeping.
        joint_a = a_at_fixed_tau(pts, self.thermal_tau_h)
        if joint_a is not None:
            self.thermal_a = joint_a
        gaps = [g for g, _ in pts]
        _LOGGER.info(
            "Thermal tau: run of %d crossings spanning %.1f K measured %.1f h "
            "(was %s) [n=%d]; A re-derived at that tau → %.3f °C/h", len(pts),
            max(gaps) - min(gaps), self.thermal_tau_h,
            f"{previous:.1f} h" if previous is not None else "seeded",
            self.thermal_tau_n,
            self.thermal_a if self.thermal_a is not None else float("nan"))
        self.learn_nowcast_lift(joint_a, self.thermal_tau_h)
        self.reset_thermal_run()

    def restore_thermal_run(self, stored: dict) -> None:
        """Bring back the run in progress: its chord points and where its skip stands.

        `A` and `tau` are stored every poll and survive any restart, but the points a
        run has measured lived only in memory, and `finalise_thermal_run` needs at least
        TAU_MIN_POINTS of them spanning TAU_MIN_GAP_SPREAD_K. A restart mid-run — which
        is what every hot deploy is — threw them away. On 25.09.2026 a restart at 08:42,
        seventeen hours and nine chords in with 2.5 °C to go, left the run with nothing
        to fit tau from.

        Called only when an in-progress prediction was restored, so the points come back
        with the run they belong to and never attach to a later one. The chord being
        measured is not restored: its anchor is on the monotonic clock, which does not
        survive a restart, so the next crossing starts a fresh chord — and because the
        crossing count is restored too, it anchors at once rather than repeating the
        skip that guards the start of a run.
        """
        pts = stored.get("thermal_points") or []
        restored = []
        for p in pts:
            try:
                g, r = p
                restored.append((float(g), float(r)))
            except (TypeError, ValueError):
                continue
        self._thermal_points = restored
        try:
            self._thermal_crossings_seen = int(stored.get("thermal_crossings_seen") or 0)
        except (TypeError, ValueError):
            self._thermal_crossings_seen = 0
        self._thermal_chord = []
        if restored:
            _LOGGER.info(
                "Thermal: restored %d chord point(s) of the run in progress",
                len(restored))

    def reset_thermal_run(self) -> None:
        """Start a fresh set of crossings. `A` and `tau` carry over; the points do not."""
        self._thermal_points = []
        self._thermal_chord = []
        self._thermal_crossings_seen = 0
        self._thermal_hot_rejects = 0
        # Deliberately not release_thermal_hold(). This runs on the same poll the hold
        # is set — the heater transition begins the hold and then resets the run a few
        # lines later — so releasing here killed every hold within microseconds of its
        # creation. Measured 17.09.2026: hold logged 14:43:53, display walking away
        # from it by 14:44:55. The hold ends when `A` is learned, the heater stops, or
        # the target moves, and clearing the points is none of those.

    def release_thermal_hold(self) -> None:
        """Stop holding the opening estimate. Idempotent."""
        self._thermal_hold_finish = None
        self._thermal_hold_target = None

    def thermal_hold_finish(self, target) -> datetime | None:
        """The finish time to keep showing while the run has measured nothing, or None.

        Between the heater starting and the first chord completing — about ninety
        minutes, three crossings — the plan rests on `DEFAULT_A` and on a position known
        only to within half a band. Nothing in that window is evidence, so republishing
        on every crossing shows movement where there is no new information: the estimate
        walks because the water temperature advanced against a rate that has not
        changed, and a reader cannot tell that from a genuine revision.

        Holding also bounds the correction. Replaying 03.09.2026 with the estimate free,
        the seed plan and the first fitted plan disagreed by 123 minutes and the display
        crossed that gap in one step at the moment of the fit. Held, the same run steps
        27 minutes, because the held value was already most of the way there. 11.09.2026
        trades the other way — 15 minutes free against 22 held — and mean absolute error
        is unchanged on both runs, so what this buys is specifically the worst case.

        Released when the nowcast window *settles*, not when the first chord completes.
        Those used to be the same moment and are not: a chord is 1.5 °C of measured
        heating, which the opening bands can supply while the tub is still stratified and
        reading fast (24.09.2026: five bands at 1.4-1.8 °C/h against 0.9 settled;
        08.10.2026 after a power restore, at least four). The settling test is what knows
        the difference — see nowcast.SETTLE_TOLERANCE. Until it passes there is nothing
        to say that the scheduler did not already say.

        Ends on: the window settling, the target moving, a genuine heater stop (the
        transition branch, only after the heater had been running), or the schedule
        being cleared. Not on `heating_since is None`: between the trigger's setpoint
        command and the device reporting `heating` there are ~30 s of idle polls, and
        releasing there killed the scheduler's hold every time (24.09.2026 15:12:10).
        R3 is not at risk: the scheduler plans while the heater is off and adopts its
        own finish as the hold the moment it fires.
        """
        if self._thermal_hold_finish is None:
            return None
        if self._nowcast_mixed:
            # The window has settled, so there is something measured to show. Not
            # `thermal_a is not None`: that gated the hold to the one run after a storage
            # wipe, and on 24.09.2026 — A carried over from the run before — the hold
            # never existed and the display walked exactly as it had on 17.09.
            self.release_thermal_hold()
            return None
        if target is not None and self._thermal_hold_target is not None and (
                abs(float(target) - self._thermal_hold_target) > 1e-9):
            # The setpoint moved, so the held plan is a plan to somewhere else.
            self.release_thermal_hold()
            return None
        return self._thermal_hold_finish

    def adopt_thermal_hold(self, finish_utc: datetime, target) -> None:
        """Hold the opening estimate at a finish the scheduler has already committed to.

        The scheduler fires because its plan says heating from now finishes at the
        scheduled time. That number *is* the handover value — R3 says the live estimate
        must show it, not a second opinion. Recomputing at the transition gave a second
        opinion on 17.09.2026: the scheduler said 12:00, the transition said 12:18 from
        the raw reading (the setpoint change one poll later had discarded the
        extrapolated position), and the display showed 11:30 in between from a stale
        anchor. Adopting the scheduler's finish makes all three the same number.
        """
        if self.prediction_model != PREDICTION_MODEL_THERMAL or target is None:
            return
        self._thermal_hold_finish = finish_utc
        self._thermal_hold_target = float(target)
        _LOGGER.info(
            "Thermal: holding the opening estimate at %s — the finish the scheduler "
            "committed to — until the first %.1f °C chord completes",
            finish_utc.isoformat(timespec="minutes"), THERMAL_CHORD_MIN_C)

    def begin_thermal_hold(self, from_temp, target) -> None:
        """Fix the opening estimate for the run about to start. See thermal_hold_finish."""
        if (self._thermal_hold_finish is not None
                or self.prediction_model != PREDICTION_MODEL_THERMAL
                or from_temp is None or target is None
                or float(target) <= float(from_temp)):
            # A hold already set by the scheduler is the plan it committed to; a
            # recomputation at the transition must not replace it — R3.
            return
        minutes = self.heating_minutes(float(from_temp), float(target))
        if minutes is None:
            return
        self._thermal_hold_finish = (
            datetime.now(timezone.utc) + timedelta(minutes=minutes))
        self._thermal_hold_target = float(target)
        _LOGGER.info(
            "Thermal: holding the opening estimate at %s (%.1f→%.1f °C on the seed "
            "rate) until the first %.1f °C chord completes",
            self._thermal_hold_finish.isoformat(timespec="minutes"),
            float(from_temp), float(target), THERMAL_CHORD_MIN_C)

    def note_thermal_crossing(self, when_mono: float, temp) -> None:
        """Every accepted crossing while heating arrives here.

        The first THERMAL_CHORD_SKIP_CROSSINGS are discarded, the next anchors the chord,
        and the rest measure it. The discard is not caution: the probe sits in the pump
        housing and sees heated water before the tub has mixed, so the first band after
        heater-on runs about 1.6x the settled rate, and a chord that includes it is wrong
        by that much. On 17.09.2026 it read A = 1.56 against a settled 1.26 and put the
        first estimate four hours early. See THERMAL_CHORD_SKIP_CROSSINGS for the replay.
        """
        if temp is None:
            return
        # The nowcast sees every crossing, including the ones discarded below. Its
        # settling gate is a test on the crossings themselves, so it has to be shown the
        # transient it is testing for — see nowcast.SETTLE_TOLERANCE.
        self.record_nowcast_crossing(when_mono, temp)
        self._thermal_crossings_seen += 1
        if self._thermal_crossings_seen <= THERMAL_CHORD_SKIP_CROSSINGS:
            _LOGGER.debug(
                "Thermal: crossing %d of %d after heater-on discarded (%.1f °C) — the "
                "probe is still reading unmixed water",
                self._thermal_crossings_seen, THERMAL_CHORD_SKIP_CROSSINGS, float(temp))
            return
        if self._thermal_crossings_seen == THERMAL_CHORD_SKIP_CROSSINGS + 1:
            self.anchor_thermal_chord(when_mono, temp)
            return
        self.record_thermal_crossing(when_mono, temp)

    def anchor_thermal_chord(self, when_mono: float, temp) -> None:
        """Begin measuring a chord here, discarding whatever was being measured.

        Called by note_thermal_crossing once the unmixed bands have passed. Everything before that
        crossing is unusable: the run opened somewhere inside a 0.5 °C band and the
        position was never observed, so a rate measured from it spans an unknown
        distance. The crossing is the first instant the water temperature is a fact.
        """
        if temp is None:
            return
        self._thermal_chord = [(when_mono, float(temp), self._window_ambient())]

    def record_thermal_crossing(self, when_mono: float, temp) -> None:
        """Add a crossing, and learn once the chord has grown past THERMAL_CHORD_MIN_C.

        The anchor is *held*: the gap between crossings is used, not skipped, so a
        1.5 °C chord is one rate measured over three crossings rather than three rates
        measured over one each. When it completes it is handed to `learn_from_crossing`
        and the current crossing becomes the anchor of the next one.

        Chords therefore do not overlap, and that is deliberate. The bucket window it
        replaces held its anchor to a zone edge and emitted a point at every crossing
        inside it, so each point shared nearly all of its data with the one before —
        nested evidence, counted once per crossing, with the shortest and least
        representative span weighted exactly like the longest. Worse, every zone edge
        re-anchored and emitted a fresh 0.5 °C chord, so the noise the hold exists to
        remove was re-injected four times a run.
        """
        if temp is None:
            return
        if not self._thermal_chord:
            self.anchor_thermal_chord(when_mono, temp)
            return
        t0, w0, _ = self._thermal_chord[0]
        self._thermal_chord.append((when_mono, float(temp), self._window_ambient()))
        if abs(float(temp) - w0) < THERMAL_CHORD_MIN_C - 1e-9:
            return
        hours = (when_mono - t0) / 3600.0
        if hours <= 0:
            self.anchor_thermal_chord(when_mono, temp)
            return
        airs = [a for _, _, a in self._thermal_chord if a is not None]
        rate = (float(temp) - w0) / hours
        mean = (w0 + float(temp)) / 2.0
        air = sum(airs) / len(airs) if airs else None
        # The first chord of a run is checked against the `A` carried in, because the
        # hot phase after heater-on is not a fixed length — see THERMAL_HOT_CHORD_TOLERANCE.
        # Only the first: once a chord has been accepted this run, the water is mixed.
        if not self._thermal_points and air is not None:
            sample = a_from_heating(rate, mean, air, self.thermal_model().tau_h)
            carried = self.thermal_a if self.thermal_a is not None else DEFAULT_A
            if (sample is not None
                    and sample > carried * (1.0 + THERMAL_HOT_CHORD_TOLERANCE)
                    and self._thermal_hot_rejects < THERMAL_HOT_CHORD_MAX_REJECTS):
                self._thermal_hot_rejects += 1
                _LOGGER.info(
                    "Thermal: first chord %.1f→%.1f °C at %.2f °C/h implies A %.3f, "
                    "%.0f%% above the carried %.3f — the probe is still reading unmixed "
                    "water. Discarded (%d of %d), re-anchored; the opening estimate stays "
                    "held", w0, float(temp), rate, sample,
                    (sample / carried - 1.0) * 100, carried,
                    self._thermal_hot_rejects, THERMAL_HOT_CHORD_MAX_REJECTS)
                self.anchor_thermal_chord(when_mono, temp)
                return
        self.learn_from_crossing(rate, mean, air)
        self.anchor_thermal_chord(when_mono, temp)

    # ---- the nowcast ---------------------------------------------------------
    #
    # Separate from everything above it, and that separation is the design. The
    # scheduler has to predict before a single crossing exists, so it keeps the learned
    # model. The live estimate is standing next to a tub that is telling it the answer,
    # so it uses the tub: the last four crossings, the air, and one carried constant.
    # Nothing else may leak in — see docs/nowcast-ready-at.md.

    def accumulate_nowcast_conditions(self, now_mono: float) -> None:
        """One poll's worth of weather, weighted by the time it stood for.

        Called every poll while heating. Weighted on the poll interval rather than
        counted per poll because the interval is not constant: rapid polling after a
        command runs at one second, and a plain mean would let a minute of that outweigh
        an hour of ordinary polling.
        """
        last = self._cross_last_mono
        self._cross_last_mono = now_mono
        secs = (now_mono - last) if last is not None else 0.0
        if secs <= 0 or secs > _CROSSING_MAX_POLL_GAP_S:
            # A gap this long is a restart or an outage, not an interval. The crossing
            # that follows it is still a fact; what happened outside during it is not.
            return
        air = self.ambient_temp
        if air is not None:
            if self._cross_air_start is None:
                self._cross_air_start = float(air)
            self._cross_air_sum += float(air) * secs
            self._cross_air_secs += secs
        if self.ambient_uv is not None:
            self._cross_uv_sum += float(self.ambient_uv) * secs
            self._cross_uv_secs += secs
        # The site thermometer, where one is configured. Recorded beside the forecast
        # air and read by nothing — see CONF_OUTDOOR_SENSOR, which is a development
        # instrument rather than a feature and is deliberately not in the options
        # dialog. Per crossing now rather than per session, which is what makes the
        # comparison it exists for answerable at all.
        if self.measured_outdoor_temp is not None:
            self._cross_meas_sum += float(self.measured_outdoor_temp) * secs
            self._cross_meas_secs += secs
        if self.ambient_wind_steady is not None or self.ambient_gust is not None:
            self._cross_wind_sum += float(self.ambient_wind_steady or 0.0) * secs
            self._cross_gust_sum += float(self.ambient_gust or 0.0) * secs
            self._cross_wind_secs += secs

    async def _load_dev_options(self) -> None:
        """Read mspa_dev.yaml once per setup. See dev_options.py."""
        if self._dev_options_loaded:
            return
        self._dev_options_loaded = True
        path = self.hass.config.path(DEV_OPTIONS_FILE)
        self._dev_options = await self.hass.async_add_executor_job(
            read_dev_options, path)

    def dev_option(self, key: str, default=None):
        """A development option: the file if it names the key, else the config entry.

        Both sources are read, because the file is new and an installation that set one
        of these by hand in .storage should keep working untouched.
        """
        if key in self._dev_options:
            return self._dev_options[key]
        entry = getattr(self, "config_entry", None)
        return (getattr(entry, "options", None) or {}).get(key, default)

    @property
    def crossing_log_enabled(self) -> bool:
        """Whether to keep the full diagnostic crossing log. See CONF_CROSSING_LOG.

        Off still logs heating crossings, because the nowcast window is rebuilt from
        them after a restart. What off removes is the cooling rows and the depth.
        """
        return bool(self.dev_option(CONF_CROSSING_LOG, False))

    def _note_idle_crossing(self, curr_temp, now_mono: float) -> None:
        """A 0.5 °C boundary with the heater off, written to the log and nowhere else.

        Deliberately not symmetrical with the heating path. There is no phase-uncertain
        first crossing to discard, because nothing switched on to disturb the probe; no
        settling gate, because there is no window to settle; and no anchor, because
        nothing is being projected. A cooldown is only ever evidence after the fact.

        The conditions accumulators are shared with the heating path, which is safe
        because the two regimes are mutually exclusive on `heat_state` and the interval
        is reset whenever the regime changes. Sharing them is also the point: an idle
        row's `uv` is time-weighted over the whole interval exactly as a heating row's
        is, so the two are directly comparable. Instantaneous sampling would be
        useless here, where intervals run to hours and UV goes from 0 to 1 and back
        inside one.
        """
        if curr_temp is None:
            return
        if not self.crossing_log_enabled:
            # Keep no state while off, so enabling it mid-cooldown starts cleanly rather
            # than deriving a first rate from a temperature read hours ago.
            self._idle_prev_temp = None
            return
        water = float(curr_temp)
        if self._idle_prev_temp is None:
            # First reading in this regime anchors; it measures nothing by itself.
            self._idle_prev_temp = water
            self._idle_prev_mono = now_mono
            self._reset_crossing_conditions()
            self._cross_last_mono = now_mono
            return
        self.accumulate_nowcast_conditions(now_mono)
        if water == self._idle_prev_temp:
            return
        air = (self._cross_air_sum / self._cross_air_secs
               if self._cross_air_secs > 0 else self.ambient_temp)
        self._append_crossing_log(
            now_mono, water, air, src="idle",
            prev_mono=self._idle_prev_mono, prev_water=self._idle_prev_temp)
        self._idle_prev_temp = water
        self._idle_prev_mono = now_mono
        self._reset_crossing_conditions()
        self._cross_last_mono = now_mono

    def _reset_crossing_conditions(self) -> None:
        """Start accumulating the next interval."""
        self._cross_air_sum = self._cross_air_secs = 0.0
        self._cross_uv_sum = self._cross_uv_secs = 0.0
        self._cross_wind_sum = self._cross_gust_sum = self._cross_wind_secs = 0.0
        self._cross_meas_sum = self._cross_meas_secs = 0.0
        self._cross_air_start = None

    def _pump_was_running(self) -> bool:
        """Whether circulation had been running long enough before this run to mix the tub.

        `circulating_since` is set when the pump starts and cleared when it stops, so a
        pump that has been on for longer than _PREMIXED_PUMP_MINUTES at the moment the
        first crossing lands is one that was already running when the heater engaged.

        Unknown answers no. Treating an unknown as mixed would skip the gate on exactly
        the installation that most needs it.
        """
        since = getattr(self, "circulating_since", None)
        if since is None:
            return False
        try:
            minutes = (dt_util.utcnow() - since).total_seconds() / 60.0
        except (TypeError, ValueError):
            return False
        return minutes >= _PREMIXED_PUMP_MINUTES

    def reset_nowcast_run(self) -> None:
        """Drop the run's crossings. Called where a window stops being a measurement.

        A heater interruption, a temperature drop (cold water added, or a reading that
        settles back after mixing) and a data gap all invalidate the window rather than
        merely widening it, so it is discarded rather than extended. The mixed latch goes
        with it: after an interruption the tub may be stratified again, which is exactly
        what happened on 08.10.2026 when the power came back.
        """
        if self._nowcast_crossings:
            _LOGGER.debug("Nowcast: dropping %d crossing(s) of the interrupted window",
                          len(self._nowcast_crossings))
        self._nowcast_crossings = []
        self._nowcast_mixed = False
        self._nowcast_premixed = False
        self._nowcast_drop_next = True
        self._nowcast_settled_at = 0
        self._run_lift_c = None
        self._cross_last_mono = None
        self._reset_crossing_conditions()

    def restore_nowcast_run(self) -> None:
        """Rebuild the window from the crossing log after a restart.

        A hot deploy is a restart mid-run, and without this the live estimate drops to
        the learned fallback for the two hours it takes to collect four fresh crossings —
        which is the one estimate this whole design exists to stop showing.

        The crossings themselves live on the monotonic clock, which does not survive a
        restart. The *log* is written in wall-clock time, so the window is rebuilt from
        it and re-based onto the new monotonic clock: every row's offset from now is
        known exactly, so the intervals come back intact.

        Only rows that plausibly belong to the run now in progress. The newest must be
        recent; and from row to row the water must rise and the interval must be short
        enough to be one band of one climb. The log is a rolling record and holds the run
        before this one too, so without both tests a window could be spliced across the
        hours the heater spent off between them.
        """
        rows = self._crossing_log or []
        if not rows:
            return
        now, now_mono = dt_util.utcnow(), time.monotonic()
        restored, last_at = [], None
        for row in rows[-_NOWCAST_CROSSINGS_MAX:]:
            try:
                when = dt_util.parse_datetime(row["t"])
                water = float(row["water"])
            except (KeyError, TypeError, ValueError):
                restored, last_at = [], None
                continue
            if when is None:
                restored, last_at = [], None
                continue
            air = row.get("air")
            age = (now - when).total_seconds()
            if restored and (water <= restored[-1].water
                             or (now_mono - age) - restored[-1].mono
                             > _CROSSING_MAX_INTERVAL_S):
                # Not one climb, or not one stretch. Start again from here.
                restored = []
            restored.append(nc.Crossing(
                now_mono - age, water, None if air is None else float(air)))
            last_at = when
        if not restored:
            return
        if (now - last_at).total_seconds() > _CROSSING_MAX_POLL_GAP_S:
            _LOGGER.debug(
                "Nowcast: the crossing log ends %.0f min ago — too old to be this run",
                (now - last_at).total_seconds() / 60.0)
            return
        self._nowcast_crossings = restored
        self._run_lift_c = (self.nowcast_lift_c if self.nowcast_lift_c is not None
                            else nc.DEFAULT_LIFT_C)
        self._nowcast_last_at = last_at
        self._cross_last_mono = restored[-1].mono
        self._reset_crossing_conditions()
        self._nowcast_mixed = nc.settled(restored, self.nowcast_lift())
        _LOGGER.info(
            "Nowcast: restored %d crossing(s) of the run in progress from the log "
            "(%s at %.1f °C); the window is %s",
            len(restored), last_at.isoformat(timespec="minutes"), restored[-1].water,
            "measured" if self._nowcast_mixed else "not yet settled")

    def record_nowcast_crossing(self, when_mono: float, temp) -> None:
        """Every 0.5 °C boundary while heating, with the weather it was reached through.

        Every one, including the unmixed ones the thermal chord discards: the settling
        gate is a test on the crossings themselves, so it needs to see the transient it
        is testing for. See nowcast.SETTLE_TOLERANCE.
        """
        if temp is None:
            return
        water = float(temp)
        if self._nowcast_crossings is None:
            self._nowcast_crossings = []
        if self._nowcast_drop_next:
            # The first crossing after the heater engages is discarded, always.
            #
            # It is not a measurement of heating. On 15.10 the reading dipped 17.0 -> 16.5
            # as the heater and pump came on and returned to 17.0 four minutes later, so
            # the "crossing" recorded there was a switch-on artefact: it anchored the
            # first window four minutes late and inflated the measured rate by a third.
            #
            # Dropping this one crossing is worth more than hours of waiting. Replayed on
            # 15.10, releasing at four crossings without it puts the first estimate 194
            # minutes out; with it, 76.
            self._nowcast_drop_next = False
            self._nowcast_premixed = self._pump_was_running()
            self._reset_crossing_conditions()
            self._cross_last_mono = when_mono
            _LOGGER.info(
                "Nowcast: first crossing after heater-on discarded (%.1f °C); the tub "
                "%s already circulating", water,
                "was" if self._nowcast_premixed else "was not")
            return
        if not self._nowcast_crossings and self._run_lift_c is None:
            # The run opens here, and so does the constant it will be projected with.
            self._run_lift_c = (self.nowcast_lift_c if self.nowcast_lift_c is not None
                                else nc.DEFAULT_LIFT_C)
            _LOGGER.info("Nowcast: this run projects with lift %.2f °C, held throughout",
                         self._run_lift_c)
        prev = self._nowcast_crossings[-1] if self._nowcast_crossings else None
        if prev is not None and water <= prev.water:
            # Not a crossing upward. Cold water, or a reading settling back after
            # mixing — either way the window is no longer measuring one climb.
            _LOGGER.info(
                "Nowcast: water fell %.1f → %.1f °C — the window is not measuring one "
                "climb any more, dropping it", prev.water, water)
            # Logged before the reset, and logged at all: a drop is the most interesting
            # row in the file. An unexplained gap in the log would be worse than a row
            # with a negative rate in it, and the restore path already cuts the window
            # at a fall rather than reading across one.
            self._nowcast_crossings.append(nc.Crossing(when_mono, water, None))
            self._append_crossing_log(when_mono, water, None)
            self.reset_nowcast_run()
            self._nowcast_crossings = [nc.Crossing(when_mono, water, None)]
            self._cross_last_mono = when_mono
            return
        air = (self._cross_air_sum / self._cross_air_secs
               if self._cross_air_secs > 0 else self.ambient_temp)
        self._nowcast_crossings.append(nc.Crossing(when_mono, water, air))
        # Once mixed, mixed for the rest of the run: a tub does not re-stratify while
        # the heater runs, and a latch keeps the gate from flickering on a rate that
        # later changes for an honest reason, such as the sun coming out.
        #
        # A tub that was already circulating when the heater engaged does not have to wait
        # for the gate at all — it is mixed by definition, and the one band that still
        # runs fast has just been discarded above. It publishes as soon as there is a
        # window. That is 1h44m to the first estimate on 15.10 against 3h04m, and the
        # thing it replaces is the scheduler's finish, which on that run was eight hours
        # out — worse than any estimate the window ever produced.
        if not self._nowcast_mixed and self._nowcast_premixed and (
                len(self._nowcast_crossings) >= nc.WINDOW_BOUNDARIES):
            self._nowcast_mixed = True
            self._nowcast_settled_at = len(self._nowcast_crossings)
            _LOGGER.info(
                "Nowcast: %d crossings on an already-circulating tub — the live estimate "
                "is measured from here", len(self._nowcast_crossings))
        if not self._nowcast_mixed and nc.settled(
                self._nowcast_crossings, self.nowcast_lift()):
            self._nowcast_mixed = True
            self._nowcast_settled_at = len(self._nowcast_crossings)
            _LOGGER.info(
                "Nowcast: the window has settled after %d crossing(s) — the live "
                "estimate is now measured rather than held",
                len(self._nowcast_crossings))
        self._append_crossing_log(when_mono, water, air)
        # The whole run: the measurement window is uncapped. Bounded only against a run
        # that never ends.
        keep = _NOWCAST_CROSSINGS_MAX
        if len(self._nowcast_crossings) > keep:
            self._nowcast_crossings = self._nowcast_crossings[-keep:]
        self._reset_crossing_conditions()
        # The next interval is measured from this crossing. In production the same poll
        # has already accumulated up to here, so this changes nothing; it matters when a
        # poll was missed, where otherwise the first observed poll of the interval would
        # silently contribute no weight.
        self._cross_last_mono = when_mono

    def nowcast_lift(self) -> float:
        """The carried asymptote lift — one number, fixed for the whole of a run.

        **It must not move while a run is in progress**, and that is an invariant rather
        than something that happens to hold. It used to be re-derived on every call as
        `thermal_a * thermal_tau_h` whenever no run had measured a lift yet, and
        `thermal_a` is blended at every completed chord — by the same run. So the one
        carried constant was being nudged by a feedback loop the design never intended.
        Replaying 15.10, `a_at_fixed_tau` at the stale tau drifted 1.23 to 1.39 across the
        run, swinging the lift between about 45 and 51 and the published finish by over an
        hour at the point where the lever was longest.

        Three sources, in order. The run's own snapshot, taken at its first crossing; the
        stored value, which only `learn_nowcast_lift` writes and only at the end of a run;
        and the seed. `thermal_a` is not among them.
        """
        if self._run_lift_c is not None:
            return self._run_lift_c
        if self.nowcast_lift_c is not None:
            return self.nowcast_lift_c
        return nc.DEFAULT_LIFT_C

    def seed_nowcast_lift_from_learned(self, stored: dict) -> None:
        """Migrate an installation that has a learned pair but no measured lift.

        Taken **once**, at load, and written into the stored value — not consulted again.
        An installation carrying a learned `(A, tau)` already carries the lift as their
        product, so this needs no store surgery; what it must not do is keep reading a
        number that moves.
        """
        if self.nowcast_lift_c is not None:
            return
        seeded = nc.lift_from_run(stored.get("thermal_a"), stored.get("thermal_tau_h"))
        if seeded is None:
            return
        self.nowcast_lift_c = seeded
        _LOGGER.info(
            "Nowcast lift: seeded at %.2f °C from the learned pair (A %.4f x tau %.2f h). "
            "The first completed run replaces it outright.",
            seeded, stored.get("thermal_a"), stored.get("thermal_tau_h"))

    def learn_nowcast_lift(self, a, tau_h) -> None:
        """Fold a completed run's own `A * tau` into the carried lift.

        A long memory, and the only long memory in the whole design, because the lift is
        the only quantity a refill does not disturb: `A` goes as one over the water mass
        and `tau` goes with it, so the product is a property of heater power and
        insulation. The old scheme had it backwards — a long memory on the two things
        that genuinely change, and the stable one left to drift wherever they took it,
        which is why a refill used to take several runs to work through.
        """
        measured = nc.lift_from_run(a, tau_h)
        if measured is None:
            return
        # The first *measurement* replaces the seed outright rather than blending with
        # it. `blend` adopts when the prior is None, so the prior is the stored value
        # only once a run has actually contributed one — otherwise a seed written at
        # migration would linger at three quarters weight through the first real run.
        before = self.nowcast_lift_c if self.nowcast_lift_n > 0 else None
        self.nowcast_lift_c = blend(before, measured, _LIFT_ALPHA)
        self.nowcast_lift_n += 1
        _LOGGER.info(
            "Nowcast lift: run measured %.2f °C (A %.3f x tau %.1f h) → carried "
            "%.2f °C [n=%d]", measured, a, tau_h, self.nowcast_lift_c,
            self.nowcast_lift_n)

    def nowcast_boundaries(self) -> int:
        """How many crossings the measurement window may span.

        Four at the moment the window becomes usable, then one more for every crossing
        since. It grows without limit — every cap tried cost accuracy on the 15.10 run —
        but it never reaches back past the point the run became measurable.

        That distinction is what the 08.10 replay caught. Simply using every crossing is
        the same thing on an already-circulating tub, where the window opens at the
        fourth. On a stratified one the gate releases at the ninth, and a window spanning
        all nine swallows the 4.945 °C/h opening band it had just spent eight crossings
        waiting out.
        """
        n = len(self._nowcast_crossings or [])
        if not self._nowcast_settled_at:
            return nc.WINDOW_BOUNDARIES
        return max(nc.WINDOW_BOUNDARIES,
                   nc.WINDOW_BOUNDARIES + n - self._nowcast_settled_at)

    def nowcast(self, target):
        """The projection for this target, or None when the window cannot answer.

        None is a real answer and has to stay one: before the window exists, before the
        tub has mixed, without an outdoor temperature, or for a target this heater cannot
        hold against this air. The caller shows the held opening estimate instead — it
        must not publish a number this did not produce.
        """
        if target is None or not self._nowcast_mixed:
            return None
        return nc.nowcast(
            self._nowcast_crossings, float(target), self.nowcast_lift(),
            air_segments=self.forecast_segments(), air_now=self.ambient_temp,
            boundaries=self.nowcast_boundaries())

    def nowcast_finish(self, target) -> datetime | None:
        """When this target is reached, from the newest crossing forward.

        Anchored on the crossing rather than on the current reading, because that is the
        one point where the water temperature and the clock are both facts: between
        boundaries the reading is known only to within half a degree, while a crossing
        time is exact.

        A run that falls behind is pushed out rather than left standing. If the next
        boundary is overdue, the heater is not delivering what the window measured, and
        the shortfall is added — without it the finish would sit still while the tub
        failed to arrive at it.
        """
        n = self.nowcast(target)
        if n is None or not self._nowcast_crossings:
            return None
        crossed_at = self._nowcast_last_at
        if crossed_at is None:
            return None
        finish = crossed_at + timedelta(minutes=n.minutes)
        # One clock. The anchor is stamped with dt_util.utcnow(), so the comparison has
        # to use the same source — mixing it with datetime.now(timezone.utc) is a
        # subtraction between two notions of now that only happen to agree.
        now = dt_util.utcnow()
        due = crossed_at + timedelta(minutes=n.step_minutes)
        if now > due:
            finish += now - due
        return finish

    def nowcast_diagnostics(self, target=None) -> dict:
        """What the live estimate is built on, for the Ready at attributes.

        Everything here is measured this run or carried as the single constant. Nothing
        learned appears, because nothing learned is used.

        `target` is the one the display is driving towards, so that
        `nowcast_forecast_held` describes the projection actually on screen rather than a
        second one to somewhere else.
        """
        crossings = self._nowcast_crossings or []
        win = (nc.measure(crossings, self.nowcast_boundaries())
               or nc.measure(crossings))
        out = {
            "nowcast_crossings": len(crossings),
            "nowcast_settled": bool(self._nowcast_mixed),
            "nowcast_premixed": bool(self._nowcast_premixed),
            "nowcast_lift_c": round(self.nowcast_lift(), 2),
            "nowcast_lift_samples": self.nowcast_lift_n,
            "nowcast_boundaries": None,
            "nowcast_rate_c_per_h": None,
            "nowcast_window_span_c": None,
            "nowcast_window_hours": None,
            "nowcast_air_c": None,
            "nowcast_gap_c": None,
            "nowcast_tau_h": None,
            "nowcast_a_c_per_h": None,
            "nowcast_asymptote_c": None,
            "nowcast_forecast_held": None,
        }
        if win is None:
            return out
        out["nowcast_boundaries"] = win.boundaries
        out["nowcast_rate_c_per_h"] = round(win.rate, 3)
        out["nowcast_window_span_c"] = round(win.span_c, 2)
        out["nowcast_window_hours"] = round(win.hours, 2)
        out["nowcast_air_c"] = _round_or_none(win.air, 2)
        params = nc.derive(win, self.nowcast_lift())
        if params is not None:
            out["nowcast_gap_c"] = round(win.water_mid - win.air, 2)
            out["nowcast_tau_h"] = round(params[0], 2)
            out["nowcast_a_c_per_h"] = round(params[1], 3)
            out["nowcast_asymptote_c"] = round(win.air + self.nowcast_lift(), 1)
        projected = self.nowcast(target) if target is not None else None
        if projected is not None:
            out["nowcast_forecast_held"] = projected.air_held
        return out

    # ---- the crossing log ----------------------------------------------------

    def _append_crossing_log(self, when_mono: float, water: float, air,
                             *, src: str = "heat",
                             prev_mono: float | None = None,
                             prev_water: float | None = None) -> None:
        """One row per crossing, queued for its own store.

        The water sensor only changes at half-degree boundaries, so this list *is* the
        full resolution of that measurement — there is no finer signal to preserve and
        no reason to log raw polls.

        `uv`, `wind` and `gust` are written and never read by any model. They are the
        record that lets solar gain and wind be settled in a few weeks against data
        instead of guessed at now.

        `src` is "heat" for a crossing the heating path produced and "idle" for one the
        cooling recorder did; a row written before the distinction existed has no `src`
        and is a heating row. An idle caller passes its own previous crossing, because
        the heating path's previous crossing belongs to a different regime and often a
        different day — deriving an idle rate from it would invent a number spanning
        the end of the last run.
        """
        when = dt_util.utcnow()
        if src == "heat":
            # The newest crossing's wall clock, which is what the projection is anchored
            # on. The monotonic clock measures the intervals and cannot be turned into a
            # time of day; this can, and does not survive a restart, which is correct —
            # a restarted run re-anchors on its next crossing rather than extrapolating
            # from a time it cannot place.
            #
            # Only the heating path sets it. An idle crossing is not a projection
            # anchor, and letting a cooldown move it would hand the next run an anchor
            # from hours before it started.
            self._nowcast_last_at = when
            prev = (self._nowcast_crossings[-2]
                    if len(self._nowcast_crossings) > 1 else None)
            prev_mono = prev.mono if prev is not None else None
            prev_water = prev.water if prev is not None else None
        secs = round(when_mono - prev_mono) if prev_mono is not None else None
        rate = ((water - prev_water) / (secs / 3600.0)
                if prev_water is not None and secs else None)
        row = {
            "t": when.isoformat(timespec="seconds"),
            "src": src,
            "water": water,
            "secs": secs,
            "air": _round_or_none(air, 2),
            "air_start": _round_or_none(self._cross_air_start, 2),
            "air_measured": _round_or_none(
                self._cross_meas_sum / self._cross_meas_secs
                if self._cross_meas_secs > 0 else self.measured_outdoor_temp, 2),
            "air_end": _round_or_none(self.ambient_temp, 2),
            "uv": _round_or_none(
                self._cross_uv_sum / self._cross_uv_secs
                if self._cross_uv_secs > 0 else self.ambient_uv, 2),
            "wind": _round_or_none(
                self._cross_wind_sum / self._cross_wind_secs
                if self._cross_wind_secs > 0 else self.ambient_wind_steady, 2),
            "gust": _round_or_none(
                self._cross_gust_sum / self._cross_wind_secs
                if self._cross_wind_secs > 0 else self.ambient_gust, 2),
            "rate": _round_or_none(rate, 4),
            "gap": (_round_or_none(water - 0.25 - air, 2)
                    if air is not None else None),
        }
        if self._crossing_log is None:
            self._crossing_log = []
        self._crossing_log.append(row)
        # Bounded. On, that is roughly three months at forty crossings a run and a couple
        # of runs a week, which covers the question being asked of it. Off, it is only
        # the run in progress, which is all restoration reads.
        keep = _CROSSING_LOG_MAX if self.crossing_log_enabled else _CROSSING_LOG_KEEP_OFF
        if len(self._crossing_log) > keep:
            self._crossing_log = self._crossing_log[-keep:]
        self._crossing_log_dirty = True

    async def _load_crossing_log(self) -> None:
        """Read the crossing log back on the first poll after a restart."""
        if self._crossing_log_loaded:
            return
        self._crossing_log_loaded = True
        rows = await self.hass.async_add_executor_job(self._read_crossing_lines)
        if rows is None:
            # No .jsonl yet. Either a first run or a version that still wrote the Store,
            # so take whatever that holds and let the next save write it back as lines.
            rows = []
            if self._crossing_store is not None:
                try:
                    stored = await self._crossing_store.async_load()
                except Exception:                             # noqa: BLE001
                    _LOGGER.debug("Crossing log: could not be read", exc_info=True)
                    stored = None
                migrated = (stored or {}).get("crossings") or []
                if isinstance(migrated, list) and migrated:
                    rows = migrated
                    self._crossing_log_dirty = True
                    _LOGGER.info("Crossing log: migrating %d row(s) to %s",
                                 len(rows), os.path.basename(self._crossing_path))
        self._crossing_log = list(rows[-_CROSSING_LOG_MAX:])
        _LOGGER.debug("Crossing log: %d row(s) restored", len(self._crossing_log))

    def _read_crossing_lines(self) -> list | None:
        """Parse the .jsonl, or None when there is no file to parse.

        A row that will not parse is skipped rather than failing the load: the file is
        append-shaped, so a torn last line costs that crossing and nothing before it.
        """
        try:
            with open(self._crossing_path, encoding="utf-8") as fh:
                lines = fh.readlines()
        except FileNotFoundError:
            return None
        except OSError:
            _LOGGER.debug("Crossing log: could not be read", exc_info=True)
            return None
        rows = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                _LOGGER.debug("Crossing log: skipping an unparseable row")
        return rows

    def _write_crossing_lines(self, rows: list) -> None:
        """Rewrite the file, one compact object per line.

        A rewrite rather than an append because trimming to the cap drops rows from the
        front. At most a thousand rows a few times an hour, so the cost is nothing, and
        it keeps the file exactly the list in memory rather than a thing that drifts
        from it. Written beside the target and renamed, so a crash cannot leave a half
        file where a whole one was.
        """
        tmp = f"{self._crossing_path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            os.replace(tmp, self._crossing_path)
        except OSError:
            _LOGGER.debug("Crossing log: could not be written", exc_info=True)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    async def _save_crossing_log(self) -> None:
        """Write the log, and only when a crossing has actually been added."""
        if not getattr(self, "_crossing_log_dirty", False):
            return
        self._crossing_log_dirty = False
        await self.hass.async_add_executor_job(
            self._write_crossing_lines, list(self._crossing_log or []))

    def thermal_diagnostics(self) -> dict:
        """What the model currently believes, for the diagnostic sensor."""
        m = self.thermal_model()
        air = self.ambient_temp
        return {
            "a_c_per_h": round(m.a, 4),
            "tau_h": round(m.tau_h, 2),
            "a_samples": self.thermal_a_n,
            "tau_samples": self.thermal_tau_n,
            "seeded_a": self.thermal_a is None,
            "seeded_tau": self.thermal_tau_h is None,
            "asymptote_c": round(m.asymptote(air), 2) if air is not None else None,
            "implied_litres": (
                round(implied_litres(m.a, self.heater_power_heat_w) or 0) or None),
            "loss_w_per_k": (
                round(implied_loss_w_per_k(m.a, m.tau_h, self.heater_power_heat_w) or 0, 1)
                or None),
            "chord_rates": (
                [round(r, 3) for r in m.chord_rates([25.0, 33.5, 38.0], air)]
                if air is not None else None),
        }

    def _predictor(self, ambient=None) -> HeatPredictor:
        """The shared prediction model, built from current learned state.

        `ambient` replaces the instantaneous outdoor reading, so a caller planning a run
        that finishes tomorrow morning can price it with the weather expected then rather
        than the weather outside now. Nothing else about the model changes.
        """
        p = HeatPredictor.from_coordinator(self)
        if ambient is not None:
            p.ambient_temp = ambient
        return p

    @property
    def prediction_model(self) -> str:
        """Which model answers the questions the user sees. See CONF_PREDICTION_MODEL."""
        entry = getattr(self, "config_entry", None)
        opts = (getattr(entry, "options", None) or {}) if entry is not None else {}
        return opts.get(CONF_PREDICTION_MODEL, DEFAULT_PREDICTION_MODEL)

    @property
    def uses_frozen_plan(self) -> bool:
        """Whether a session's rates are frozen at the start and revised at band edges.

        True for buckets, and the mechanism exists because a bucket rate is stale by
        construction: it was learned weeks ago under other weather, so the plan is held
        and corrected at the few points where a complete traverse has been measured.

        False for the physical model, which has nothing to freeze. It re-derives from the
        current water temperature and the current outdoor temperature on every poll, so a
        frozen plan would be holding it back rather than steadying it, and a revision
        mechanism would be revising towards what it already says.

        False for the thermal model for the same reason, and for one more. Freezing was
        how the bucket model coped with rates that were stale by construction, and the
        band-edge revision that went with it is what let the scheduler commit to a start
        time and only discover eleven hours later that it was three hours wrong. The
        thermal model has air as a term rather than a correction, so there is nothing
        stale to hold steady — see docs/thermal-model.md.
        """
        return self.prediction_model == PREDICTION_MODEL_BUCKETS

    def heating_minutes(self, from_temp: float, to_temp: float,
                        *, ambient=None) -> float | None:
        """Minutes to heat between two temperatures, under the selected model.

        **The one production entry point.** Ready at, the Heat schedule sensor and the
        autonomous trigger all arrive here, which is what lets the model be switched
        without moving an entity: the sensors keep their ids and their meaning and only
        the arithmetic changes.

        Newton falls back to buckets whenever it declines — no fit yet, or an asymptote
        at or below the target. The diagnostic shadow sensors deliberately leave a gap in
        that case because the gap is the finding; this path must not, because a blank
        Ready at is a broken dashboard. The fallback is logged on the way in and on the
        way out, never per poll.
        """
        if self.prediction_model == PREDICTION_MODEL_THERMAL:
            minutes = self.thermal_minutes(from_temp, to_temp, ambient=ambient)
            if minutes is not None:
                if self._thermal_fallback_active:
                    self._thermal_fallback_active = False
                    _LOGGER.info(
                        "Prediction model: the thermal model can answer again "
                        "(%.1f→%.1f °C)", from_temp or 0.0, to_temp or 0.0)
                return minutes
            # It declines for exactly two reasons: no outdoor reading at all, or a
            # target beyond the asymptote. Both are real answers, but a blank Ready at
            # is a broken dashboard, so the buckets carry it until conditions change.
            if not self._thermal_fallback_active:
                self._thermal_fallback_active = True
                m = self.thermal_model()
                _LOGGER.info(
                    "Prediction model: the thermal model declines %.1f→%.1f °C (%s) "
                    "— falling back to buckets", from_temp or 0.0, to_temp or 0.0,
                    "no outdoor temperature" if self.ambient_temp is None else
                    f"asymptote {m.asymptote(self.ambient_temp):.1f} °C "
                    f"at outdoor {self.ambient_temp:.1f} °C")

        if self.prediction_model == PREDICTION_MODEL_NEWTON:
            minutes = self.newton_minutes(from_temp, to_temp, ambient=ambient)
            if minutes is not None:
                if self._newton_fallback_active:
                    self._newton_fallback_active = False
                    _LOGGER.info(
                        "Prediction model: the physical model can answer again "
                        "(%.1f→%.1f °C) — no longer falling back to buckets",
                        from_temp or 0.0, to_temp or 0.0)
                return minutes
            if not self._newton_fallback_active:
                self._newton_fallback_active = True
                fit = self.newton_fit()
                _LOGGER.info(
                    "Prediction model: the physical model declines %.1f→%.1f °C "
                    "(%s) — falling back to buckets",
                    from_temp or 0.0, to_temp or 0.0,
                    "no fit yet" if fit is None else
                    f"asymptote {(self.ambient_temp or 0.0) + fit['asymptote_lift_c']:.1f} °C "
                    f"at outdoor {self.ambient_temp}",
                )
        return self._predictor(ambient).heating_minutes(from_temp, to_temp)

    def _compute_heating_minutes(self, from_temp: float, to_temp: float,
                                 *, ambient=None) -> float | None:
        """Heating time (minutes) — delegates to the selected model.

        Was a second implementation of the sensor's calculation, kept in sync by
        hand and documented as mirroring it "to avoid a circular import" that did
        not exist.  They had drifted; see predictor.py.
        """
        return self.heating_minutes(from_temp, to_temp, ambient=ambient)

    def _heating_minutes_variant(self, from_temp, to_temp, *, use_fits: bool,
                                 ambient=None):
        """The same estimate, with the learned weather response forced on or off.

        Both are recorded for every session so the correction can be judged on finished
        sessions rather than on argument — and judged retroactively, without anyone
        having had to enable a diagnostic beforehand. The user's own setting decides
        which one is *shown*; this decides nothing.
        """
        p = HeatPredictor.from_coordinator(self)
        p.band_fits = self.band_fits(force=True) if use_fits else {}
        if ambient is not None:
            p.ambient_temp = ambient
        return p.heating_minutes(from_temp, to_temp)

    # Map of features to their respective API methods
    FEATURE_API_MAP = {
        "heater": "set_heater_state",
        "filter": "set_filter_state",
        "bubble": "set_bubble_state",
        "jet": "set_jet_state",
        "ozone": "set_ozone_state",
        "uvc": "set_uvc_state",
    }

    async def _confirm_feature(self, feature: str, want: str) -> bool:
        """Poll the spa until `feature` really reads `want`.

        A SUCCESS response says the command was accepted for delivery, not that the
        hardware acted on it.  That distinction is the whole point of the heater start
        sequence: the pump must actually be *running* before the heater is commanded,
        and we must *know* the heater came on rather than assume it and count down to a
        session that never began.

        Bounded by RAPID_POLL_TIMEOUT at RAPID_SCAN_INTERVAL — the same budget the
        background confirmation logic already allows for a change to appear, so a
        timeout here means the same thing it means there.

        Returns True on confirmation and False on timeout rather than raising, because
        the two callers want different things from a failure: a pump that never starts
        must stop the sequence, while an unconfirmed heater has to be reported but has
        already been commanded.
        """
        raw_key = _PENDING_TO_RAW_KEY.get(feature)
        if raw_key is None:
            return True                          # nothing to compare against
        want_num = 1 if want == "on" else 0
        deadline = time.monotonic() + RAPID_POLL_TIMEOUT
        while True:
            try:
                status = await self.api.get_hot_tub_status()
            except Exception as err:              # a dropped poll is not a verdict
                _LOGGER.debug("Confirm %s=%s: status read failed: %s",
                              feature, want, err)
                status = None
            if isinstance(status, dict):
                try:
                    if int(status.get(raw_key)) == want_num:
                        self._last_data[feature] = want
                        return True
                except (TypeError, ValueError):
                    pass
            if time.monotonic() >= deadline:
                _LOGGER.warning(
                    "Confirm %s=%s: spa did not report the change within %s s",
                    feature, want, RAPID_POLL_TIMEOUT,
                )
                return False
            await asyncio.sleep(RAPID_SCAN_INTERVAL)

    async def _start_pump_before_heater(self) -> bool:
        """Bring the circulation pump up before the heater is commanded.

        **Not** about avoiding an F1 fault — F1 comes from starting the pump into a
        physical problem, and this starts the pump, so it cannot help there. The reason
        is command acceptance:

        * A heater command issued while the pump is off can simply be **refused** by
          the spa. The integration would then believe heating had begun when it had
          not, and Ready at would count down to a session that never started.
        * Asserting `heater_state` and `filter_state` in a **single payload** is
          untested on this hardware. Two separate commands in a known order, with the
          first acknowledged before the second is sent, keeps us on ground we have
          actually observed.

        Hence the ordering and the settle delay, rather than one combined call.

        Returns True when a pump command was actually sent, so the caller can fold the
        filter into the rapid-poll expectations.  Note it returns False — no command,
        nothing to wait for — when the pump is already running, which is the normal
        case for anyone following the README's advice to leave it on.

        Raises if the pump will not start, deliberately, because commanding the heater
        is then the one thing we must not do.  Callers surface it: the scheduler clears
        its trigger flag and retries on the next poll, and the climate and switch paths
        raise to the UI.
        """
        if self._last_data.get("filter") == "on":
            return False        # already circulating — nothing to do

        _LOGGER.info("Heater requested: starting the circulation pump first")
        response = await self.api.set_filter_state(1)
        # send_device_command returns the parsed payload; anything other than
        # SUCCESS means the spa did not accept it.
        if not (isinstance(response, dict) and response.get("message") == "SUCCESS"):
            raise HomeAssistantError(
                "The spa refused to start the circulation pump, so the heater was "
                "not switched on. Check the pump and filter, then try again."
            )
        # SUCCESS is delivery, not action.  Wait until the spa itself reports the pump
        # running before the heater is commanded at all.
        if not await self._confirm_feature("filter", "on"):
            raise HomeAssistantError(
                f"The circulation pump did not start within {RAPID_POLL_TIMEOUT} "
                "seconds, so the heater was not switched on. Check the pump and "
                "filter, then try again."
            )
        self._last_data["filter"] = "on"
        # A short pause after confirmation, for flow to stabilise before the heater
        # loads it.  This used to stand in for confirmation; now it is only what it
        # says.
        if _PUMP_SETTLE_SECONDS:
            await asyncio.sleep(_PUMP_SETTLE_SECONDS)
        return True

    def _bubble_command_level(self, numerical_state: int) -> int | None:
        """The level to send with a bubble on/off, or None to send no level at all.

        **Off is one instruction.** `bubble_state: 0` alone, with no level. The level
        used to ride along at `max(1, ...)` even when switching off, which is how a
        retry came to resend a bare `bubble_level: 1` and turn the bubbles back on —
        issue #29. A spa being told to stop does not need telling what speed it
        stopped at.

        **On carries a level**, because `bubble_state: 1` alone does not reliably
        start the bubbles on every spa (seen on an OSLO). A level already set is kept,
        so a speed the user chose survives the switch; only a missing or zero level is
        lifted to 1. Spas that report 0 while off therefore get 1, and spas that
        remember their level keep it — which is the point, since they do not agree.
        """
        if numerical_state == 0:
            return None
        level = self._last_data.get("bubble_level") or 0
        return level if level >= 1 else 1

    def _arm_pump_reassert(self) -> None:
        """Start watching for the spa taking the pump down after a heater-off.

        The spa runs a purge once the heater stops and ends it by stopping the pump —
        measured at 43 s and 46 s on an OSLO (firmware 141-410), both times at the
        instant `heat_state` reached 0.  Asserting `filter_state: 1` inside the
        heater-off command does not survive that; starting the pump once the stop has
        happened does, which is what a user does by hand.

        So the watch waits for the stop to be *observed* rather than firing on a
        timer.  Nothing is sent on a spa that never stops the pump, and nothing is sent
        into the middle of a shutdown sequence that is still running.

        This is the one place the integration starts a pump that is not running, which
        is otherwise a rule — frequent restarts are what brings on an F1.  What makes
        it defensible is that it only ever puts back a pump that *was* running and that
        the spa stopped against the user's wish: one restart per heater-off, the same
        action the user would take, and never while the spa reports a fault.
        """
        self._pump_reassert_until = time.time() + PUMP_REASSERT_WINDOW
        _LOGGER.info("Heater off: watching up to %ds for the spa to stop the pump, "
                     "to start it again", PUMP_REASSERT_WINDOW)

    async def _check_pump_reassert(self, data: dict) -> None:
        """Start the pump again once the spa's post-heat purge has stopped it."""
        if not self._pump_reassert_until:
            return

        if time.time() > self._pump_reassert_until:
            # No stop came.  Either this spa does not do it or the purge outlasted the
            # window; either way, stop watching rather than act on a guess.
            _LOGGER.info("Post-heat pump watch expired with the pump still "
                         "running — nothing to do")
            self._pump_reassert_until = None
            return

        if data.get("heater") == "on" and self._pending_changes.get("heater") != "off":
            # Heating again, so the spa is holding the pump up for its own reasons.
            #
            # The pending-change test is what makes this safe.  The first rapid poll
            # lands about a second after the heater-off command and the spa has not
            # applied it yet, so it still reports the heater on — reading that as
            # "heating again" cancelled the watch immediately, which is exactly what
            # happened on the first live run (13:17 on 10.11: the poll fell back to the
            # 30 s active tier instead of the 5 s watch).  While our own heater-off is
            # still waiting to be confirmed, an on is the state we are leaving, not a
            # state being returned to.
            self._pump_reassert_until = None
            return

        if data.get("filter") != "off":
            return                                      # still running — keep watching

        self._pump_reassert_until = None                # one shot, whatever follows

        if self.fault_code:
            _LOGGER.info(
                "The spa stopped the pump after the heater went off, but it reports "
                "fault %s — leaving the pump stopped", self.fault_code)
            return

        _LOGGER.info("The spa stopped the pump after the heater went off — "
                     "starting it again")
        response = await self.api.set_filter_state(1)
        if not (isinstance(response, dict) and response.get("message") == "SUCCESS"):
            _LOGGER.warning(
                "The spa did not accept the pump restart (response: %r)", response)
            return
        # Confirmed and retried like any other command.
        self._enable_rapid_polling({"filter": "on"}, {"filter_state": 1})

    def _keep_filter_rider(self, feature: str) -> dict:
        """`{"filter_state": 1}` to carry with a UVC command, or nothing.

        On some models (seen on a Frame Mono, and consistent with an OSLO holding
        its pump through a UVC-off on 10.11) switching UVC with the heater off
        stops the pump at once.  Asserting the pump in the same command keeps it
        running, which is the spa's own behaviour being pre-empted rather than
        anything of ours being added.

        Conditions.  The filter must already be on, so this can never start a
        stopped pump (frequent restarts are what brings on an F1), and it must
        not be on its way off, so this cannot undo a filter-off the user has just
        asked for.  It also stands down while the spa's heater is on, which is
        the state the spa keeps the pump up for by itself — gated on `heater`,
        the spa's own heater_state, and deliberately not on `heat_state` or the
        climate entity's hvac mode: heater_state is what the spa controls, the
        climate mode is our abstraction over it, and compensating for device
        behaviour out of our own modelling would couple the two.

        The heater has no rider.  The same trick was tried for it and measured
        not to work: the spa's post-heat purge takes the pump down ~45 s later
        regardless of what the heater-off command asserted, so that case is
        handled after the fact by `_arm_pump_reassert` instead.
        """
        if self.fault_code:
            # Switching anything *on* during a fault is refused above, and a rider is
            # a hidden on: asserting the pump into an F1 — a flow fault — is the one
            # thing a shutdown must not do.  Shutting a faulting spa down stays
            # allowed, as the bare command it was before.
            return {}

        if feature != "uvc":
            return {}                                  # nothing else takes a rider
        if not self.config_entry.options.get(CONF_UVC_KEEP_FILTER,
                                             DEFAULT_UVC_KEEP_FILTER):
            return {}
        if self._last_data.get("filter") != "on":
            return {}                                  # never start a stopped pump
        if self._pending_changes.get("filter") == "off":
            return {}                                  # never undo a pending filter-off
        if self._last_data.get("heater") == "on":
            return {}                                  # the spa holds the pump up itself
        return {"filter_state": 1}

    async def set_feature_state(self, feature: str, state: str) -> None:
        """Set a feature state using the API map."""
        # INFO, not DEBUG: these are rare, consequential, and externally triggered.
        # On 2026-08-12 a `filter: off` landed 2.5 min before a scheduled heat start
        # and the only evidence was the *retry* warning 15 s later — the command
        # itself was invisible, so there was nothing to correlate against.
        _LOGGER.info("Command: set %s → %s (currently %s)",
                     feature, state, self._last_data.get(feature))
        try:
            if state.lower() not in ["on", "off"]:
                raise ValueError("State must be 'on' or 'off'")
            # Normalise once and use it everywhere.  The expectation below used to keep
            # the caller's original casing while the poll reports lowercase, so
            # `mspa.set_filter` with `state: "OFF"` sent the command correctly and then
            # waited for a value that could never arrive — producing a "Spa did not
            # confirm" warning for a command the spa had actually accepted.
            state = state.lower()
            numerical_state = 1 if state == "on" else 0

            # Refuse to switch things *on* while the spa reports a fault, and say why
            # in the UI rather than only in the log.  Switching *off* stays allowed:
            # shutting a faulting spa down is exactly what a user needs to be able to
            # do, and blocking that would be the worse failure.
            fault = self.fault_code
            if fault and numerical_state == 1:
                raise ServiceValidationError(
                    f"The spa is reporting fault {fault}, so {feature} was not "
                    f"switched on. Clear the fault at the control box first."
                )
            api_method = getattr(self.api, self.FEATURE_API_MAP[feature])

            # Heating without flow is refused by the spa, so the pump leads.
            pump_started = False
            if feature == "heater" and numerical_state == 1:
                pump_started = await self._start_pump_before_heater()

            extra = self._keep_filter_rider(feature)

            # Build raw command for potential retry
            if feature == "bubble":
                bubble_level = self._bubble_command_level(numerical_state)
                await api_method(numerical_state, bubble_level)
                raw_command = {"bubble_state": numerical_state}
                if bubble_level is not None:
                    self._last_data["bubble_level"] = bubble_level
                    raw_command["bubble_level"] = bubble_level
            else:
                response = await api_method(numerical_state, **extra)
                # The response was previously discarded, so a command the spa *refused*
                # still armed the confirmation wait and surfaced 15 s later as "Spa did
                # not confirm" — indistinguishable from a command that was accepted and
                # simply slow. Say which it was. The retry still runs, since a refusal
                # can be transient.
                if not (isinstance(response, dict)
                        and response.get("message") == "SUCCESS"):
                    _LOGGER.warning(
                        "Command: spa did not accept %s → %s (response: %r) — the "
                        "confirmation wait that follows may never be satisfied",
                        feature, state, response,
                    )
                raw_key = _PENDING_TO_RAW_KEY.get(feature)
                raw_command = {raw_key: numerical_state} if raw_key else {}
                raw_command.update(extra)  # the retry must keep the filter on too

            # Turning off the filter also forces the heater off (handled in the API
            # layer).  Register that implicit change here so _pending_changes stays
            # consistent and the retry payload doesn't accidentally resend a stale
            # heater-on command from an earlier user action.
            expected_changes = {feature: state}
            if feature == "filter" and numerical_state == 0:
                expected_changes["heater"] = "off"
                raw_command["heater_state"] = 0
            # A soft start changed the filter too, so register it to keep the rapid
            # poll's expectations honest.
            #
            # Deliberately NOT added to raw_command.  That payload is resent whole as a
            # single device command if the spa does not confirm, so including the pump
            # here would retry `{heater_state: 1, filter_state: 1}` together — the one
            # combination the soft start exists to avoid, and untested on this
            # hardware.  A bare heater-on is the right retry: the pump was already
            # commanded and acknowledged with SUCCESS before the heater was touched.
            if pump_started:
                expected_changes["filter"] = "on"

            # Enable rapid polling to quickly detect the change
            self._enable_rapid_polling(expected_changes, raw_command)

            # Any heater or filter command settles what the pump should be doing, so a
            # watch armed by an earlier heater-off no longer applies.
            if feature in ("heater", "filter"):
                self._pump_reassert_until = None
            if (feature == "heater" and numerical_state == 0
                    and self.config_entry.options.get(CONF_HEATER_KEEP_FILTER,
                                                      DEFAULT_HEATER_KEEP_FILTER)
                    and self._last_data.get("filter") == "on"
                    and not self.fault_code):
                self._arm_pump_reassert()
            await self.async_request_refresh()

            # Close the loop on a heater start: pump on, confirmed, heater on, and now
            # confirmed too.  Without this a refused heater command reads as success and
            # Ready at counts down to a session that never began.  Only the heater is
            # checked synchronously — the other features have no ordering requirement
            # and the background retry already covers them.
            if feature == "heater" and numerical_state == 1:
                if not await self._confirm_feature("heater", "on"):
                    raise HomeAssistantError(
                        "The spa accepted the heater command but has not reported the "
                        f"heater running within {RAPID_POLL_TIMEOUT} seconds. The pump "
                        "is on; check the spa and try again."
                    )
        except Exception as err:
            _LOGGER.error("Failed to set %s to %s: %s", feature, state, str(err))
            raise

    async def set_temperature(self, service: ServiceCall) -> None:
        """Set the target temperature."""
        try:
            temperature = service.data.get(ATTR_TEMPERATURE)
            _LOGGER.debug("Setting temperature to %s", temperature)
            await self.api.set_temperature_setting(temperature)

            # Enable rapid polling to quickly detect the change
            self._enable_rapid_polling(
                {"target_temperature": temperature},
                {"temperature_setting": int(temperature * 2)},
            )
            await self.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set temperature: %s", str(err))
            raise

    async def set_bubble(self, service: ServiceCall) -> None:
        """Set the bubble state."""
        try:
            bubble_state = service.data.get(ATTR_STATE)
            _LOGGER.debug("Setting bubble state to %s", bubble_state)
            numerical_state = 1 if bubble_state.lower() == "on" else 0
            bubble_level = self._bubble_command_level(numerical_state)
            await self.api.set_bubble_state(numerical_state, bubble_level)

            raw_command = {"bubble_state": numerical_state}
            if bubble_level is not None:
                self._last_data["bubble_level"] = bubble_level
                raw_command["bubble_level"] = bubble_level

            # Enable rapid polling to quickly detect the change
            self._enable_rapid_polling({"bubble": bubble_state}, raw_command)
            await self.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set bubble state: %s", str(err))
            raise

    async def set_bubble_level(self, service: ServiceCall) -> None:
        try:
            bubble_level = service.data.get("level")
            _LOGGER.debug("Setting bubble level to %s", bubble_level)
            self._last_data["bubble_level"] = bubble_level
            # Setting a level activates the bubbles on the device — send state+level
            # together so HA's pending-change tracking stays consistent.
            await self.api.set_bubble_state(1, bubble_level)

            # Enable rapid polling to quickly detect the change
            self._enable_rapid_polling(
                {"bubble_level": bubble_level, "bubble": "on"},
                {"bubble_state": 1, "bubble_level": bubble_level},
            )
            await self.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set bubble level: %s", str(err))
            raise

    async def set_temperature_unit(self, unit: int) -> None:
        """Set temperature unit (0=Celsius, 1=Fahrenheit)."""
        try:
            _LOGGER.debug("Setting temperature unit to %s", unit)
            await self.api.set_temperature_unit(unit)

            # Enable rapid polling to quickly detect the change
            self._enable_rapid_polling(
                {"temperature_unit": unit},
                {"temperature_unit": unit},
            )
            await self.async_request_refresh()
        except Exception as err:
            _LOGGER.error("Failed to set temperature unit: %s", str(err))
            raise

    # Generic service handler for features
    async def handle_feature_service(self, service: ServiceCall) -> None:
        """Handle mspa.set_<feature>, and record who called it.

        This is the attribution hole the 2026-08-12 investigation fell into. A caller
        using `mspa.set_filter` references neither the switch entity nor the climate
        entity, so searching automations and scripts for those entities finds nothing —
        and the switch-level caller tracing never fires either, because no switch is
        involved. The ServiceCall carries the context directly, which is better
        evidence than the entity's copy of it.
        """
        feature = service.service.replace("set_", "")
        state = service.data.get(ATTR_STATE)
        ctx = getattr(service, "context", None)
        _LOGGER.info(
            "Service mspa.%s called: %s → %s (user_id=%s, parent_id=%s)",
            service.service, feature, state,
            getattr(ctx, "user_id", None), getattr(ctx, "parent_id", None),
        )
        await self.set_feature_state(feature, state)

    # Register these as service handlers in __init__.py:
    # set_heater, set_filter, set_bubble, set_jet, set_ozone, set_uvc
    set_heater = handle_feature_service
    set_filter = handle_feature_service
    # set_bubble = handle_feature_service
    set_jet = handle_feature_service
    set_ozone = handle_feature_service
    set_uvc = handle_feature_service

    async def _check_adaptive_polling(self, data: dict) -> None:
        """3-tier adaptive polling: idle → active → rapid.

        Tiers:
          RAPID (1s, 15s window)  — after sending a command, to confirm it took effect
          EXTERNAL (5s, 15s)     — after detecting an unexpected state change (panel/app)
          ACTIVE (30s)           — something is running (heater, filter, bubble, jet)
          IDLE (120s)            — nothing running and state stable for 10+ minutes

        Transitions between active/idle happen automatically based on device state.
        Rapid/external are time-boxed bursts that fall back to active/idle when done.
        """
        current_time = time.monotonic()

        # Keys confirmed on *this* poll.  Phase 1 removes them from _pending_changes,
        # so without this Phase 4 would see a change it can no longer attribute and
        # report every commanded change as external.
        just_confirmed: set[str] = set()

        # --- Phase 1: Handle pending command confirmations (rapid tier) ---
        if self._pending_changes:
            confirmed = []
            for key, expected_value in list(self._pending_changes.items()):
                if data.get(key) == expected_value:
                    _LOGGER.debug("Pending change confirmed: %s = %s", key, expected_value)
                    confirmed.append(key)

            just_confirmed.update(confirmed)
            for key in confirmed:
                del self._pending_changes[key]
                raw_key = _PENDING_TO_RAW_KEY.get(key)
                if raw_key:
                    self._pending_raw_command.pop(raw_key, None)
                # A filter-on carried by a UVC command (uvc_keep_filter) is not
                # tracked as a pending change of its own, so it stays in the retry
                # payload until the UVC command confirms.  The blanket clear below
                # catches it only when nothing else is pending; with another command
                # still outstanding it would otherwise linger and be resent with that
                # one, which is how the bubbles used to turn themselves back on.
                if key == "uvc" and "filter" not in self._pending_changes:
                    self._pending_raw_command.pop("filter_state", None)

            if confirmed and not self._pending_changes:
                self._command_retry_count = 0
                # Raw keys without a pending counterpart (e.g. the bubble_level that
                # accompanies a bubble on/off) are never pruned above; drop them so a
                # later retry does not resend them.
                self._pending_raw_command.clear()

        # --- Phase 2: Check rapid poll timeout / retry ---
        if self._rapid_poll_until and time.time() > self._rapid_poll_until:
            if self._pending_changes:
                if self._command_retry_count < 1 and self._pending_raw_command:
                    self._command_retry_count += 1
                    _LOGGER.warning(
                        "Spa did not confirm %s — retrying command %s (attempt %d)",
                        self._pending_changes,
                        self._pending_raw_command,
                        self._command_retry_count,
                    )
                    try:
                        await self.api.send_device_command(self._pending_raw_command)
                    except Exception as err:
                        _LOGGER.error("Command retry failed: %s", err)
                    self._rapid_poll_until = time.time() + RAPID_POLL_TIMEOUT
                else:
                    _LOGGER.warning(
                        "Spa did not confirm changes after retry: %s — giving up",
                        self._pending_changes,
                    )
                    self._pending_changes.clear()
                    self._pending_raw_command.clear()
                    self._command_retry_count = 0
                    self._rapid_poll_until = None
            else:
                self._rapid_poll_until = None

        # --- Phase 3: Check external-change timeout ---
        if self._external_change_until and time.time() > self._external_change_until:
            self._external_change_until = None

        # --- Phase 4: Detect unexpected external state changes ---
        # Compare control keys against last snapshot; if something changed that
        # we didn't command, someone used the physical panel or MSpa Link app.
        _CONTROL_KEYS = ("heater", "filter", "bubble", "jet", "ozone", "uvc", "target_temperature")
        if self._last_snapshot:
            # Report *every* key that moved, and whether we asked for it.
            #
            # Two blind spots made the 2026-08-12 filter-off untraceable. This ran only
            # when nothing was pending, so any change arriving inside a command's
            # confirmation window was invisible — exactly when a cascade happens. And
            # it broke after the first key, so a heater and filter moving together
            # reported only the heater, which is precisely the cascade's signature.
            #
            # Changes we did ask for are logged too, at debug, so the sequence is
            # complete: reading "commanded" next to "not commanded by HA" is what
            # separates our own cascade from the unit acting on its own.
            unexpected = False
            for key in _CONTROL_KEYS:
                old_val = self._last_snapshot.get(key)
                new_val = data.get(key)
                if old_val is None or new_val is None or old_val == new_val:
                    continue
                if key in just_confirmed or self._pending_changes.get(key) == new_val:
                    _LOGGER.debug("Confirmed change: %s %s → %s (commanded)",
                                  key, old_val, new_val)
                    continue
                _LOGGER.info(
                    "External change detected: %s changed %s → %s (not commanded by HA)",
                    key, old_val, new_val,
                )
                unexpected = True
            if unexpected:
                self._external_change_until = time.time() + EXTERNAL_CHANGE_TIMEOUT
                self._last_state_change_time = current_time

        # --- Phase 5: Track heat state transitions for logging ---
        current_heat_state = data.get("heat_state")
        if self._last_heat_state != current_heat_state:
            # INFO: infrequent, and it is the spa telling us what it is doing.  These
            # transitions were the most informative lines in the 2026-08-12
            # investigation and were only available at debug, which was not on.
            _LOGGER.info(
                "Heat state: %s → %s",
                _HEAT_STATE_NAMES.get(self._last_heat_state, self._last_heat_state),
                _HEAT_STATE_NAMES.get(current_heat_state, current_heat_state),
            )
            self._last_heat_state = current_heat_state
            self._last_state_change_time = current_time

        # --- Phase 5b: Put the pump back if the spa's purge has stopped it ---
        await self._check_pump_reassert(data)

        # --- Phase 6: Determine appropriate tier and set interval ---
        if self._rapid_poll_until or self._pending_changes:
            # RAPID tier: confirming a command we sent
            target_interval = RAPID_SCAN_INTERVAL
            tier = "rapid"
        elif self._external_change_until:
            # EXTERNAL tier: someone used the panel/app, watch for follow-up changes
            target_interval = EXTERNAL_CHANGE_INTERVAL
            tier = "external"
        elif self._pump_reassert_until:
            # PUMP WATCH tier: waiting for the spa's post-heat purge to stop the pump.
            # Nothing else needs this cadence, but it is what decides how long the pump
            # stays stopped before it is started again — at the 30s active rate the gap
            # would be up to half a minute of the pump being off "by itself", which is
            # the whole thing being avoided.
            target_interval = PUMP_REASSERT_INTERVAL
            tier = "pump watch"
        elif self._is_spa_active(data):
            # ACTIVE tier: heater, filter or bubble/jet running
            target_interval = ACTIVE_SCAN_INTERVAL
            tier = "active"
            self._last_state_change_time = current_time
        else:
            # IDLE tier: nothing running, check if stable long enough
            time_since_change = current_time - self._last_state_change_time if self._last_state_change_time else IDLE_STABLE_THRESHOLD + 1
            if time_since_change >= IDLE_STABLE_THRESHOLD:
                target_interval = IDLE_SCAN_INTERVAL
                tier = "idle"
            else:
                # Recently stopped — stay at active rate briefly
                target_interval = ACTIVE_SCAN_INTERVAL
                tier = "active"

        if self.api.connection_type == BLUETOOTH:
            target_interval = min(target_interval, WIFI_RECHECK_SECONDS)

        # Only log and update when the interval actually changes
        current_interval = self.update_interval.total_seconds()
        if current_interval != target_interval:
            self.update_interval = timedelta(seconds=target_interval)
            _LOGGER.info("Polling tier: %s (%ds interval)", tier, target_interval)

    @staticmethod
    def _is_spa_active(data: dict) -> bool:
        """Return True if any spa component is actively running."""
        return (
            data.get("heater") == "on"
            or data.get("filter") == "on"
            or data.get("bubble") == "on"
            or data.get("jet") == "on"
        )

    def _enable_rapid_polling(self, expected_changes: dict, raw_command: dict = None) -> None:
        """Enable rapid polling and track expected changes."""
        if not self._pending_changes:
            # Nothing is awaiting confirmation, so any raw keys left over from an
            # earlier command are stale and must not ride along in a retry.
            self._pending_raw_command.clear()
        self._pending_changes.update(expected_changes)
        if raw_command:
            self._pending_raw_command.update(raw_command)
            self._command_retry_count = 0
        self._rapid_poll_until = time.time() + RAPID_POLL_TIMEOUT
        self.update_interval = timedelta(seconds=RAPID_SCAN_INTERVAL)
        _LOGGER.debug("Rapid polling enabled, waiting for changes: %s", expected_changes)

    async def _check_power_cycle(self, data: dict) -> None:
        """Check for power cycle and restore state if enabled.
        
        Uses multiple detection methods:
        1. is_online transition from False to True
        2. Multiple simultaneous parameter changes indicating a reset
        3. Temperature unit reverting to default (typically F/1)
        """
        current_is_online = spa_is_online(data)
        power_cycle_detected = False
        detection_method = ""
        
        # Method 1: Track is_online transitions
        if self._last_is_online is not None:
            # Detect power off transition (True → False)
            if self._last_is_online and not current_is_online:
                _LOGGER.info("🔌 MSpa power OFF detected (is_online: True → False)")
                # Save current state before power off
                self._saved_state = {
                    "heater": data.get("heater"),
                    "target_temperature": data.get("target_temperature"),
                    "filter": data.get("filter"),
                    "temperature_unit": data.get("temperature_unit"),
                    "ozone": data.get("ozone"),
                    "uvc": data.get("uvc"),
                }
                _LOGGER.info(f"💾 Saved state for restoration: {self._saved_state}")
            
            # Detect power on transition (False → True)
            elif not self._last_is_online and current_is_online:
                power_cycle_detected = True
                detection_method = "is_online transition (False → True)"
                _LOGGER.info(f"⚡ MSpa power ON detected via {detection_method}")
        
        # Method 2: Detect multiple simultaneous changes suggesting a reset
        # This helps catch quick power cycles that we might miss with is_online
        if self._last_snapshot and not power_cycle_detected:
            changes_detected = []
            
            # Check for key parameters reverting to defaults
            if self._last_snapshot.get("temperature_unit") == 0 and data.get("temperature_unit") == 1:
                changes_detected.append("temp_unit_reset_to_F")
            
            if self._last_snapshot.get("heater") == "on" and data.get("heater") == "off":
                changes_detected.append("heater_off")
            
            if self._last_snapshot.get("filter") == "on" and data.get("filter") == "off":
                changes_detected.append("filter_off")
            
            if self._last_snapshot.get("ozone") == "on" and data.get("ozone") == "off":
                changes_detected.append("ozone_off")
            
            if self._last_snapshot.get("uvc") == "on" and data.get("uvc") == "off":
                changes_detected.append("uvc_off")
            
            # If multiple things turned off simultaneously, it's likely a power cycle
            if len(changes_detected) >= 2:
                power_cycle_detected = True
                detection_method = f"multiple simultaneous changes: {', '.join(changes_detected)}"
                _LOGGER.warning(f"⚡ Possible power cycle detected via {detection_method}")
                _LOGGER.info("💡 TIP: If this is a false positive, please report it with the changes detected")
        
        # Store current state as snapshot for next comparison
        self._last_snapshot = {
            "temperature_unit": data.get("temperature_unit"),
            "heater": data.get("heater"),
            "filter": data.get("filter"),
            "ozone": data.get("ozone"),
            "uvc": data.get("uvc"),
            "target_temperature": data.get("target_temperature"),
        }
        
        # Handle power cycle restoration
        if power_cycle_detected:
            self._power_cycle_detected = True
            
            # Check config options
            track_unit = self.config_entry.options.get(CONF_TRACK_TEMPERATURE_UNIT, False)
            restore_enabled = self.config_entry.options.get(CONF_RESTORE_STATE, False)
            
            _LOGGER.info(f"🔧 Config: track_temperature_unit={track_unit}, restore_state={restore_enabled}")
            
            # Handle temperature unit tracking (independent of restore_state)
            if track_unit:
                # Set temperature unit based on HA unit system
                ha_unit = self.hass.config.units.temperature_unit
                desired_unit = 1 if ha_unit == UnitOfTemperature.FAHRENHEIT else 0
                current_unit = data.get("temperature_unit", 0)
                
                if current_unit != desired_unit:
                    unit_name = "Fahrenheit" if desired_unit == 1 else "Celsius"
                    _LOGGER.info(f"🌡️ Setting MSpa temperature unit to {unit_name} to match HA system")
                    try:
                        await self.set_temperature_unit(desired_unit)
                    except Exception as err:
                        _LOGGER.error(f"❌ Failed to set temperature unit: {err}")
            
            # Handle state restoration (independent of track_unit)
            if restore_enabled:
                if self._saved_state:
                    _LOGGER.info("♻️ Starting state restoration after power cycle")
                    await self._restore_saved_state()
                else:
                    _LOGGER.warning("⚠️ No saved state available for restoration (device may have been off during HA restart)")
        
        # Update last is_online state
        self._last_is_online = current_is_online
    
    async def _restore_saved_state(self) -> None:
        """Restore saved state after power cycle."""
        try:
            restored_items = []
            failed_items = []
            
            # Small delay to allow temperature unit to be set first
            await asyncio.sleep(2)
            
            _LOGGER.info(f"♻️ Restoring state from: {self._saved_state}")
            
            # Restore target temperature if saved
            if "target_temperature" in self._saved_state:
                temp = self._saved_state["target_temperature"]
                try:
                    _LOGGER.info(f"🌡️ Restoring target temperature to {temp}°C")
                    await self.api.set_temperature_setting(temp)
                    restored_items.append(f"temperature={temp}°C")
                    await asyncio.sleep(0.5)  # Small delay between commands
                except Exception as err:
                    _LOGGER.error(f"❌ Failed to restore temperature: {err}")
                    failed_items.append(f"temperature: {err}")
            
            # Restore heater state if saved and was on
            if self._saved_state.get("heater") == "on":
                try:
                    _LOGGER.info("♨️ Restoring heater to ON")
                    await self.set_feature_state("heater", "on")
                    restored_items.append("heater=ON")
                    await asyncio.sleep(0.5)
                except Exception as err:
                    _LOGGER.error(f"❌ Failed to restore heater: {err}")
                    failed_items.append(f"heater: {err}")
            
            # Restore filter state if saved and was on
            if self._saved_state.get("filter") == "on":
                try:
                    _LOGGER.info("💨 Restoring filter to ON")
                    await self.set_feature_state("filter", "on")
                    restored_items.append("filter=ON")
                    await asyncio.sleep(0.5)
                except Exception as err:
                    _LOGGER.error(f"❌ Failed to restore filter: {err}")
                    failed_items.append(f"filter: {err}")
            
            # Restore ozone if saved and was on
            if self._saved_state.get("ozone") == "on":
                try:
                    _LOGGER.info("🫧 Restoring ozone to ON")
                    await self.set_feature_state("ozone", "on")
                    restored_items.append("ozone=ON")
                    await asyncio.sleep(0.5)
                except Exception as err:
                    _LOGGER.error(f"❌ Failed to restore ozone: {err}")
                    failed_items.append(f"ozone: {err}")
            
            # Restore UVC if saved and was on
            if self._saved_state.get("uvc") == "on":
                try:
                    _LOGGER.info("💡 Restoring UVC to ON")
                    await self.set_feature_state("uvc", "on")
                    restored_items.append("uvc=ON")
                    await asyncio.sleep(0.5)
                except Exception as err:
                    _LOGGER.error(f"❌ Failed to restore UVC: {err}")
                    failed_items.append(f"uvc: {err}")
            
            # Summary
            if restored_items:
                _LOGGER.info(f"✅ State restoration completed: {', '.join(restored_items)}")
            if failed_items:
                _LOGGER.error(f"❌ Failed to restore some items: {', '.join(failed_items)}")
            if not restored_items and not failed_items:
                _LOGGER.info("ℹ️ No items to restore (all were OFF)")
            
        except Exception as err:
            _LOGGER.error(f"❌ State restoration failed with error: {err}", exc_info=True)
    
    async def _enforce_temperature_unit(self, data: dict) -> None:
        """Enforce temperature unit to match HA system if always_enforce_unit is enabled.
        
        This is useful for devices that forget temperature unit setting even without a full power cycle.
        """
        always_enforce = self.config_entry.options.get(CONF_ALWAYS_ENFORCE_UNIT, False)
        
        if not always_enforce:
            return
        
        # Don't enforce immediately after a detected power cycle (already handled there)
        if self._power_cycle_detected:
            self._power_cycle_detected = False
            return
        
        # Get desired unit from HA system
        ha_unit = self.hass.config.units.temperature_unit
        desired_unit = 1 if ha_unit == UnitOfTemperature.FAHRENHEIT else 0
        current_unit = data.get("temperature_unit", 0)
        
        # Only enforce if there's a mismatch
        if current_unit != desired_unit:
            unit_name = "Fahrenheit" if desired_unit == 1 else "Celsius"
            _LOGGER.info(f"🌡️ Enforcing temperature unit: {unit_name} (always_enforce_unit enabled)")
            try:
                await self.set_temperature_unit(desired_unit)
            except Exception as err:
                _LOGGER.error(f"❌ Failed to enforce temperature unit: {err}")
    
    @property
    def last_data(self) -> dict:
        return self._last_data
