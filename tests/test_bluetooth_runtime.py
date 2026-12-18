"""Exercise the installed MSpa API and sequence persistence without radios."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import requests

from custom_components.mspa.connection import WifiRecoveryError
from custom_components.mspa.mesh.protocol import write_attribute


class TestStorage:
    """Persist the Store payload to disk so a new client can load it."""

    __test__ = False

    def __init__(self, hass, version, key, **kwargs):
        self.path = hass.storage_path / key
        self.version = version

    async def async_load(self):
        return self.read_json(self.path).get("data") if self.path.exists() else None

    async def async_save(self, data):
        self.path.write_text(json.dumps({"version": self.version, "data": data}), encoding="utf-8")

    @staticmethod
    def read_json(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_api():
    # tests/conftest.py stubs the API for coordinator tests. Use the real API and
    # Mesh transport here, with only HA's file storage and executor boundary faked.
    module_path = Path(__file__).resolve().parents[1] / "custom_components/mspa/mspa_api.py"
    spec = importlib.util.spec_from_file_location("custom_components.mspa._bluetooth_test_api", module_path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "homeassistant.helpers.storage": SimpleNamespace(Store=TestStorage),
        "homeassistant.util.json": SimpleNamespace(load_json=TestStorage.read_json),
    }):
        spec.loader.exec_module(module)
    return module


MSpaApiClient = _load_api().MSpaApiClient


NET_KEY = "00112233445566778899aabbccddeeff"
APP_KEY = "ffeeddccbbaa99887766554433221100"
DEVICE = {"device_id": "spa-test", "product_id": "frame",
          "device_alias": "Mono", "device_uuid": "mesh-test", "wifi_version": "141",
          "mac": "11:22:33:AA:BB:CC", "binding_role": 1}
MESH = {
    "netKeys": [{"key": NET_KEY, "appKeys": [APP_KEY]}],
    "nodes": [{"deviceUUID": DEVICE["device_uuid"], "unicastAddress": "0144",
               "appKeys": [{"netKey": NET_KEY, "key": APP_KEY}]}],
}


def response(data=None, **extra):
    body = {"data": data, **extra}
    return SimpleNamespace(status_code=200, json=lambda: body, text=json.dumps(body),
                           raise_for_status=lambda: None)


class IntegrationApiTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.hass = SimpleNamespace(data={}, storage_path=Path(self.temp_dir.name), async_add_executor_job=asyncio.to_thread)
        self.online = True

    def client(self, *, device_id=DEVICE["device_id"], options=None, data=None):
        entry = SimpleNamespace(
            entry_id="test-entry", data=data or {},
            options={"bluetooth_fallback": True} if options is None else options,
        )
        coordinator = SimpleNamespace(config_entry=entry)
        client = MSpaApiClient(self.hass, "test@example.invalid", "synthetic-password-hash",
                               coordinator, device_id=device_id)
        self.addCleanup(client._session.close)
        return client

    def get(self, url, **kwargs):
        if url.endswith("/api/enduser/devices/"):
            return response({"list": [DEVICE]})
        if url.endswith("/api/device/detail/"):
            return response({"device_uuid": DEVICE["device_uuid"], "product_series": "FRAME"})
        raise AssertionError("Unexpected GET")

    def post(self, url, **kwargs):
        if url.endswith("/api/mesh/network"):
            return response(MESH)
        if url.endswith("/api/device/thing_shadow/"):
            return response({"is_online": self.online, "water_temperature": 66})
        raise AssertionError("A cloud write was sent during Bluetooth fallback")

    async def test_existing_entry_defaults_to_cloud_without_requesting_mesh_keys(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post) as post:
            spa = self.client(options={})
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            self.assertFalse(spa.bluetooth_fallback_enabled)
            self.assertEqual((await spa.get_hot_tub_status())["water_temperature"], 66)
            self.assertEqual(spa.connection_type, "Wi-Fi")
            self.assertTrue(all(not call.args[0].endswith("/api/mesh/network") for call in post.call_args_list))
            await spa.async_shutdown()

    async def test_installed_temperature_control_routes_to_ble_and_wifi_returns(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client()
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            self.assertIsNotNone(spa._bluetooth.profile)
            self.assertEqual(spa.device_id, DEVICE["device_id"])
            self.assertEqual((await spa.get_hot_tub_status())["water_temperature"], 66)
            self.assertEqual(spa.connection_type, "Wi-Fi")

            self.online = False
            spa._bluetooth.async_read = AsyncMock(return_value={"water_temperature": 67})
            spa._bluetooth.async_write = AsyncMock()
            self.assertEqual((await spa.get_hot_tub_status())["water_temperature"], 67)
            self.assertEqual(spa.connection_type, "Bluetooth")
            await spa.set_temperature_setting(39.5)
            spa._bluetooth.async_write.assert_awaited_once_with({"temperature_setting": 79.0})
            await spa.async_set_bluetooth_fallback(False)
            self.online = True
            await spa.get_hot_tub_status()
            self.assertEqual(spa.connection_type, "Wi-Fi")
            await spa.async_shutdown()

    async def test_wifi_recovery_uses_the_owner_ticket_and_verifies_wifi(self):
        def vendor_post(url, **kwargs):
            if url.endswith("/api/device/bind/code"):
                self.assertEqual(kwargs["headers"]["authorization"], "token fake-cloud-token")
                self.assertEqual(kwargs["json"], {"mac": DEVICE["mac"], "product_id": "frame"})
                return response({
                    "activation_url": "https://activate.example.invalid/",
                    "bind_code": "test-ticket", "mac": "112233aabbcc", "product_id": "frame",
                })
            return self.post(url, **kwargs)

        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=vendor_post) as post:
            spa = self.client(
                options={}, data={"wifi_ssid": "Spa Network", "wifi_password": "test-password"}
            )
            self.assertFalse(spa.bluetooth_fallback_enabled)
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            async def send_over_mesh(payload):
                self.assertEqual(payload[:6], bytes.fromhex("d1220900000a"))
                self.assertEqual(json.loads(payload[6:]), {
                    "type": "apinfo",
                    "data": {
                        "ssid": "Spa Network", "password": "test-password",
                        "activate_url": "https://activate.example.invalid/",
                        "binding_code": "test-ticket", "user_token": "fake-cloud-token",
                    },
                })
                self.online = True  # Test the readback even when the radio disconnects.
                raise ConnectionError()

            session = SimpleNamespace(
                read=AsyncMock(return_value={"water_temperature": 66}),
                send_wifi_settings=AsyncMock(side_effect=send_over_mesh),
                close=AsyncMock(),
            )
            spa._bluetooth._connected_session = AsyncMock(return_value=session)
            self.online = False
            result = await spa.async_reconnect_wifi("Spa Network", "test-password")
            self.assertEqual(result, "restored")
            self.assertEqual(spa.connection_type, "Wi-Fi")
            session.read.assert_awaited_once()
            session.send_wifi_settings.assert_awaited_once()
            ticket_count = sum(call.args[0].endswith("/api/device/bind/code") for call in post.call_args_list)
            self.assertEqual(ticket_count, 1)
            self.assertEqual(
                await spa.async_reconnect_wifi("Spa Network", "test-password"), "already_connected"
            )
            self.assertEqual(spa._bluetooth._connected_session.await_count, 1)
            await spa.async_shutdown()

    async def test_wifi_recovery_denies_a_shared_account_before_requesting_a_ticket(self):
        guest = {**DEVICE, "binding_role": 2}

        def get(url, **kwargs):
            if url.endswith("/api/enduser/devices/"):
                return response({"list": [guest]})
            return self.get(url, **kwargs)

        with patch.object(requests.Session, "get", side_effect=get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client()
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            self.online = False
            session = SimpleNamespace(read=AsyncMock(), send_wifi_settings=AsyncMock(), close=AsyncMock())
            spa._bluetooth._connected_session = AsyncMock(return_value=session)
            with self.assertRaisesRegex(WifiRecoveryError, "owner"):
                await spa.async_reconnect_wifi("Spa Network", "test-password")
            session.send_wifi_settings.assert_not_awaited()
            await spa.async_shutdown()

    async def test_keys_and_sequence_survive_restart_without_cloud(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client()
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            first, second = await asyncio.gather(
                spa._bluetooth._reserve_sequence(0), spa._bluetooth._reserve_sequence(0)
            )
            self.assertEqual({first, second}, {1, 2})
            self.assertEqual(await spa._bluetooth._reserve_sequence(0, 21), 3)
            await spa.async_shutdown()

        with patch.object(requests.Session, "get", side_effect=TimeoutError()), \
                patch.object(requests.Session, "post", side_effect=TimeoutError()):
            restored = self.client()
            await restored.async_init()
            self.assertEqual(restored.device_id, "spa-test")
            self.assertEqual(restored._bluetooth.profile.app_key, bytes.fromhex(APP_KEY))
            self.assertEqual(await restored._bluetooth._reserve_sequence(0), 24)
            restored._bluetooth.async_read = AsyncMock(return_value={"water_temperature": 65})
            self.assertEqual((await restored.get_hot_tub_status())["water_temperature"], 65)
            self.assertEqual(restored.connection_type, "Bluetooth")
            await restored.async_shutdown()

    async def test_legacy_entry_can_restore_its_mesh_device_without_the_cloud(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client(device_id=None)
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            await spa.async_shutdown()

        with patch.object(requests.Session, "get", side_effect=TimeoutError()), \
                patch.object(requests.Session, "post", side_effect=TimeoutError()):
            restarted = self.client(device_id=None)
            await restarted.async_init()
            restarted._bluetooth.async_read = AsyncMock(return_value={"water_temperature": 68})
            self.assertEqual((await restarted.get_hot_tub_status())["water_temperature"], 68)
            self.assertEqual(restarted.device_id, DEVICE["device_id"])
            self.assertEqual(restarted.connection_type, "Bluetooth")
            await restarted.async_shutdown()

    async def test_uvc_filter_hold_reaches_the_ble_session(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client()
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            self.online = False
            session = SimpleNamespace(
                read=AsyncMock(return_value={"heater_state": 0, "filter_state": 1, "uvc_state": 0}),
                write=AsyncMock(), close=AsyncMock(),
            )
            spa._bluetooth._connected_session = AsyncMock(return_value=session)
            result = await spa.set_uvc_state(1, filter_state=1)
            self.assertEqual(result, {"message": "SUCCESS"})
            self.assertEqual(spa.connection_type, "Bluetooth")
            session.write.assert_awaited_once_with({"uvc_state": 1, "filter_state": 1})
            await spa.async_shutdown()

    async def test_ble_commands_preserve_the_existing_heater_interlock(self):
        with patch.object(requests.Session, "get", side_effect=self.get), \
                patch.object(requests.Session, "post", side_effect=self.post):
            spa = self.client()
            spa.set_token_in_hass("fake-cloud-token")
            await spa.async_init()
            session = SimpleNamespace(
                read=AsyncMock(return_value={"filter_state": 0, "fault": 0}),
                write=AsyncMock(), close=AsyncMock(),
            )
            spa._bluetooth._connected_session = AsyncMock(return_value=session)
            await spa._bluetooth.async_write({"filter_state": 0, "heater_state": 0})
            self.assertEqual([call.args[0] for call in session.write.await_args_list],
                             [{"heater_state": 0}, {"filter_state": 0}])
            session.write.reset_mock()
            with self.assertRaises(ConnectionError):
                await spa._bluetooth.async_write({"heater_state": 1})
            session.write.assert_not_awaited()
            self.assertEqual(write_attribute("temperature_unit", 1).hex(), "d1220900010a080101")
            await spa.async_shutdown()
