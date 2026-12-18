"""Select the MSpa cloud or its local Bluetooth Mesh connection."""

import asyncio
from collections.abc import Mapping
import logging
from time import monotonic

WIFI = "Wi-Fi"
BLUETOOTH = "Bluetooth"
WIFI_RECHECK_SECONDS = 30
WIFI_RECOVERY_TIMEOUT = 90
WIFI_RECOVERY_POLL_INTERVAL = 5

_LOGGER = logging.getLogger(__name__)
_WIFI_ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError)


class SpaConnectionError(RuntimeError):
    """Neither connection could verify the spa's current state."""


class WifiRecoveryError(RuntimeError):
    """The manual Wi-Fi recovery could not proceed or be verified."""


def spa_is_online(status):
    """Treat explicit offline states as unreachable, even with a cached shadow."""
    online = str(status.get("is_online", True)).strip().lower()
    connect_type = str(status.get("ConnectType", "")).strip().lower()
    return online not in {"false", "0", "offline"} and connect_type != "offline"


class MSpaConnection:
    """Serialize reads and writes while preferring the spa's Wi-Fi connection."""

    def __init__(self, cloud_read, cloud_write, bluetooth=None, *, clock=monotonic):
        self._cloud_read = cloud_read
        self._cloud_write = cloud_write
        self._bluetooth = bluetooth
        self._clock = clock
        self._wifi_retry_at = 0.0
        self._lock = asyncio.Lock()
        self.kind = None

    async def async_set_bluetooth(self, bluetooth):
        async with self._lock:
            if self._bluetooth is bluetooth:
                return
            if self._bluetooth is not None:
                await self._bluetooth.async_close()
            self._bluetooth = bluetooth
            self._wifi_retry_at = 0.0
            if self.kind == BLUETOOTH:
                self.kind = None

    async def async_read(self):
        async with self._lock:
            return await self._read()

    async def _read(self):
        if self._bluetooth is None:
            try:
                data = await self._cloud_read()
                self.kind = WIFI if spa_is_online(data) else None
                return data
            except Exception:
                self.kind = None
                raise

        attempted_wifi = self._clock() >= self._wifi_retry_at
        offline_shadow = None
        if attempted_wifi:
            data = await self._read_wifi()
            if data is not None:
                if spa_is_online(data):
                    return data
                offline_shadow = data

        was_on_bluetooth = self.kind == BLUETOOTH
        try:
            return await self._read_bluetooth()
        except Exception as error:
            self.kind = None
            if not attempted_wifi and was_on_bluetooth:
                data = await self._read_wifi()
                if data is not None:
                    if spa_is_online(data):
                        return data
                    offline_shadow = data
            if offline_shadow is not None:
                return {**offline_shadow, "is_online": False}
            raise SpaConnectionError(
                f"MSpa is unreachable over Wi-Fi and Bluetooth ({type(error).__name__})"
            ) from error

    async def _read_wifi(self, *, require_online_confirmation=False):
        try:
            data = await self._cloud_read()
            if not isinstance(data, Mapping) or not data:
                raise SpaConnectionError("MSpa returned no Wi-Fi status")
        except _WIFI_ERRORS as error:
            self._wifi_retry_at = self._clock() + WIFI_RECHECK_SECONDS
            _LOGGER.debug("MSpa Wi-Fi status unavailable: %s", type(error).__name__)
            return None

        if not spa_is_online(data):
            self._wifi_retry_at = self._clock() + WIFI_RECHECK_SECONDS
            return data

        if require_online_confirmation and (
            str(data.get("is_online", "")).strip().lower() not in {"true", "1", "online"}
            and str(data.get("ConnectType", "")).strip().lower() != "online"
        ):
            return None

        self._wifi_retry_at = 0.0
        if self.kind == BLUETOOTH:
            await self._bluetooth.async_close()
            _LOGGER.info("MSpa resumed its Wi-Fi connection")
        self.kind = WIFI
        return data

    async def _read_bluetooth(self):
        raw = await self._bluetooth.async_read()
        if self.kind != BLUETOOTH:
            _LOGGER.info("MSpa switched to Bluetooth")
        self.kind = BLUETOOTH
        return {**raw, "is_online": True}

    async def async_reconnect_wifi(self, bluetooth, prepare_payload):
        """Submit the saved network once, then wait for cloud confirmation."""
        async with self._lock:
            data = await self._read_wifi(require_online_confirmation=True)
            if data is not None and spa_is_online(data):
                return "already_connected"

            try:
                await bluetooth.async_reconnect_wifi(prepare_payload)
                if self._bluetooth is bluetooth:
                    self.kind = BLUETOOTH
            finally:
                if self._bluetooth is not bluetooth:
                    await bluetooth.async_close()

        # Keep the command path available over Bluetooth between status checks.
        try:
            async with asyncio.timeout(WIFI_RECOVERY_TIMEOUT):
                while True:
                    async with self._lock:
                        data = await self._read_wifi(require_online_confirmation=True)
                        if data is not None and spa_is_online(data):
                            return "restored"
                    await asyncio.sleep(WIFI_RECOVERY_POLL_INTERVAL)
        except TimeoutError:
            raise WifiRecoveryError(
                "The spa did not report a Wi-Fi connection within 90 seconds."
            ) from None

    async def async_command(self, desired):
        async with self._lock:
            if self._bluetooth is None:
                return await self._cloud_write(desired)

            await self._read()
            if self.kind is None:
                raise SpaConnectionError("MSpa is offline over Wi-Fi and Bluetooth")
            if self.kind == BLUETOOTH:
                try:
                    await self._bluetooth.async_write(desired)
                except Exception as error:
                    self.kind = None
                    raise SpaConnectionError(
                        f"MSpa could not confirm the Bluetooth command ({type(error).__name__})"
                    ) from error
                return {"message": "SUCCESS"}

            try:
                result = await self._cloud_write(desired)
            except _WIFI_ERRORS:
                self._wifi_retry_at = self._clock() + WIFI_RECHECK_SECONDS
            else:
                message = (
                    str(result.get("message", "")).lower()
                    if isinstance(result, dict)
                    else ""
                )
                if "offline" not in message and "not online" not in message:
                    return result
                self._wifi_retry_at = self._clock() + WIFI_RECHECK_SECONDS

            # If delivery was uncertain, verify state before reissuing the command.
            try:
                current = await self._read_bluetooth()
                expected = dict(desired)
                if desired.get("filter_state") == 0:
                    expected["heater_state"] = 0
                if any(current.get(name) != value for name, value in expected.items()):
                    await self._bluetooth.async_write(desired)
            except Exception as error:
                self.kind = None
                raise SpaConnectionError(
                    f"MSpa could not confirm the command over either connection ({type(error).__name__})"
                ) from error
            return {"message": "SUCCESS"}
