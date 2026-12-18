import logging

import voluptuous as cv
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration

from .bluetooth_transport import bluetooth_profile_store
from .const import CONF_BLUETOOTH_FALLBACK, DEFAULT_BLUETOOTH_FALLBACK, DOMAIN
from .device_compat import device_by_identifier
from .coordinator import MSpaUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


# This integration only supports config entries
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.DATETIME,
    Platform.BUTTON,
]

SERVICES = [
    "set_temperature",
    "set_heater",
    "set_filter",
    "set_bubble",
    "set_jet",
    "set_bubble_level"
]

async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the MSpa integration from configuration.yaml (if used)."""
    return True


def _register_services(hass, coordinator):
    for service in SERVICES:
        hass.services.async_register(DOMAIN, service, getattr(coordinator, service))
        _LOGGER.debug('MSpa registered "%s" service', service)


def _unregister_services(hass):
    for service in SERVICES:
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
            _LOGGER.debug('MSpa unregistered "%s" service', service)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up MSpa from a config entry."""
    coordinator = MSpaUpdateCoordinator(hass, entry)
    try:
        await coordinator.api.async_init()
    except (OSError, RuntimeError, ValueError) as error:
        await coordinator.api.async_shutdown()
        raise ConfigEntryNotReady("MSpa setup could not reach the configured device") from error

    # Keep the config entry title in sync with the device alias reported by the
    # MSpa cloud.  The title is set at creation time by the config flow, but the
    # user may have renamed the spa in the app since then, or the title may have
    # been stale for any other reason (e.g. a previous single-device entry that
    # was reused).  Correcting it here means the integration list always shows
    # the current spa name without requiring a delete-and-re-add.
    alias = getattr(coordinator, "device_alias", None) or getattr(coordinator, "model", None)
    expected_title = f"MSpa {alias}".strip() if alias else "MSpa Hot Tub"
    if entry.title != expected_title:
        _LOGGER.info("Updating config entry title: '%s' → '%s'", entry.title, expected_title)
        hass.config_entries.async_update_entry(entry, title=expected_title)

    # Migrate old hardcoded device identifier to real device_id
    real_device_id = coordinator.device_id
    if real_device_id and real_device_id != "mspa_hottub":
        dev_reg = dr.async_get(hass)

        old_device = device_by_identifier(dev_reg, entry.entry_id, "mspa_hottub")
        if old_device is not None:
            # Remove the empty new-identifier device if it was already created
            new_device = device_by_identifier(dev_reg, entry.entry_id, real_device_id)
            if new_device is not None and new_device.id != old_device.id:
                _LOGGER.info(
                    "Removing empty duplicate device '%s' before migration",
                    new_device.id,
                )
                dev_reg.async_remove_device(new_device.id)

            _LOGGER.info(
                "Migrating device identifier from 'mspa_hottub' to '%s'",
                real_device_id,
            )
            dev_reg.async_update_device(
                old_device.id,
                new_identifiers={(DOMAIN, real_device_id)},
            )

    # Migrate old entity unique_ids that lacked device_id suffix
    if real_device_id:
        ent_reg = er.async_get(hass)
        _OLD_UNIQUE_ID_PREFIXES = [
            # Diagnostic sensors had unique_id "mspa_{key}" without device_id
            "mspa_otastatus", "mspa_wifivertion", "mspa_mcuversion",
            "mspa_ConnectType", "mspa_temperature_unit", "mspa_auto_inflate",
            "mspa_filter_current", "mspa_safety_lock", "mspa_heat_time_switch",
            "mspa_heat_state", "mspa_multimcuotainfo", "mspa_heat_time",
            "mspa_filter_life", "mspa_trdversion", "mspa_is_online",
            "mspa_warning", "mspa_device_heat_perhour",
        ]
        # Migrate filter_status which had a missing underscore before device_id.
        _OLD_UNIQUE_ID_RENAMES = [
            (f"mspa_filter_status{real_device_id}", f"mspa_filter_status_{real_device_id}"),
        ]
        for old_uid in _OLD_UNIQUE_ID_PREFIXES:
            new_uid = f"{old_uid}_{real_device_id}"
            entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid)
            if entity_id is not None:
                # Only migrate if the new unique_id isn't already taken
                if ent_reg.async_get_entity_id("sensor", DOMAIN, new_uid) is None:
                    _LOGGER.info("Migrating entity unique_id '%s' → '%s'", old_uid, new_uid)
                    ent_reg.async_update_entity(entity_id, new_unique_id=new_uid)
                else:
                    # New unique_id already exists — remove the old duplicate
                    _LOGGER.info("Removing old duplicate entity '%s' (new uid already exists)", entity_id)
                    ent_reg.async_remove(entity_id)

        # Rename entities with wrong unique_id format (e.g. missing underscore)
        for old_uid, new_uid in _OLD_UNIQUE_ID_RENAMES:
            entity_id = ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid)
            if entity_id is not None:
                if ent_reg.async_get_entity_id("sensor", DOMAIN, new_uid) is None:
                    _LOGGER.info("Migrating entity unique_id '%s' → '%s'", old_uid, new_uid)
                    ent_reg.async_update_entity(entity_id, new_unique_id=new_uid)
                else:
                    _LOGGER.info("Removing old entity '%s' (corrected uid already exists)", entity_id)
                    ent_reg.async_remove(entity_id)

    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await coordinator.api.async_shutdown()
        raise
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator
    _LOGGER.debug("MSpa integration %s setup %s %s", DOMAIN, entry.title, entry.entry_id)

    # The manifest version of the code actually on disk, which a hot deploy stamps with
    # the commit it came from ("2026.8.2-beta+hot.f6c1d54").  HACS's update entity
    # reports what HACS installed and is blind to a hot deploy, so without this there is
    # no way to tell which build is running.  Read before the platforms are set up, so
    # the Ready at sensor carries it from its very first state rather than after a poll.
    # str() matters: the loader hands back an AwesomeVersion, which is not serialisable
    # as a state attribute.
    coordinator.integration_version = "unknown"
    try:
        coordinator.integration_version = str(
            (await async_get_integration(hass, DOMAIN)).version or "unknown")
    except Exception:  # noqa: BLE001 - a diagnostic must never break setup
        _LOGGER.debug("Could not read the integration version", exc_info=True)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Ensure options changes cause an immediate refresh
    entry.async_on_unload(entry.add_update_listener(async_options_updated))

    _register_services(hass, coordinator)
    _LOGGER.info("MSpa integration %s %s setup complete",
                 DOMAIN, coordinator.integration_version)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    _LOGGER.debug("Unloading MSpa integration %s for entry %s", DOMAIN, entry.entry_id)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.api.async_shutdown()
        remaining = hass.data.get(DOMAIN, {})
        if not remaining:
            # Last entry unloaded — clean up services and cached auth
            _unregister_services(hass)
            auth_store = hass.data.pop("mspa_auth", None) or {}
            # Close the pooled connections rather than leaving them to the garbage
            # collector, which on a reload would otherwise strand a socket per account
            # until it noticed. In the executor because close() does I/O.
            for entry_data in auth_store.values():
                session = entry_data.get("session")
                if session is not None:
                    await hass.async_add_executor_job(session.close)
            _LOGGER.debug("MSpa integration %s fully unloaded — services, auth cache and connections cleared", DOMAIN)
        else:
            # Re-register services pointing at a still-active coordinator
            remaining_coordinator = next(iter(remaining.values()))
            _register_services(hass, remaining_coordinator)
            _LOGGER.debug(
                "MSpa entry %s unloaded; services re-registered on remaining entry",
                entry.entry_id,
            )
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the cached Mesh keys when the config entry is removed."""
    await bluetooth_profile_store(hass, entry.entry_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry
) -> bool:
    """Prevent removing a device independently of its config entry.

    Each MSpa config entry represents exactly one spa device.  Deleting the
    device from the device page would leave the coordinator running with no
    owner.  Returning False tells HA to block the deletion and direct the
    user to delete the integration entry instead.
    """
    return False


async def async_options_updated(hass: HomeAssistant, entry: ConfigEntry):
    """Handle options update by refreshing coordinator data."""
    coordinator = hass.data[DOMAIN].get(entry.entry_id)
    if coordinator:
        await coordinator.api.async_set_bluetooth_fallback(
            entry.options.get(CONF_BLUETOOTH_FALLBACK, DEFAULT_BLUETOOTH_FALLBACK)
        )
        await coordinator.async_request_refresh()
