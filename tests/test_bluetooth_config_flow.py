"""Exercise the optional Wi-Fi fields through both configuration flows."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch


class ConfigFlowStub:
    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)

    def async_show_form(self, **kwargs):
        return kwargs


class TextSelectorStub:
    def __init__(self, config):
        self.config = config

    def __call__(self, value):
        return value

    def serialize(self):
        return {"selector": {"text": self.config}}


def _load_flow():
    path = Path(__file__).resolve().parents[1] / "custom_components/mspa/config_flow.py"
    spec = importlib.util.spec_from_file_location("custom_components.mspa._wifi_test_flow", path)
    module = importlib.util.module_from_spec(spec)
    selectors = MagicMock()
    selectors.TextSelector = TextSelectorStub
    selectors.TextSelectorConfig = dict
    selectors.TextSelectorType = SimpleNamespace(PASSWORD="password")
    config_entries = SimpleNamespace(ConfigFlow=ConfigFlowStub, OptionsFlow=ConfigFlowStub)
    api = SimpleNamespace(DEMO_EMAIL="demo@mspa.test", _DEMO_DEVICES=[])
    with patch.object(sys.modules["homeassistant"], "config_entries", config_entries), patch.dict(sys.modules, {
        "homeassistant.helpers.selector": selectors,
        "custom_components.mspa.mspa_api": api,
    }):
        # The default test harness bypasses voluptuous. These tests validate the
        # actual schema with the package installed through requirements-test.txt.
        sys.modules.pop("voluptuous", None)
        spec.loader.exec_module(module)
    return module.MSpaConfigFlow


MSpaConfigFlow = _load_flow()


class WifiConfigTests(IsolatedAsyncioTestCase):
    async def test_setup_offers_optional_saved_wifi(self):
        flow = MSpaConfigFlow()
        flow._data = {"account_email": "owner@example.invalid", "password": "account-hash"}
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_create_entry = Mock(side_effect=lambda **kwargs: kwargs)
        form = await flow._create_entry_for_device({"device_id": "hot-tub", "product_id": "frame"})
        self.assertEqual(form["step_id"], "wifi_recovery")
        self.assertEqual(form["data_schema"]({}), {})

        entry = await flow.async_step_wifi_recovery({})
        self.assertNotIn("wifi_ssid", entry["data"])
        self.assertEqual(entry["data"]["device_id"], "hot-tub")

        entry = await flow.async_step_wifi_recovery({"wifi_ssid": "Network", "wifi_password": "test-secret"})
        self.assertEqual(entry["data"]["wifi_ssid"], "Network")
        self.assertEqual(entry["data"]["wifi_password"], "test-secret")
        self.assertEqual(entry["data"]["password"], "account-hash")

    async def test_existing_wifi_settings_are_masked_and_can_be_removed(self):
        flow = MSpaConfigFlow()
        entry = SimpleNamespace(data={
            "device_id": "hot-tub", "wifi_ssid": "Saved Network", "wifi_password": "saved-secret",
        })
        flow._get_reconfigure_entry = Mock(return_value=entry)
        flow.async_update_and_abort = Mock(side_effect=lambda _, **kwargs: kwargs)
        form = await flow.async_step_reconfigure()
        self.assertNotIn("saved-secret", repr(form))
        password_field = form["data_schema"].schema["wifi_password"].serialize()
        self.assertEqual(password_field["selector"]["text"]["type"], "password")

        result = await flow.async_step_reconfigure({"wifi_ssid": "Saved Network"})
        self.assertEqual(result["data"]["wifi_password"], "saved-secret")
        changed = await flow.async_step_reconfigure({"wifi_ssid": "New Network"})
        self.assertIn("wifi_password", changed["errors"])
        result = await flow.async_step_reconfigure({"remove_wifi_credentials": True})
        self.assertEqual(result["data"], {"device_id": "hot-tub"})
