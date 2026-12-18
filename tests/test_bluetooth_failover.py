"""Behavior of the installed integration's two control paths."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from custom_components.mspa import connection


class FailoverTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 100
        self.cloud_read = AsyncMock(return_value={"water_temperature": 66, "is_online": 1})
        self.cloud_write = AsyncMock(return_value={"message": "SUCCESS"})
        self.ble = AsyncMock()
        self.ble.async_read.return_value = {"water_temperature": 67, "heater_state": 0}
        self.transport = connection.MSpaConnection(
            self.cloud_read, self.cloud_write, self.ble, clock=lambda: self.now
        )

    async def test_wifi_then_bluetooth_then_wifi_again(self):
        self.assertEqual((await self.transport.async_read())["water_temperature"], 66)
        self.assertEqual(self.transport.kind, "Wi-Fi")
        self.ble.async_read.assert_not_awaited()

        self.cloud_read.return_value = {"water_temperature": 66, "is_online": "False"}
        self.assertEqual((await self.transport.async_read())["water_temperature"], 67)
        self.assertEqual(self.transport.kind, "Bluetooth")
        await self.transport.async_command({"heater_state": 0})
        self.ble.async_write.assert_awaited_once_with({"heater_state": 0})
        self.cloud_write.assert_not_awaited()

        self.now += 31
        self.cloud_read.return_value = {"water_temperature": 68, "is_online": True}
        self.assertEqual((await self.transport.async_read())["water_temperature"], 68)
        self.assertEqual(self.transport.kind, "Wi-Fi")
        self.ble.async_close.assert_awaited_once()

    async def test_uncertain_wifi_write_checks_ble_before_sending_again(self):
        self.cloud_write.side_effect = TimeoutError()
        self.ble.async_read.return_value = {"heater_state": 0, "filter_state": 0}
        outcome = await self.transport.async_command({"filter_state": 0})
        self.assertEqual(outcome, {"message": "SUCCESS"})
        self.assertEqual(self.transport.kind, "Bluetooth")
        self.ble.async_read.assert_awaited_once()
        self.ble.async_write.assert_not_awaited()

    async def test_failed_routes_have_no_active_connection(self):
        self.cloud_read.side_effect = ConnectionError()
        self.ble.async_read.side_effect = ConnectionError()
        with self.assertRaises(connection.SpaConnectionError):
            await self.transport.async_read()
        self.assertIsNone(self.transport.kind)

    async def test_segment_ack_and_shadow_without_online_flag_do_not_confirm_recovery(self):
        self.cloud_read.return_value = {"water_temperature": 66}
        self.ble.async_reconnect_wifi.return_value = True
        with patch.object(connection, "WIFI_RECOVERY_TIMEOUT", 0.01):
            with self.assertRaises(connection.WifiRecoveryError):
                await self.transport.async_reconnect_wifi(self.ble, AsyncMock())
        self.ble.async_reconnect_wifi.assert_awaited_once()
        self.ble.async_close.assert_not_awaited()

    async def test_disabled_bluetooth_keeps_the_cloud_command_path(self):
        await self.transport.async_set_bluetooth(None)
        await self.transport.async_command({"uvc_state": 0})
        self.cloud_write.assert_awaited_once_with({"uvc_state": 0})
        self.ble.async_read.assert_not_awaited()
