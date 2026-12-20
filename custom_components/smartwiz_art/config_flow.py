"""Config flow: register the frame, optionally connect Immich."""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
try:  # Home Assistant 2025.1+
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # older cores
    from homeassistant.components.dhcp import DhcpServiceInfo
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

from . import ble
from .paths import key_path_allowed
from .blufi import BlufiConnectionError, BlufiError
from .api import (
    SmartWizArtClient,
    SmartWizArtConnectionError,
    SmartWizArtError,
    generate_keypair,
)
from .const import (
    CONF_BLE_ADDRESS,
    CONF_DEVICE_ID,
    CONF_EPD_PUBLIC_KEY,
    CONF_HOST,
    CONF_IMMICH_API_KEY,
    CONF_IMMICH_URL,
    CONF_IMMICH_VERIFY_SSL,
    CONF_PANEL,
    CONF_BATTERY_SAVER,
    CONF_NOTIFY_PENDING,
    CONF_POLL_INTERVAL,
    CONF_PRIVATE_KEY,
    CONF_ROTATE,
    CONF_USER_NAME,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_USER_NAME,
    DOMAIN,
    PANEL_10,
    PANEL_73,
    PANELS,
)
from .immich import ImmichAuthError, ImmichClient, ImmichError

_LOGGER = logging.getLogger(__name__)

_HOSTNAME_ID = re.compile(r"smartwiz-art-([0-9a-f]{32})", re.I)

PANEL_SELECT = SelectSelector(
    SelectSelectorConfig(
        options=[
            {"value": PANEL_73, "label": PANELS[PANEL_73].name},
            {"value": PANEL_10, "label": PANELS[PANEL_10].name},
        ],
        mode=SelectSelectorMode.DROPDOWN,
    )
)
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
URL = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))


def _guess_panel(model: str | None) -> str | None:
    """SA073-... is the 7.3 inch model; anything else we leave to the user."""
    if model and "073" in model:
        return PANEL_73
    return None


class SmartWizArtConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._host: str = ""
        self._panel: str = PANEL_73
        self._data: dict[str, Any] = {}
        self._title = "SMARTWIZ+ art"
        self._ble_address: str | None = None
        self._ble_name: str = ""
        self._ble_error: str = ""
        self._ssids: list[str] = []

    # ----------------------------------------------------------- discovery

    async def async_step_zeroconf(self, info: ZeroconfServiceInfo) -> ConfigFlowResult:
        return await self._discovered(info.host, info.hostname or info.name)

    async def async_step_dhcp(self, info: DhcpServiceInfo) -> ConfigFlowResult:
        return await self._discovered(info.ip, info.hostname)

    async def _discovered(self, host: str, name: str) -> ConfigFlowResult:
        if match := _HOSTNAME_ID.search(name or ""):
            await self.async_set_unique_id(match.group(1).lower())
            self._abort_if_unique_id_configured(updates={CONF_HOST: host})
        self._host = host
        self.context["title_placeholders"] = {"name": f"SMARTWIZ+ art ({host})"}
        return await self.async_step_manual()

    # ------------------------------------------------------------ bluetooth

    async def async_step_bluetooth(self, info) -> ConfigFlowResult:
        """A frame in pairing mode was seen by HA's Bluetooth stack."""
        for entry in self._async_current_entries(include_ignore=False):
            if entry.options.get(CONF_BLE_ADDRESS) == info.address:
                return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(info.address)
        self._abort_if_unique_id_configured()
        self._ble_address = info.address
        self._ble_name = info.name or info.address
        self.context["title_placeholders"] = {"name": self._ble_name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_ble_wifi()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._ble_name},
            data_schema=vol.Schema({}),
        )

    async def async_step_bluetooth_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        frames = ble.discovered_frames(self.hass)
        if user_input is not None:
            self._ble_address = user_input[CONF_BLE_ADDRESS]
            self._ble_name = frames.get(self._ble_address, self._ble_address)
            return await self.async_step_ble_wifi()
        if not frames:
            return self.async_abort(reason="no_ble_devices")
        return self.async_show_form(
            step_id="bluetooth_pick",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BLE_ADDRESS): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                {"value": addr, "label": f"{name} ({addr})"}
                                for addr, name in frames.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_ble_wifi(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the Wi-Fi network and push it to the frame over BLUFI."""
        errors: dict[str, str] = {}
        assert self._ble_address
        if user_input is not None:
            try:
                info = await ble.async_provision(
                    self.hass, self._ble_address, user_input["ssid"].strip(),
                    user_input.get("password", ""),
                )
            except BlufiConnectionError as err:
                _LOGGER.warning("Bluetooth connection failed: %s", err)
                self._ble_error = str(err)
                errors["base"] = "ble_connect"
            except BlufiError as err:
                _LOGGER.warning("Bluetooth provisioning failed: %s", err)
                errors["base"] = "ble_failed"
            else:
                ip = info.get("ipv4_addr")
                if not ip or ip == "0.0.0.0":
                    errors["base"] = "no_ip"
                else:
                    self._host = ip
                    self._panel = _guess_panel(info.get("model")) or self._panel
                    if device_id := info.get("device_id"):
                        await self.async_set_unique_id(device_id)
                        self._abort_if_unique_id_configured(updates={CONF_HOST: ip})
                    return self.async_show_form(
                        step_id="register", errors={}, data_schema=vol.Schema({}),
                        description_placeholders={"provisioned": f"Joined {user_input['ssid']} as {ip}. "},
                    )
        if not self._ssids:
            try:
                self._ssids = await ble.async_scan_wifi(self.hass, self._ble_address)
            except BlufiConnectionError as err:
                _LOGGER.warning("Bluetooth connection failed: %s", err)
                self._ble_error = str(err)
                errors["base"] = "ble_connect"
            except BlufiError as err:
                _LOGGER.warning("Wi-Fi scan over Bluetooth failed: %s", err)
        return self.async_show_form(
            step_id="ble_wifi",
            errors=errors,
            description_placeholders={"detail": self._ble_error},
            data_schema=vol.Schema(
                {
                    vol.Required("ssid"): SelectSelector(
                        SelectSelectorConfig(
                            options=self._ssids, custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional("password", default=""): PASSWORD,
                }
            ),
        )

    # ---------------------------------------------------------------- user

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="user", menu_options=["bluetooth_pick", "matter", "manual"]
        )

    async def async_step_matter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Frame already commissioned with Matter: it is on Wi-Fi, so find its IP and use HTTP."""
        found = ""
        if user_input is not None:
            return await self.async_step_manual(user_input)
        from homeassistant.helpers import device_registry as dr

        registry = dr.async_get(self.hass)
        serial = ""
        for dev in registry.devices.values():
            if not any(i[0] == "matter" for i in dev.identifiers):
                continue
            blob = f"{dev.name} {dev.name_by_user} {dev.model} {dev.manufacturer}"
            if re.search(r"smartwiz", blob, re.I):
                found = dev.name_by_user or dev.name or "SMARTWIZ+ art"
                serial = dev.serial_number or ""
                break
        if serial and not self._host:
            try:
                infos = await asyncio.wait_for(
                    self.hass.loop.getaddrinfo(
                        f"smartwiz-art-{serial.lower()}.local", 80, family=socket.AF_INET
                    ),
                    timeout=4,
                )
                self._host = infos[0][4][0]
            except (OSError, asyncio.TimeoutError, IndexError):
                pass
        return self.async_show_form(
            step_id="matter",
            description_placeholders={
                "found": f"Matter device found in Home Assistant: {found}. " if found else "",
                "ip": f"Found its address: {self._host}. " if self._host else "Could not look up its IP automatically - check your router. ",
            },
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PANEL, default=self._panel): PANEL_SELECT,
                }
            ),
        )

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._panel = user_input[CONF_PANEL]
            return self.async_show_menu(
                step_id="keys", menu_options=["register", "import_keys"]
            )
        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PANEL, default=self._panel): PANEL_SELECT,
                }
            ),
        )

    async def async_step_keys(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="keys", menu_options=["register", "import_keys"]
        )

    # ------------------------------------------------------ register (new)

    async def async_step_register(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            private, _public = await self.hass.async_add_executor_job(generate_keypair)
            try:
                client = SmartWizArtClient(session, self._host, private)
                epd_public = await client.register()
                status = await client.get_status()
            except SmartWizArtConnectionError:
                errors["base"] = "cannot_connect"
            except SmartWizArtError as err:
                _LOGGER.warning("Registration refused: %s", err)
                errors["base"] = "register_failed"
            else:
                return await self._store_keys(private, epd_public, status)

        return self.async_show_form(
            step_id="register",
            errors=errors,
            data_schema=vol.Schema({}),
            description_placeholders={"provisioned": ""},
        )

    # ------------------------------------------------------- import keys

    async def async_step_import_keys(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            private_path = user_input["private_key_path"]
            epd_path = user_input["epd_public_key_path"]
            if not all(key_path_allowed(self.hass, p) for p in (private_path, epd_path)):
                errors["base"] = "path_not_allowed"
            else:
                try:
                    private, epd_public = await self.hass.async_add_executor_job(
                        lambda: (
                            Path(private_path).read_bytes(),
                            Path(epd_path).read_bytes(),
                        )
                    )
                    client = SmartWizArtClient(
                        async_get_clientsession(self.hass), self._host, private, epd_public
                    )
                    status = await client.get_status()
                except (OSError, ValueError):
                    errors["base"] = "bad_key_files"
                except SmartWizArtConnectionError:
                    errors["base"] = "cannot_connect"
                except SmartWizArtError:
                    errors["base"] = "keys_rejected"
                else:
                    return await self._store_keys(private, epd_public, status)

        return self.async_show_form(
            step_id="import_keys",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("private_key_path", default="/config/app_private.der"): str,
                    vol.Required(
                        "epd_public_key_path", default="/config/epd_public_key.der"
                    ): str,
                }
            ),
        )

    async def _store_keys(
        self, private: bytes, epd_public: bytes, status: dict[str, Any]
    ) -> ConfigFlowResult:
        device_id = status["device_id"]
        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
        panel = _guess_panel(status.get("model")) or self._panel
        self._title = status.get("device_name") or f"SMARTWIZ+ art {self._host}"
        self._data = {
            CONF_HOST: self._host,
            CONF_PANEL: panel,
            CONF_DEVICE_ID: device_id,
            CONF_PRIVATE_KEY: base64.b64encode(private).decode(),
            CONF_EPD_PUBLIC_KEY: base64.b64encode(epd_public).decode(),
        }
        return await self.async_step_immich()

    # -------------------------------------------------------------- Immich

    async def async_step_immich(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = (user_input.get(CONF_IMMICH_URL) or "").strip()
            key = (user_input.get(CONF_IMMICH_API_KEY) or "").strip()
            if not url and not key:
                return self.async_create_entry(
                    title=self._title, data=self._data, options=self._base_options()
                )
            errors = await _validate_immich(
                self.hass, url, key, user_input.get(CONF_IMMICH_VERIFY_SSL, True)
            )
            if not errors:
                return self.async_create_entry(
                    title=self._title,
                    data=self._data,
                    options={
                        **self._base_options(),
                        CONF_IMMICH_URL: url,
                        CONF_IMMICH_API_KEY: key,
                        CONF_IMMICH_VERIFY_SSL: user_input.get(CONF_IMMICH_VERIFY_SSL, True),
                    },
                )

        return self.async_show_form(
            step_id="immich",
            errors=errors,
            data_schema=_immich_schema(user_input or {}),
        )

    def _base_options(self) -> dict[str, Any]:
        return {CONF_BLE_ADDRESS: self._ble_address} if self._ble_address else {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SmartWizArtOptionsFlow()


def _immich_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_IMMICH_URL, description={"suggested_value": defaults.get(CONF_IMMICH_URL, "")}): URL,
            vol.Optional(CONF_IMMICH_API_KEY, description={"suggested_value": defaults.get(CONF_IMMICH_API_KEY, "")}): PASSWORD,
            vol.Optional(
                CONF_IMMICH_VERIFY_SSL, default=defaults.get(CONF_IMMICH_VERIFY_SSL, True)
            ): bool,
        }
    )


async def _validate_immich(hass, url: str, key: str, verify_ssl: bool) -> dict[str, str]:
    if not (url and key):
        return {"base": "immich_incomplete"}
    client = ImmichClient(async_get_clientsession(hass), url, key, verify_ssl)
    try:
        await client.validate()
    except ImmichAuthError:
        return {"base": "immich_auth"}
    except (ImmichError, asyncio.TimeoutError):
        return {"base": "immich_connect"}
    return {}


class SmartWizArtOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        opts = self.config_entry.options
        if user_input is not None:
            url = (user_input.get(CONF_IMMICH_URL) or "").strip()
            key = (user_input.get(CONF_IMMICH_API_KEY) or "").strip() or opts.get(
                CONF_IMMICH_API_KEY, ""
            )
            verify = user_input.get(CONF_IMMICH_VERIFY_SSL, True)
            if url:
                errors = await _validate_immich(self.hass, url, key, verify)
            else:
                key = ""
            if not errors:
                return self.async_create_entry(
                    data={
                        CONF_BATTERY_SAVER: bool(user_input[CONF_BATTERY_SAVER]),
                        CONF_NOTIFY_PENDING: bool(user_input[CONF_NOTIFY_PENDING]),
                        CONF_POLL_INTERVAL: int(user_input[CONF_POLL_INTERVAL]),
                        CONF_ROTATE: int(user_input[CONF_ROTATE]),
                        CONF_USER_NAME: user_input[CONF_USER_NAME],
                        CONF_BLE_ADDRESS: (user_input.get(CONF_BLE_ADDRESS) or "").strip(),
                        CONF_IMMICH_URL: url,
                        CONF_IMMICH_API_KEY: key,
                        CONF_IMMICH_VERIFY_SSL: verify,
                    }
                )

        d = user_input or opts
        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BATTERY_SAVER, default=d.get(CONF_BATTERY_SAVER, True)
                    ): bool,
                    vol.Required(
                        CONF_NOTIFY_PENDING, default=d.get(CONF_NOTIFY_PENDING, True)
                    ): bool,
                    vol.Required(
                        CONF_POLL_INTERVAL,
                        default=d.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=30, max=3600, step=30, unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(CONF_ROTATE, default=str(d.get(CONF_ROTATE, 0))): SelectSelector(
                        SelectSelectorConfig(
                            options=["0", "90", "180", "270"], mode=SelectSelectorMode.DROPDOWN
                        )
                    ),
                    vol.Required(
                        CONF_USER_NAME, default=d.get(CONF_USER_NAME, DEFAULT_USER_NAME)
                    ): str,
                    vol.Optional(
                        CONF_BLE_ADDRESS,
                        description={"suggested_value": d.get(CONF_BLE_ADDRESS, "")},
                    ): str,
                    vol.Optional(
                        CONF_IMMICH_URL,
                        description={"suggested_value": d.get(CONF_IMMICH_URL, "")},
                    ): URL,
                    vol.Optional(CONF_IMMICH_API_KEY): PASSWORD,
                    vol.Optional(
                        CONF_IMMICH_VERIFY_SSL, default=d.get(CONF_IMMICH_VERIFY_SSL, True)
                    ): bool,
                }
            ),
        )
