import asyncio
import hashlib
import time
import random
import string
import requests
import json

import logging
import functools
import re
from urllib.parse import urlsplit

from .bluetooth_transport import MSpaBluetooth
from .connection import MSpaConnection, SpaConnectionError, WifiRecoveryError

from .const import (
    CONF_BLUETOOTH_FALLBACK,
    CONF_WIFI_SSID,
    DEFAULT_BLUETOOTH_FALLBACK,
    LEGACY_DEVICE_ID,
)
from .mesh.protocol import wifi_settings_payload


_LOGGER = logging.getLogger(__name__)


def _desired(**fields) -> dict:
    """A desired-state block holding only the fields that were actually given.

    A device command is a sparse block: a key the spa is not sent keeps whatever
    value it already had, so `None` has to mean "do not mention this key at all"
    rather than "send nothing for it".  Zero is a value and not an omission,
    which is why the test is against None and not against falsiness.
    """
    return {k: v for k, v in fields.items() if v is not None}


class _MSpaThrottle:
    """Proactive spike-arrest rate limiter shared across all API clients for one account.

    The MSpa API enforces a limit of 3 requests per second. By spacing every
    outbound HTTP call at least MIN_INTERVAL seconds apart we stay well below
    that ceiling regardless of how many coordinators / devices are running.
    """
    MIN_INTERVAL = 0.4  # seconds → max ~2.5 req/s, safely under the 3/s API limit

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last_time: float = 0.0

    async def acquire(self) -> None:
        """Block until it is safe to fire the next API request."""
        async with self._lock:
            now = time.monotonic()
            wait = self.MIN_INTERVAL - (now - self._last_time)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_time = time.monotonic()


# Relevant ids and secrets:
# The App ID is sent in each HTTP request header from the Mspa app.
app_id = "e1c8e068f9ca11eba4dc0242ac120002"
# The App Secret can be determined by decompiling the Mspa app.
app_secret = "87025c9ecd18906d27225fe79cb68349"

# ---------------------------------------------------------------------------
# Developer demo mode
# ---------------------------------------------------------------------------
# Use email "demo@mspa.test" (any password) in the config flow to add virtual
# spa devices without any cloud connectivity.  The devices below are modelled
# on real API responses so every code path is exercised.  Safe to leave in
# production builds — the sentinel email is completely inert for real users.
DEMO_EMAIL = "demo@mspa.test"

_DEMO_DEVICES = [
    {
        "device_id": "demo_device_frame_001",
        "device_alias": "DemoSpa Frame",
        "product_series": "FRAME",
        "product_model": "F-TU062W",
        "software_version": "106",
        "wifi_version": "141",
        "mcu_version": "mcu-3A1",
        "product_id": "DEMO01",
        "url": "",
        "is_online": True,
        "is_connect": True,
        "sn": "DEMO-FRAME-001",
    },
    {
        "device_id": "demo_device_oslouvc_002",
        "device_alias": "DemoSpa Oslo",
        "product_series": "OSLOUVC",
        "product_model": "F-OS063WAP",
        "software_version": "136",
        "wifi_version": "141",
        "mcu_version": "mcu-410",
        "product_id": "DEMO02",
        "url": "",
        "is_online": True,
        "is_connect": True,
        "sn": "DEMO-OSLO-002",
    },
    {
        "device_id": "demo_device_alpine_003",
        "device_alias": "DemoSpa Alpine",
        "product_series": "ALPINE",
        "product_model": "F-AL052D",
        "software_version": "118",
        "wifi_version": "141",
        "mcu_version": "mcu-3B2",
        "product_id": "DEMO03",
        "url": "",
        "is_online": True,
        "is_connect": True,
        "sn": "DEMO-ALPINE-003",
    },
]

_DEMO_STATUS = {
    "water_temperature": 78,   # 39 °C (stored as ×2)
    "temperature_setting": 82, # 41 °C target
    "heater_state": 1,
    "filter_state": 1,
    "bubble_state": 0,
    "jet_state": 0,
    "ozone_state": 1,
    "uvc_state": 1,
    "bubble_level": 1,
    "fault": "",
    "temperature_unit": 0,
    "auto_inflate": 0,
    "filter_current": 42,
    "safety_lock": 0,
    "heat_time_switch": 0,
    "heat_state": 3,
    "heat_time": 120,
    "filter_life": 720,
    "is_online": True,
    "ConnectType": "online",
    "wifivertion": "141",
    "otastatus": 0,
    "trdversion": "1.0",
}


# (connect, read) for every cloud call.
#
# Both halves matter and they fail differently. Without a connect timeout a SYN that
# is never answered — the usual shape of a satellite link that has dropped, as opposed
# to one that refuses — blocks the executor thread indefinitely: the OS will retry for
# minutes before giving up, and nothing above ever hears about it. Without a read
# timeout a server that accepts the connection and then goes quiet does the same.
#
# Two call sites had no timeout at all until 2026-09-11: the write command, and the
# status poll that every update runs. The poll is the worse of the two, because the
# rapid-poll burst fires it once a second for fifteen seconds after a command, so one
# hung call could tie up several executor threads before the burst gave up.
#
# 10 s to connect is generous for a reachable host and short enough that a dead link
# is noticed within one 60 s poll interval. 30 s to read matches what the calls that
# did have a timeout already used, and the worst case of 40 s still lands inside that
# interval — where the old bare `timeout=30` allowed 30 to connect plus 30 to read.
_HTTP_TIMEOUT = (10, 30)
# A stalled cloud request should give way to Bluetooth promptly when fallback is enabled.
_WIFI_FALLBACK_TIMEOUT = (5, 8)


def _new_session() -> requests.Session:
    """One connection-pooling session per account.

    Every call used to go through `requests.get` / `requests.post`, which builds a
    throwaway Session per request: a fresh TCP connect, a fresh TLS handshake and a
    fresh DNS lookup every time. At a 30 s poll that is ~2,900 resolutions a day per
    coordinator, and each one is a chance to fail — which is what produced

        Failed to resolve 'api.iot.the-mspa.com' ([Errno -3] Try again)

    on 2026-09-11, a transient resolver failure during a satellite-link drop. Keeping
    the connection open removes most of those lookups, so a brief DNS outage no longer
    lands on a poll that would otherwise have succeeded.

    Shared per credentials rather than per client, alongside the token and locks, so
    several coordinators on one account share the pool. That is safe here because
    nothing mutates session state after construction: the auth token travels in
    per-request headers, not in `session.headers`, and the API sets no cookies. The
    underlying urllib3 pool is itself thread-safe, which matters because these calls
    run in the executor.

    Retries stay at the requests default of zero. The coordinator already retries by
    polling again in 30 s, and a backoff inside the call could outlast the interval.
    Note this is why the urllib3 message reads "Max retries exceeded" for what was a
    single attempt — the budget is zero and exhausting it raises that fixed wording.
    """
    session = requests.Session()
    # The pool only ever talks to one host, so the defaults (10/10) are ample; naming
    # them makes that a decision rather than an accident.
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8)
    session.mount("https://", adapter)
    return session


class MSpaApiClient:
    def __init__(self, hass, account_email, password, coordinator, region="ROW", token=None, device_id=None):
        self.account_email = account_email
        self.password = password
        self.app_id = app_id
        self.app_secret = app_secret
        self.hass = hass
        self.coordinator = coordinator
        self.region = region if region in ["ROW", "US", "CH"] else "ROW"  # Safe fallback

        # Shared auth state keyed by credentials — all API clients for the same account
        # share one token and one lock so they never race to authenticate simultaneously.
        self._creds_key = hashlib.md5(f"{account_email}:{password}".encode()).hexdigest()
        auth_store = hass.data.setdefault("mspa_auth", {})
        if self._creds_key not in auth_store:
            auth_store[self._creds_key] = {
                "token": token,
                "lock": asyncio.Lock(),      # Serializes authentication across coordinators
                "api_lock": asyncio.Lock(),  # Serializes write commands across coordinators
                "throttle": _MSpaThrottle(), # Proactive rate limiter for all HTTP calls
                "session": _new_session(),   # Connection reuse — see _new_session
            }

        self._target_device_id = device_id  # If set, select this specific device on init
        self.product_id = None
        self.device_id = None
        
        # Regional API endpoints with rock-solid fallback to ROW (Europe)
        self._api_endpoints = {
            "ROW": "https://api.iot.the-mspa.com",
            "US": "https://api.usiot.the-mspa.com",
            "CH": "https://api.mspa.mxchip.com.cn"
        }
        
        # Initialize device attributes
        self.series = None
        self.model = None
        self.software_version = None
        self.product_pic_url = None
        self.serial_number = None
        self.mac_address = None
        self._last_status = None
        self._cloud_device = None
        self._mesh_import_retry_at = 0.0
        self._bluetooth = (
            MSpaBluetooth(hass, coordinator.config_entry.entry_id, device_id)
            if coordinator is not None and not self.is_demo
            else None
        )
        self._bluetooth_enabled = bool(
            self._bluetooth
            and coordinator.config_entry.options.get(
                CONF_BLUETOOTH_FALLBACK, DEFAULT_BLUETOOTH_FALLBACK
            )
        )
        self._connection = MSpaConnection(self._get_wifi_status, self._send_wifi_command)
        
        _LOGGER.debug("DIAGNOSTIC: MSpa API initialized for region: %s, endpoint: %s", 
                     self.region, self.base_url)
    
    @property
    def base_url(self):
        """Get the base URL for the current region with fallback to ROW."""
        return self._api_endpoints.get(self.region, self._api_endpoints["ROW"])

    @property
    def is_demo(self) -> bool:
        """True when running in developer demo mode (no cloud calls made)."""
        return self.account_email == DEMO_EMAIL

    @property
    def _throttle(self) -> _MSpaThrottle:
        """Per-account rate limiter shared by all API clients for this account."""
        return self.hass.data["mspa_auth"][self._creds_key]["throttle"]

    @property
    def connection_type(self):
        return self._connection.kind

    @property
    def bluetooth_fallback_enabled(self):
        return self._bluetooth_enabled

    @property
    def _uses_bluetooth(self):
        return self._bluetooth is not None and (
            self._bluetooth_enabled
            or bool(self.coordinator.config_entry.data.get(CONF_WIFI_SSID))
        )

    @property
    def _session(self) -> requests.Session:
        """Connection-pooling session shared by all API clients for this account.

        Read through the store rather than held on the instance so a client created
        before the store was populated cannot end up with a stale one, and so closing
        the store's session on unload really does close the one in use.
        """
        return self.hass.data["mspa_auth"][self._creds_key]["session"]

    def _adopt_device(self, device: dict) -> None:
        """Take identity and firmware fields from one device record.

        Keeps them on the client and publishes them to the coordinator, which is
        where the device info block and the firmware sensors read them from.

        The live device list and the demo records carry the same keys, so one
        copy serves both.  It was two copies before, and they had already begun
        to drift: one read `url` with an `""` default and the other without, and
        a field added to one would simply be missing from the other.
        """
        self.device_id = device.get("device_id")
        self.product_id = device.get("product_id")
        self.series = device.get("product_series")
        self.model = device.get("product_model")
        self.software_version = device.get("software_version")
        self.product_pic_url = device.get("url")
        self.device_alias = device.get("device_alias")
        self.serial_number = device.get("sn")
        self.mac_address = device.get("mac")

        c = self.coordinator
        c.device_id = self.device_id
        c.product_id = self.product_id
        c.series = self.series
        c.model = self.model
        c.software_version = self.software_version
        c.product_pic_url = self.product_pic_url
        c.device_alias = self.device_alias
        c.serial_number = self.serial_number
        c.mac_address = self.mac_address
        # wifi/mcu versions feed the firmware version sensor
        c.wifi_version = device.get("wifi_version")
        c.mcu_version = device.get("mcu_version")

    async def async_init(self):
        if not self._uses_bluetooth:
            await self._do_async_init()
            return

        await self._load_bluetooth()
        if self._bluetooth.profile is not None:
            try:
                async with asyncio.timeout(12):
                    await self._do_async_init()
            except (OSError, RuntimeError, ValueError) as err:
                _LOGGER.info("MSpa is starting with its stored Bluetooth profile (%s)", type(err).__name__)
                self._adopt_device(self._bluetooth.device)
                self.coordinator.device_detail = self._bluetooth.detail
        else:
            await self._do_async_init()
        await self._refresh_bluetooth_profile()
        await self._connection.async_set_bluetooth(
            self._bluetooth if self._bluetooth_enabled else None
        )

    async def _load_bluetooth(self):
        try:
            await self._bluetooth.async_load()
            if (
                self._bluetooth.device is not None
                and self._target_device_id in (None, LEGACY_DEVICE_ID)
            ):
                self._target_device_id = self._bluetooth.device["device_id"]
        except (OSError, KeyError, ValueError, TypeError) as err:
            _LOGGER.warning("MSpa could not load its stored Bluetooth profile (%s)", type(err).__name__)

    async def async_set_bluetooth_fallback(self, enabled):
        self._bluetooth_enabled = bool(enabled and self._bluetooth is not None)
        if self._uses_bluetooth:
            await self._load_bluetooth()
            self._mesh_import_retry_at = 0.0
            await self._refresh_bluetooth_profile()
        await self._connection.async_set_bluetooth(
            self._bluetooth if self._bluetooth_enabled else None
        )

    async def _refresh_bluetooth_profile(self):
        if (
            not self._uses_bluetooth
            or self._cloud_device is None
            or not self.get_former_token()
            or time.monotonic() < self._mesh_import_retry_at
        ):
            return
        self._mesh_import_retry_at = time.monotonic() + 300
        try:
            await self._throttle.acquire()
            response = await self.hass.async_add_executor_job(
                functools.partial(
                    self._session.post,
                    f"{self.base_url}/api/mesh/network",
                    headers=self._build_headers(self.get_former_token()),
                    json={"is_default": True},
                    timeout=(6, 7),
                )
            )
            response.raise_for_status()
            mesh = response.json().get("data")
            if not isinstance(mesh, dict):
                raise ValueError("Missing Bluetooth Mesh profile")
            await self._bluetooth.async_import(
                mesh, self._cloud_device, self.coordinator.device_detail
            )
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as err:
            _LOGGER.warning(
                "MSpa Bluetooth profile import failed (%s); %s",
                type(err).__name__,
                "using the saved profile" if self._bluetooth.profile else "Wi-Fi remains available",
            )

    async def async_reconnect_wifi(self, ssid, password):
        """Use the manual recovery path for this device's existing owner account."""
        if self._bluetooth is None:
            raise WifiRecoveryError("Wi-Fi recovery requires a paired spa.")
        return await self._connection.async_reconnect_wifi(
            self._bluetooth, functools.partial(self._wifi_activation_payload, ssid, password)
        )

    async def _wifi_activation_payload(self, ssid, password):
        auth_state = self.hass.data["mspa_auth"][self._creds_key]
        try:
            async with auth_state["lock"]:
                token = self.get_former_token() or await self._do_authenticate()
                devices = await self._wifi_recovery_request(self._session.get, "/api/enduser/devices/", token)
                if not isinstance(devices.get("list"), list):
                    token = await self._do_authenticate()
                    devices = await self._wifi_recovery_request(self._session.get, "/api/enduser/devices/", token)
                matches = [
                    device for device in devices.get("list", [])
                    if str(device.get("device_id")) == str(self.device_id)
                ]
                if len(matches) != 1 or str(matches[0].get("binding_role")) != "1":
                    raise WifiRecoveryError("Wi-Fi recovery requires the spa owner's MSpa account.")

                owner_device = matches[0]
                mac = owner_device.get("mac") or ""
                product_id = owner_device.get("product_id")
                normalize_mac = lambda value: re.sub(r"[:-]", "", str(value)).lower()
                address = normalize_mac(mac)
                if (
                    not re.fullmatch(r"[0-9a-f]{12}", address)
                    or address != normalize_mac(self.mac_address)
                    or not product_id
                    or str(product_id) != str(self.product_id)
                ):
                    raise WifiRecoveryError("MSpa could not verify the identity of the paired spa.")

                ticket = await self._wifi_recovery_request(
                    self._session.post, "/api/device/bind/code", token,
                    json={"mac": mac, "product_id": product_id},
                )
                if (
                    normalize_mac(ticket.get("mac")) != address
                    or str(ticket.get("product_id")) != str(product_id)
                ):
                    raise WifiRecoveryError("MSpa returned an activation code for a different device.")

                activation_url = urlsplit(ticket.get("activation_url") or "")
                if activation_url.scheme != "https" or not activation_url.hostname:
                    raise WifiRecoveryError("MSpa returned an invalid activation URL.")
                return wifi_settings_payload(
                    ssid, password, activation_url.geturl(), ticket.get("bind_code"), token
                )
        except WifiRecoveryError:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError, TypeError):
            raise WifiRecoveryError(
                "The MSpa cloud could not provide a usable Wi-Fi activation code."
            ) from None

    async def _wifi_recovery_request(self, request, path, token, **kwargs):
        await self._throttle.acquire()
        response = await self.hass.async_add_executor_job(
            functools.partial(
                request, self.base_url + path, headers=self._build_headers(token),
                timeout=(6, 10), allow_redirects=False, **kwargs,
            )
        )
        if response.status_code in (401, 403) and path == "/api/enduser/devices/":
            return {}
        response.raise_for_status()
        data = response.json().get("data")
        return data if isinstance(data, dict) else {}

    async def async_shutdown(self):
        await self._connection.async_set_bluetooth(None)
        if self._bluetooth is not None:
            await self._bluetooth.async_shutdown()

    async def _do_async_init(self):
        if self.is_demo:
            # Demo mode — populate coordinator from the matching fake device record.
            device = next(
                (d for d in _DEMO_DEVICES if d["device_id"] == self._target_device_id),
                _DEMO_DEVICES[0],
            )
            self._adopt_device(device)
            _LOGGER.info("DEMO MODE: initialised demo device '%s'", self.device_alias)
            return

        _LOGGER.debug("DIAGNOSTIC: Starting MSpaApiClient initialization")
        device_list = await self.get_device_list()
        _LOGGER.debug("DIAGNOSTIC: device_list result: %s", device_list)

        if not device_list:
            _LOGGER.error("DIAGNOSTIC: device_list is None or empty!")
            _LOGGER.error("No devices found. Please check your credentials and network connection.")
            raise RuntimeError("MSpaApiClient initialization failed: No devices found.")

        if not isinstance(device_list, dict):
            _LOGGER.error("DIAGNOSTIC: device_list is not a dict! Type: %s, Value: %s", type(device_list), device_list)
            raise RuntimeError("MSpaApiClient initialization failed: Unexpected device_list format.")

        if "list" not in device_list:
            _LOGGER.error("DIAGNOSTIC: 'list' key not found in device_list! Keys: %s", device_list.keys())
            raise RuntimeError("MSpaApiClient initialization failed: No 'list' in device_list.")

        devices = device_list["list"]

        if not devices or len(devices) == 0:
            _LOGGER.error("DIAGNOSTIC: Device list is empty! Full device_list: %s", device_list)
            raise RuntimeError("MSpaApiClient initialization failed: Device list is empty.")

        # Select device: use stored target device_id if available, otherwise fall back to first
        if self._target_device_id:
            device = next(
                (d for d in devices if d.get("device_id") == self._target_device_id),
                None,
            )
            if device is None:
                if self._target_device_id != LEGACY_DEVICE_ID:
                    raise RuntimeError("The configured spa is missing from the account's device list")
                device = devices[0]
            else:
                _LOGGER.debug("DIAGNOSTIC: Found target device_id '%s' in device list", self._target_device_id)
        else:
            device = devices[0]

        _LOGGER.debug("DIAGNOSTIC: Found %d device(s). Selected device: %s", len(devices), device)
        self._cloud_device = device
        self._adopt_device(device)

        # The Mesh profile may need the UUID from the extended device details.
        self.coordinator.device_detail = await self.get_device_detail()

    @staticmethod
    def generate_nonce(length=32):
        return ''.join(random.choices(string.ascii_letters + string.digits, k=length))

    @staticmethod
    def current_ts():
        return str(int(time.time()))

    def build_signature(self, nonce, ts):
        raw = self.app_id + "," + self.app_secret + "," + nonce + "," + ts
        return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()

    def get_former_token(self):
        return self.hass.data.get("mspa_auth", {}).get(self._creds_key, {}).get("token") or ""

    def set_token_in_hass(self, token):
        self.hass.data.setdefault("mspa_auth", {}).setdefault(
            self._creds_key, {"token": None, "lock": asyncio.Lock()}
        )["token"] = token

    def _build_headers(self, auth_token=None):
        """Build standard API request headers."""
        nonce = self.generate_nonce()
        ts = self.current_ts()
        sign = self.build_signature(nonce, ts)
        authorization = f"token {auth_token}" if auth_token else "token"
        return {
            "push_type": "Android",
            "authorization": authorization,
            "appid": self.app_id,
            "nonce": nonce,
            "ts": ts,
            "lan_code": "de",
            "sign": sign,
            "content-type": "application/json; charset=UTF-8",
            "accept-encoding": "gzip",
            "user-agent": "okhttp/4.9.0"
        }

    def _obfuscate_email(self):
        """Return an obfuscated version of the account email for logging."""
        if not self.account_email:
            return "***"
        parts = self.account_email.split("@")
        if len(parts) == 2 and parts[0]:
            return f"{parts[0][:3]}***@{parts[1]}"
        return "***"

    async def authenticate(self):
        auth_state = self.hass.data["mspa_auth"][self._creds_key]
        lock = auth_state["lock"]
        token_before_wait = auth_state.get("token")

        async with lock:
            # If another coordinator authenticated while we were waiting for the lock,
            # reuse their fresh token instead of logging in again (which would invalidate it).
            if auth_state.get("token") and auth_state["token"] != token_before_wait:
                _LOGGER.debug(
                    "DIAGNOSTIC: Token refreshed by another coordinator while waiting — reusing it"
                )
                return auth_state["token"]

            return await self._do_authenticate()

    async def _do_authenticate(self):
        headers = self._build_headers()
        payload = {
            "account": self.account_email,
            "app_id": self.app_id,
            "password": self.password,
            "brand": "",
            "registration_id": "",
            "push_type": "android",
            "lan_code": "EN",
            "country": ""  # Country is not required for authentication
        }
        token_request_url = f"{self.base_url}/api/enduser/get_token/"

        await self._throttle.acquire()
        _LOGGER.debug("DIAGNOSTIC: Attempting authentication to %s", token_request_url)
        obfuscated_email = self._obfuscate_email()
        _LOGGER.debug("DIAGNOSTIC: Account email: %s", obfuscated_email)

        try:
            response = await self.hass.async_add_executor_job(
                functools.partial(self._session.post, token_request_url, headers=headers, json=payload, timeout=_HTTP_TIMEOUT)
            )
            _LOGGER.debug("DIAGNOSTIC: Authentication HTTP status code: %s", response.status_code)

            response_json = response.json()

            token = response_json.get("data", {}).get("token")
            if token is not None:
                _LOGGER.debug("DIAGNOSTIC: Token successfully received (length: %d)", len(token))
                self.set_token_in_hass(token)
                return token
            else:
                # Check for specific error codes
                error_code = response_json.get("code")
                error_message = response_json.get("message", "")

                if error_code == 16019 or "password" in error_message.lower():
                    _LOGGER.error("DIAGNOSTIC: Password authentication failed!")
                    _LOGGER.error("DIAGNOSTIC: API error code: %s, message: %s", error_code, error_message)
                    _LOGGER.error("DIAGNOSTIC: Please verify:")
                    _LOGGER.error("DIAGNOSTIC:   1. You are using the SAME password you use in the MSpa mobile app")
                    _LOGGER.error("DIAGNOSTIC:   2. Your password does not contain special characters that might cause encoding issues")
                    _LOGGER.error("DIAGNOSTIC:   3. Try resetting your password in the MSpa app and using a simple password (letters and numbers only)")
                    raise RuntimeError(f"Authentication failed: {error_message}. Please check your password in the MSpa mobile app.")

                _LOGGER.error("DIAGNOSTIC: No token in authentication response (code=%s)", error_code)
                raise RuntimeError(
                    f"Authentication failed: no token in response (code={error_code}, message={error_message})"
                )
        except requests.exceptions.Timeout:
            _LOGGER.error("DIAGNOSTIC: Authentication request timed out after 30 seconds")
            raise
        except requests.exceptions.ConnectionError as e:
            _LOGGER.error("DIAGNOSTIC: Connection error during authentication: %s", str(e))
            raise
        except Exception as e:
            _LOGGER.error("DIAGNOSTIC: Unexpected error during authentication: %s", str(e), exc_info=True)
            raise

    async def send_device_command(self, desired_dict, retry=False):
        if self.is_demo:
            _LOGGER.info("DEMO MODE: ignoring command %s", desired_dict)
            # Apply the desired state directly to the shared demo status so that
            # the next poll reflects the "change" (makes UI interactions feel real).
            _DEMO_STATUS.update(desired_dict)
            await self.coordinator.async_request_refresh()
            return {"message": "SUCCESS"}

        _LOGGER.debug("send_device_command: %s, retry %s", desired_dict, retry)
        if retry:
            return await self._send_wifi_command(desired_dict, retry=True)
        return await self._connection.async_command(desired_dict)

    async def _send_wifi_command(self, desired_dict, retry=False):
        auth_state = self.hass.data["mspa_auth"][self._creds_key]
        async with auth_state["api_lock"]:
            return await self._send_device_command_locked(desired_dict, retry)

    async def _send_device_command_locked(self, desired_dict, retry=False):
        """Inner implementation — called only while the api_lock is held."""
        token = self.get_former_token()
        headers = self._build_headers(token)
        payload = {
            "device_id": self.device_id,
            "product_id": self.product_id,
            "desired": json.dumps({"state": {"desired": desired_dict}})
        }

        url = f"{self.base_url}/api/device/command"
        _LOGGER.debug("send_device_command: %s, url: %s", desired_dict, url)
        timeout = _WIFI_FALLBACK_TIMEOUT if self._bluetooth_enabled else _HTTP_TIMEOUT
        await self._throttle.acquire()
        response = await self.hass.async_add_executor_job(
            functools.partial(self._session.post, url, headers=headers,
                              json=payload, timeout=timeout)
        )
        if response.status_code >= 500:
            response.raise_for_status()
        response = response.json()
        message = str(response.get("message", "")).lower()
        if "offline" in message or "not online" in message:
            return response
        if response.get("message") != "SUCCESS" and not retry:
            await self.authenticate()
            return await self._send_device_command_locked(desired_dict, True)

        # Turning off the filter must also turn off the heater.
        # Call the inner method directly — we already hold api_lock and calling
        # set_heater_state() → send_device_command() would deadlock trying to
        # re-acquire the non-reentrant asyncio.Lock.
        if response.get("message") == "SUCCESS" and desired_dict.get("filter_state") == 0:
            await self._send_device_command_locked({"heater_state": 0})

        # Do NOT call coordinator.async_request_refresh() here.
        # The coordinator command methods (_set_feature_state, set_temperature, etc.)
        # call _enable_rapid_polling() first and then async_request_refresh().
        # Calling it here (while api_lock is still held) fires a poll *before*
        # _pending_changes is populated, so that first poll runs blind and cannot
        # confirm the change.  The coordinator-level refresh is the only one needed.

        return response



    async def set_heater_state(self, state: int, filter_state: int | None = None):
        return await self.send_device_command(
            _desired(heater_state=state, filter_state=filter_state))

    async def set_bubble_state(self, state: int, level: int | None = None):
        return await self.send_device_command(
            _desired(bubble_state=state, bubble_level=level))

    async def set_bubble_level(self, level: int):
        return await self.send_device_command({"bubble_level": level})

    async def set_jet_state(self, state: int):
        return await self.send_device_command({"jet_state": state})

    async def set_filter_state(self, state: int):
        return await self.send_device_command({"filter_state": state})

    async def set_ozone_state(self, state: int):
        return await self.send_device_command({"ozone_state": state})

    async def set_uvc_state(self, state: int, filter_state: int | None = None):
        return await self.send_device_command(
            _desired(uvc_state=state, filter_state=filter_state))

    async def set_temperature_setting(self, temp: int):
        return await self.send_device_command({"temperature_setting": temp*2})

    async def set_temperature_unit(self, unit: int):
        """Set temperature unit (0=Celsius, 1=Fahrenheit)."""
        return await self.send_device_command({"temperature_unit": unit})

    async def get_hot_tub_status(self, retry=False):
        if self.is_demo:
            import copy
            status = copy.copy(_DEMO_STATUS)
            # Drift the water temperature a tiny bit each poll to look alive
            stored = self.coordinator._last_data.get("water_temperature")
            if stored is not None:
                # _last_data already has the halved value; work in raw units
                raw = int(stored * 2)
                target = int(status["temperature_setting"])
                raw = raw + 1 if raw < target else raw - 1 if raw > target else raw
                status["water_temperature"] = raw
            _LOGGER.debug("DEMO MODE: returning mock status")
            return status

        if retry:
            return await self._get_wifi_status(retry=True)
        return await self._connection.async_read()

    async def _get_wifi_status(self, retry=False):
        headers = self._build_headers(self.get_former_token())
        payload = {
            "device_id": self.device_id,
            "product_id": self.product_id
        }
        url = f"{self.base_url}/api/device/thing_shadow/"
        timeout = _WIFI_FALLBACK_TIMEOUT if self._bluetooth_enabled else _HTTP_TIMEOUT
        await self._throttle.acquire()
        response = await self.hass.async_add_executor_job(
            functools.partial(self._session.post, url, headers=headers,
                              json=payload, timeout=timeout)
        )
        if response.status_code >= 500:
            response.raise_for_status()
        payload = response.json()
        data = payload.get("data")
        if not isinstance(data, dict) or not data:
            message = str(payload.get("message", "")).lower()
            if "offline" in message or "not online" in message:
                return {"is_online": False}
            if not retry:
                await self.authenticate()
                return await self._get_wifi_status(True)
            raise SpaConnectionError("MSpa cloud did not return a device status")
        if self._uses_bluetooth and self._bluetooth.profile is None:
            await self._refresh_bluetooth_profile()
        _LOGGER.debug("get_hot_tub_status %s", data)
        return data

    async def get_device_detail(self, retry=False):
        """Fetch extended device detail from /api/device/detail/ (called once on init)."""
        if self.is_demo:
            return {
                "product_image": "",
                "product_sub_image": "",
                "detail_image": "",
                "device_uuid": "demo-uuid-0000",
                "warning": "00",
                "warning_updated_at": 0,
                "country": "NO",
                "service_region": "eu-central-1",
            }
        headers = self._build_headers(self.get_former_token())
        url = f"{self.base_url}/api/device/detail/"
        params = {"device_id": self.device_id}
        try:
            await self._throttle.acquire()
            response = await self.hass.async_add_executor_job(
                functools.partial(self._session.get, url, headers=headers, params=params, timeout=_HTTP_TIMEOUT)
            )
            response_json = response.json()
            data = response_json.get("data")
            if not data and not retry:
                await self.authenticate()
                return await self.get_device_detail(True)
            _LOGGER.debug("get_device_detail: %s", data)
            return data or {}
        except Exception as e:
            _LOGGER.warning("get_device_detail failed (non-critical): %s", e)
            return {}

    async def get_device_list(self, retry=False):
        headers = self._build_headers(self.get_former_token())
        url = f"{self.base_url}/api/enduser/devices/"

        _LOGGER.debug("DIAGNOSTIC: Attempting to get device list from %s (retry=%s)", url, retry)
        _LOGGER.debug("DIAGNOSTIC: Using token (first 20 chars): %s...", self.get_former_token()[:20] if self.get_former_token() else "None")

        try:
            await self._throttle.acquire()
            response = await self.hass.async_add_executor_job(
                functools.partial(self._session.get, url, headers=headers, timeout=_HTTP_TIMEOUT)
            )
            _LOGGER.debug("DIAGNOSTIC: Device list HTTP status code: %s", response.status_code)
            _LOGGER.debug("DIAGNOSTIC: Device list raw response: %s", response.text)

            response_json = response.json()
            _LOGGER.debug("DIAGNOSTIC: Device list parsed response: %s", response_json)

            code = response_json.get("code")
            data = response_json.get("data", {})
            has_list = isinstance(data, dict) and "list" in data

            if code == 11000 and not retry:
                # Rate-limited — wait and retry once
                _LOGGER.warning(
                    "DIAGNOSTIC: Device list rate-limited (code 11000). Waiting 2s before retry..."
                )
                await asyncio.sleep(2)
                return await self.get_device_list(True)

            if not has_list and not retry:
                _LOGGER.warning("DIAGNOSTIC: No device list in response (code=%s), re-authenticating...", code)
                await self.authenticate()
                return await self.get_device_list(True)

            if not has_list:
                _LOGGER.error("DIAGNOSTIC: No device list after retry. Response: %s", response_json)
                return data

            device_count = len(data["list"])
            _LOGGER.debug("DIAGNOSTIC: Device list returned successfully. Number of devices: %d", device_count)

            if device_count == 0:
                _LOGGER.error("DIAGNOSTIC: Device list is empty! Full data structure: %s", data)
            else:
                _LOGGER.debug("DIAGNOSTIC: First device info: %s", data.get("list", [])[0] if data.get("list") else "No list key")

            return data
        except requests.exceptions.Timeout:
            _LOGGER.error("DIAGNOSTIC: Device list request timed out after 30 seconds")
            raise
        except requests.exceptions.ConnectionError as e:
            _LOGGER.error("DIAGNOSTIC: Connection error getting device list: %s", str(e))
            raise
        except Exception as e:
            _LOGGER.error("DIAGNOSTIC: Unexpected error getting device list: %s", str(e), exc_info=True)
            raise
