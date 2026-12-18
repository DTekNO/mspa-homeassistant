"""MSpa Bluetooth Mesh I/O through Home Assistant's Bluetooth manager."""

import asyncio
from hashlib import blake2s
import logging

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.helpers.storage import Store
from homeassistant.util.json import load_json

from .connection import WifiRecoveryError
from .const import DOMAIN, LEGACY_DEVICE_ID
from .mesh.mesh import PROXY_SERVICE, Profile, network_id
from .mesh.protocol import MeshSession, write_attribute

_LOGGER = logging.getLogger(__name__)

_DEVICE_FIELDS = (
    "device_id",
    "product_id",
    "device_alias",
    "product_series",
    "product_model",
    "software_version",
    "wifi_version",
    "mcu_version",
    "url",
    "sn",
    "mac",
    "device_uuid",
)


def _uuid(value):
    return value.replace("-", "").lower() if isinstance(value, str) else ""


def _address(value):
    return int(value, 16) if isinstance(value, str) else int(value)


def _profile_for_device(config, device, detail):
    """Import only the Mesh node that corresponds to this cloud device."""
    target_id = device["device_id"]
    target_uuid = _uuid(device.get("device_uuid") or detail.get("device_uuid"))
    matches = [
        node
        for node in config.get("nodes", ())
        if (
            _uuid(node.get("deviceUUID") or node.get("UUID")) == target_uuid
            if target_uuid
            else node.get("deviceid") == target_id
        )
    ]
    if len(matches) != 1:
        raise ValueError("The cloud account did not supply this spa's Mesh node")
    node = matches[0]
    for network in config.get("netKeys", ()):
        net_key = bytes.fromhex(network["key"])
        app_keys = {bytes.fromhex(key) for key in network.get("appKeys", ())}
        for binding in node.get("appKeys", ()):
            app_key = bytes.fromhex(binding["key"])
            if bytes.fromhex(binding["netKey"]) != net_key or app_key not in app_keys:
                continue
            return Profile.from_dict(
                {
                    "name": device.get("device_alias")
                    or device.get("product_model")
                    or "MSpa",
                    "model": device.get("product_model") or "MSpa",
                    "device_uuid": node.get("deviceUUID") or node.get("UUID"),
                    "unicast_address_hex": f"{_address(node['unicastAddress']):04x}",
                    "net_key": net_key.hex(),
                    "app_key": app_key.hex(),
                    "wifi_version": device.get("wifi_version") or "",
                    "mcu_version": device.get("mcu_version") or "",
                }
            )
    raise ValueError("The cloud account did not supply this spa's bound Mesh keys")


def bluetooth_profile_store(hass, entry_id):
    """Store the paired device identity and Mesh keys privately per config entry."""
    return Store(hass, 1, f"{DOMAIN}.bluetooth.{entry_id}", private=True)


class MSpaBluetooth:
    """Find and control the authenticated spa using an active Bluetooth proxy."""

    def __init__(self, hass, entry_id, device_id):
        self.hass = hass
        self.entry_id = entry_id
        self.device_id = device_id
        self.profile = None
        self.device = None
        self.detail = {}
        self._source = None
        self._profile_store = bluetooth_profile_store(hass, entry_id)
        self._sequence_store = None
        self._sequence = None
        self._sequence_lock = asyncio.Lock()
        self._session = None

    async def async_load(self):
        """Restore credentials and identity for startup without the cloud."""
        if self.profile is not None:
            return
        saved = await self._profile_store.async_load()
        if not saved:
            return
        device = saved["device"]
        saved_device_id = device.get("device_id")
        if not saved_device_id or self.device_id not in (None, LEGACY_DEVICE_ID, saved_device_id):
            return
        self._set_profile(
            Profile.from_dict(saved["profile"]),
            saved["source"],
            device,
            saved.get("detail", {}),
        )

    def _set_profile(self, profile, source, device, detail):
        net = network_id(profile.net_key).hex()
        sources = self.hass.data.setdefault("mspa_mesh_sources", {})
        if (
            not isinstance(source, int)
            or not 1 <= source <= 0x7FFF
            or source == profile.unicast_address
        ):
            raise ValueError("Invalid MSpa Bluetooth controller address")
        if sources.get((net, source), self.entry_id) != self.entry_id:
            raise ValueError("MSpa Bluetooth controller address is already in use")
        if self.profile is not None:
            sources.pop((network_id(self.profile.net_key).hex(), self._source), None)
        sources[(net, source)] = self.entry_id
        self.profile, self._source = profile, source
        self.device, self.detail = device, detail
        self.device_id = device["device_id"]
        self._sequence_store = Store(
            self.hass, 1, f"mspa.mesh_sequence.{net}.{source:04x}", atomic_writes=True
        )
        self._sequence = None

    async def async_import(self, config, device, detail):
        profile = _profile_for_device(config, device, detail)
        if self.profile == profile:
            return
        if self.profile is not None and self.profile.net_key == profile.net_key:
            source = self._source
        else:
            allocated = set()
            for node in config.get("nodes", ()):
                if node.get("unicastAddress") is not None:
                    address = _address(node["unicastAddress"])
                    allocated.update(
                        range(address, address + max(1, len(node.get("elements", ()))))
                    )
            net = network_id(profile.net_key).hex()
            sources = self.hass.data.setdefault("mspa_mesh_sources", {})
            seed = int.from_bytes(
                blake2s(self.entry_id.encode(), digest_size=2).digest(), "big"
            )
            source = next(
                address
                for offset in range(0x1FFB)
                if (address := 0x6000 + (seed + offset) % 0x1FFB) not in allocated
                and sources.get((net, address), self.entry_id) == self.entry_id
            )
        metadata = {key: device[key] for key in _DEVICE_FIELDS if key in device}
        await self.async_close()
        self._set_profile(profile, source, metadata, detail)
        try:
            await self._async_save(
                self._profile_store,
                {
                    "profile": profile.as_dict(),
                    "source": source,
                    "device": metadata,
                    "detail": detail,
                },
            )
        except BaseException:
            self._free_source()
            self.profile = None
            raise

    async def _async_save(self, store, data):
        await store.async_save(data)
        # Store logs disk failures internally. Verify that the write reached disk.
        persisted = await self.hass.async_add_executor_job(load_json, store.path)
        if persisted.get("data") != data:
            raise OSError("MSpa could not persist Bluetooth connection data")

    async def _reserve_sequence(self, iv, count=1):
        """Persist the next sequence before sending one packet or a contiguous block."""
        async with self._sequence_lock:
            if self._sequence is None:
                saved = await self._sequence_store.async_load()
                self._sequence = saved if saved is not None else {"iv": iv, "next": 1}
            seq = self._sequence.get("next")
            if (
                self._sequence.get("iv") != iv
                or type(seq) is not int
                or not 1 <= count <= 32
                or not 1 <= seq <= 0xFFFFFF - count
            ):
                raise ValueError(
                    "Unsupported MSpa Mesh IV index or exhausted sequence numbers"
                )
            self._sequence = {"iv": iv, "next": seq + count}
            pending = asyncio.create_task(
                self._async_save(self._sequence_store, self._sequence)
            )
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                await asyncio.gather(pending, return_exceptions=True)
                raise
            return seq

    async def _find_proxy(self):
        """Wait for an advertisement from the configured subnet."""
        candidates = {}
        discovery = asyncio.Event()

        def discovered(info, _change=None):
            service_data = info.service_data.get(PROXY_SERVICE)
            if service_data is not None and (
                match := self.profile.match_proxy(bytes(service_data))
            ):
                candidates[info.address] = (match == "node_identity", info.rssi)
                discovery.set()

        for info in bluetooth.async_discovered_service_info(
            self.hass, connectable=True
        ):
            discovered(info)

        def get_candidate():
            for address in sorted(candidates, key=candidates.get, reverse=True):
                if bluetooth.async_ble_device_from_address(
                    self.hass, address, connectable=True
                ):
                    return address
            return None

        if address := get_candidate():
            return address
        discovery.clear()
        unsubscribe = bluetooth.async_register_callback(
            self.hass,
            discovered,
            {"service_uuid": PROXY_SERVICE, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        try:
            await asyncio.wait_for(discovery.wait(), 15)
            if address := get_candidate():
                return address
            raise ConnectionError(
                "No connectable proxy can reach the spa's Mesh network"
            )
        finally:
            unsubscribe()

    async def _connected_session(self):
        if (
            self._session
            and not self._session.closed
            and self._session.client.is_connected
        ):
            return self._session
        await self.async_close()
        if self.profile is None:
            raise ConnectionError("No Mesh keys are available for this MSpa account")
        address = await self._find_proxy()

        def get_device():
            return bluetooth.async_ble_device_from_address(
                self.hass, address, connectable=True
            )

        device = get_device()
        if device is None:
            raise ConnectionError("The Bluetooth proxy stopped seeing the spa")
        session = self._session = MeshSession(
            self.profile,
            self._reserve_sequence,
            lambda _: None,
            source=self._source,
            timeout=22,
        )

        def disconnected(_client):
            self.hass.loop.call_soon_threadsafe(session.disconnected)

        async with asyncio.timeout(32):
            session.client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                "MSpa",
                disconnected_callback=disconnected,
                max_attempts=2,
                ble_device_callback=get_device,
            )
            if session.client.services.get_service(PROXY_SERVICE) is None:
                raise ConnectionError("The spa did not expose the Mesh Proxy service")
            await session.open(session.client)
        return session

    async def async_read(self):
        try:
            data = await (await self._connected_session()).read()
        except (Exception, asyncio.CancelledError):
            await self.async_close()
            raise
        # Match the cloud's representation of the device's hexadecimal fault codes.
        for key in ("fault", "warning"):
            if key in data:
                data[key] = f"{data[key]:02X}" if data[key] else ""
        return data

    async def async_write(self, requested):
        desired = {
            key: int(value) if float(value).is_integer() else value
            for key, value in requested.items()
        }
        for key, value in desired.items():
            write_attribute(key, value)
        if desired.get("heater_state") == 1 and desired.get("filter_state") == 0:
            raise ValueError("The circulation pump must run while the heater is on")

        try:
            session = await self._connected_session()
            if desired.get("heater_state") == 1:
                status = await session.read()
                if status.get("filter_state") != 1 or status.get("fault"):
                    raise ConnectionError(
                        "The spa must confirm circulation and clear faults before heating"
                    )
            if desired.get("filter_state") == 0:
                # Confirm heater off before stopping circulation.
                await session.write({"heater_state": 0})
                desired.pop("heater_state", None)

            if "bubble_state" in desired and "bubble_level" in desired:
                level = desired.pop("bubble_level")
                if desired["bubble_state"]:
                    desired = {"bubble_level": level, **desired}
            await session.write(desired)
        except (Exception, asyncio.CancelledError):
            await self.async_close()
            raise

    async def async_reconnect_wifi(self, prepare_payload):
        """Confirm the paired spa is reachable before requesting its activation code."""
        try:
            session = await self._connected_session()
            await session.read()
        except asyncio.CancelledError:
            await self.async_close()
            raise
        except Exception:
            await self.async_close()
            raise WifiRecoveryError(
                "The paired spa could not be reached over Bluetooth."
            ) from None

        payload = await prepare_payload()
        try:
            if not await session.send_wifi_settings(payload):
                _LOGGER.debug("MSpa Wi-Fi message was not fully acknowledged by the spa")
        except (OSError, BleakError, RuntimeError) as error:
            # The spa can disconnect while applying the Wi-Fi settings.
            _LOGGER.debug("MSpa Wi-Fi delivery could not be confirmed (%s)", type(error).__name__)
            await self.async_close()

    async def async_close(self):
        if self._session is not None:
            session, self._session = self._session, None
            await session.close()

    def _free_source(self):
        if self.profile is not None:
            self.hass.data["mspa_mesh_sources"].pop(
                (network_id(self.profile.net_key).hex(), self._source), None
            )

    async def async_shutdown(self):
        await self.async_close()
        self._free_source()
