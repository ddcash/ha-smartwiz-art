"""End-to-end tests inside a real Home Assistant core (pytest-homeassistant-custom-component).

Run with a venv that has that package:  python -m pytest tests/test_integration.py
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fake_blufi import FakeBlufiDevice
from fakes import DEVICE_ID, FakeFrame, FakeImmich, serve
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: F401

from custom_components.smartwiz_art.const import DOMAIN

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations, socket_enabled, mock_bluetooth):
    yield


@pytest.fixture
async def servers():
    frame = FakeFrame()
    app = web.Application()
    app.router.add_post("/api/control/request", frame.handle)
    frame_runner, frame.host = await serve(app)
    immich = FakeImmich()
    immich_runner, immich.host = await serve(immich.app())
    yield frame, immich
    await frame_runner.cleanup()
    await immich_runner.cleanup()


async def _setup(hass, frame, immich):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert r["type"] is FlowResultType.MENU and r["step_id"] == "user"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "manual"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "manual"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": frame.host, "panel": "7.3"}
    )
    assert r["type"] is FlowResultType.MENU
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "register"})
    assert r["step_id"] == "register"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "immich", r
    # wrong key first
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"immich_url": f"http://{immich.host}", "immich_api_key": "bad", "immich_verify_ssl": True},
    )
    assert r["errors"] == {"base": "immich_auth"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"immich_url": f"http://{immich.host}", "immich_api_key": "good-key", "immich_verify_ssl": True},
    )
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    return r["result"]


async def test_full_flow_and_album_slideshow(hass, servers):
    frame, immich = servers
    entry = await _setup(hass, frame, immich)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == DEVICE_ID
    assert entry.title == "Art Frame"

    album = hass.states.get("select.art_frame_immich_album")
    assert album is not None
    assert album.attributes["options"] == ["None", "Empty", "Holiday"]
    # Battery saver is on by default: nothing polled the frame yet.
    assert hass.states.get("sensor.art_frame_battery").state == "unknown"
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_refresh_status"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.art_frame_battery").state == "90"
    assert hass.states.get("binary_sensor.art_frame_charging").state == "on"

    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_immich_album", "option": "Holiday"}, blocking=True,
    )
    assert hass.states.get("sensor.art_frame_album_photos").state == "2"  # video skipped

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_next_photo"}, blocking=True
    )
    assert len(frame.received_images) == 1
    assert len(frame.received_images[0]["image"]) == 192000
    assert frame.displayed[-1]["user_comment"].startswith("immich:")
    assert hass.states.get("sensor.art_frame_now_showing").state in ("beach.jpg", "forest.jpg")
    img = hass.states.get("image.art_frame_preview")
    assert img is not None

    # slideshow switch + interval
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.art_frame_album_slideshow"}, blocking=True
    )
    assert hass.states.get("sensor.art_frame_next_photo_change").state != "unknown"
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": "number.art_frame_slideshow_interval", "value": 30}, blocking=True,
    )
    assert float(hass.states.get("number.art_frame_slideshow_interval").state) == 30

    # services
    await hass.services.async_call(
        DOMAIN, "display_text", {"title": "Hello", "message": "Dinner at 6"}, blocking=True
    )
    assert len(frame.received_images) == 2
    await hass.services.async_call(
        DOMAIN, "display_image", {"url": f"http://{immich.host}/img.jpg", "fit": "contain"},
        blocking=True,
    )
    assert len(frame.received_images) == 3
    await hass.services.async_call(
        DOMAIN, "immich_upload",
        {"url": f"http://{immich.host}/img.jpg", "album": "Holiday", "filename": "snap.jpg"},
        blocking=True,
    )
    assert immich.uploads and "up1" in immich.album_members["alb1"]
    await hass.services.async_call(
        DOMAIN, "set_device_config", {"device_name": "Hall"}, blocking=True
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_import_keys_flow_and_unreachable(hass, servers, tmp_path):
    frame, immich = servers
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    from custom_components.smartwiz_art.api import generate_keypair
    from cryptography.hazmat.primitives import serialization

    priv, pub = generate_keypair()
    # pre-register this app key with the fake frame
    import base64, aiohttp
    from custom_components.smartwiz_art.api import SmartWizArtClient
    async with aiohttp.ClientSession() as s:
        epd_pub = await SmartWizArtClient(s, frame.host, priv).register()
    (tmp_path / "p.der").write_bytes(priv)
    (tmp_path / "e.der").write_bytes(epd_pub)

    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "manual"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"host": frame.host, "panel": "10"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "import_keys"})
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"private_key_path": "/nonexistent/x.der", "epd_public_key_path": "/nonexistent/y.der"},
    )
    assert r["errors"] == {"base": "path_not_allowed"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {"private_key_path": str(tmp_path / "p.der"), "epd_public_key_path": str(tmp_path / "e.der")},
    )
    assert r["step_id"] == "immich"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})  # skip Immich
    assert r["type"] is FlowResultType.CREATE_ENTRY
    entry = r["result"]
    await hass.async_block_till_done()
    # 10" panel kept (fake model says SA073 => auto-corrected to 7.3)
    assert entry.data["panel"] == "7.3"
    # without Immich there are no album entities
    assert hass.states.get("select.art_frame_immich_album") is None
    assert hass.states.get("select.art_frame_fit_mode") is not None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_cannot_connect(hass):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "manual"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"host": "127.0.0.1:9", "panel": "7.3"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "register"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["errors"] == {"base": "cannot_connect"}


ADDR = "AA:BB:CC:DD:EE:FF"
NAME = "SMARTWizArt-1234567001"


@pytest.fixture
def ble_dev(servers):
    """Fake BLUFI peripheral reachable through patched HA Bluetooth."""
    frame, _immich = servers
    from bleak.backends.device import BLEDevice

    dev = FakeBlufiDevice("modern")  # forces the auto classic -> modern fallback
    dev.connect_ip = frame.host  # where the fake HTTP frame really lives

    class Client:
        mtu_size = 185

        async def start_notify(self, uuid, cb):
            dev.notify = lambda data: cb(None, bytearray(data))

        async def write_gatt_char(self, uuid, data, response=True):
            dev.write(bytes(data))

        async def disconnect(self):
            pass

    async def establish(*args, **kwargs):
        dev.reset()
        return Client()

    ble_device = BLEDevice(ADDR, NAME, {})
    with patch("custom_components.smartwiz_art.ble.establish_connection", establish), patch(
        "homeassistant.components.bluetooth.async_ble_device_from_address",
        return_value=ble_device,
    ), patch(
        "homeassistant.components.bluetooth.async_discovered_service_info",
        return_value=[MagicMock(address=ADDR, name=NAME)],
    ):
        # MagicMock(name=...) sets the mock's repr name, not .name
        yield dev


def _discovery():
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData
    from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

    dev = BLEDevice(ADDR, NAME, {})
    adv = AdvertisementData(NAME, {}, {}, [], -50, -127, ())
    return BluetoothServiceInfoBleak(
        name=NAME, address=ADDR, rssi=-50, manufacturer_data={}, service_data={},
        service_uuids=[], source="local", device=dev, advertisement=adv,
        connectable=True, time=0, tx_power=-127,
    )


async def test_bluetooth_discovery_provisions_wifi_then_registers(hass, servers, ble_dev):
    frame, immich = servers
    r = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "bluetooth"}, data=_discovery()
    )
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "bluetooth_confirm"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    # scanned over BLE (modern fallback worked) and now asks for network + password
    assert r["step_id"] == "ble_wifi", r
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"ssid": "Home", "password": "wrong"}
    )
    assert r["errors"] == {"base": "no_ip"} or r["errors"] == {"base": "ble_failed"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"ssid": "Home", "password": "hunter2"}
    )
    assert r["step_id"] == "register", r
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "immich"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    entry = r["result"]
    assert entry.options["ble_address"] == ADDR
    assert entry.data["host"] == frame.host
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.art_frame_bluetooth_in_range") is not None

    # services over Bluetooth
    info = await hass.services.async_call(
        DOMAIN, "ble_get_info", {}, blocking=True, return_response=True
    )
    assert info["device_id"] == DEVICE_ID
    scan = await hass.services.async_call(
        DOMAIN, "ble_scan_wifi", {"address": ADDR}, blocking=True, return_response=True
    )
    assert len(scan["ssids"]) == 30
    res = await hass.services.async_call(
        DOMAIN, "ble_set_wifi", {"ssid": "Home", "password": "hunter2"},
        blocking=True, return_response=True,
    )
    assert res["wifi_connected"] is True
    await hass.services.async_call(DOMAIN, "ble_disconnect_wifi", {}, blocking=True)
    assert ble_dev.ssid == b""
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_bluetooth_pick_without_devices_aborts(hass):
    with patch(
        "homeassistant.components.bluetooth.async_discovered_service_info", return_value=[]
    ):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {"next_step_id": "bluetooth_pick"}
        )
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "no_ble_devices"


async def test_matter_option_uses_http_setup(hass, servers):
    frame, _immich = servers
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert "matter" in r["menu_options"]
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "matter"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "matter"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"host": frame.host, "panel": "7.3"}
    )
    assert r["type"] is FlowResultType.MENU and r["step_id"] == "keys"


async def test_next_photo_never_repeats_current(hass, servers):
    frame, immich = servers
    await _setup(hass, frame, immich)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_immich_album", "option": "Holiday"}, blocking=True,
    )
    shown = []
    for _ in range(10):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.art_frame_next_photo"}, blocking=True
        )
        shown.append(frame.displayed[-1]["user_comment"])
    assert all(a != b for a, b in zip(shown, shown[1:])), shown


async def test_export_keys_writes_der_files(hass, servers, tmp_path):
    import base64
    import os

    frame, immich = servers
    entry = await _setup(hass, frame, immich)
    # like real HA: config dir is NOT in allowlist_external_dirs, but exporting inside it works
    hass.config.config_dir = str(tmp_path)
    assert not hass.config.is_allowed_path(str(tmp_path / "smartwiz_art_keys"))
    res = await hass.services.async_call(
        DOMAIN, "export_keys", {}, blocking=True, return_response=True
    )
    paths = next(iter(res.values()))
    with open(paths["private_key"], "rb") as fh:
        assert fh.read() == base64.b64decode(entry.data["private_key"])
    with open(paths["frame_public_key"], "rb") as fh:
        assert fh.read() == base64.b64decode(entry.data["epd_public_key"])
    assert os.path.basename(paths["private_key"]) == "app_private.der"


async def test_matter_image_upload_does_not_change_screen(hass, servers):
    frame, immich = servers
    await _setup(hass, frame, immich)
    shown = len(frame.displayed)
    await hass.services.async_call(
        DOMAIN, "set_matter_image",
        {"event": "message_off", "url": f"http://{immich.host}/img.jpg"}, blocking=True,
    )
    assert frame.upload_event_types[-1] == "matter_onoff_msg_off"
    assert len(frame.displayed) == shown  # stored only, no display_request
    await hass.services.async_call(
        DOMAIN, "set_device_config",
        {"matter_on_event": True, "matter_on_action": "display-image"}, blocking=True,
    )


async def test_asleep_frame_gets_photo_when_it_wakes(hass, servers):
    from datetime import timedelta

    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.smartwiz_art.api import SmartWizArtConnectionError

    frame, immich = servers
    entry = await _setup(hass, frame, immich)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_immich_album", "option": "Holiday"}, blocking=True,
    )
    manager = entry.runtime_data.manager
    real = manager.client.show_s6
    asleep = {"v": True}

    async def flaky(*args, **kwargs):
        if asleep["v"]:
            raise SmartWizArtConnectionError("timeout")
        return await real(*args, **kwargs)

    manager.client.show_s6 = flaky
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_next_photo"}, blocking=True
    )
    assert manager.waiting_for_wake
    assert hass.states.get("binary_sensor.art_frame_waiting_for_frame").state == "on"
    assert len(frame.displayed) == 0

    asleep["v"] = False  # the frame wakes up and answers
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    for _ in range(50):  # real sockets: give the HTTP round-trips a moment
        await hass.async_block_till_done()
        if frame.displayed:
            break
        await asyncio.sleep(0.1)
    assert len(frame.displayed) == 1
    assert not manager.waiting_for_wake
    # the wake probe's answer fed the sensors without another request
    assert hass.states.get("sensor.art_frame_battery").state == "90"


async def test_changing_fit_or_mount_reloads_current_image(hass, servers):
    frame, immich = servers
    await _setup(hass, frame, immich)
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_immich_album", "option": "Holiday"}, blocking=True,
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_next_photo"}, blocking=True
    )
    first = frame.displayed[-1]["user_comment"]

    async def settle(n):
        for _ in range(60):
            await hass.async_block_till_done()
            if len(frame.displayed) >= n:
                return
            await asyncio.sleep(0.1)

    # fit change -> same photo re-sent
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_fit_mode", "option": "contain"}, blocking=True,
    )
    await settle(2)
    assert len(frame.displayed) == 2 and frame.displayed[-1]["user_comment"] == first

    # mounting change -> re-sent again
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_frame_mounting", "option": "portrait_cw"}, blocking=True,
    )
    await settle(3)
    assert len(frame.displayed) == 3

    # auto reload off -> nothing sent; the button still reloads on demand
    await hass.services.async_call(
        "switch", "turn_off",
        {"entity_id": "switch.art_frame_reload_image_on_fit_mounting_change"}, blocking=True,
    )
    await hass.services.async_call(
        "select", "select_option",
        {"entity_id": "select.art_frame_frame_mounting", "option": "landscape"}, blocking=True,
    )
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert len(frame.displayed) == 3
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_reload_image"}, blocking=True
    )
    assert len(frame.displayed) == 4 and frame.displayed[-1]["user_comment"] == first


async def test_queue_all_actions_and_clear(hass, servers):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.smartwiz_art.api import SmartWizArtConnectionError

    frame, immich = servers
    entry = await _setup(hass, frame, immich)
    manager = entry.runtime_data.manager
    real_show, real_status = manager.client.show_s6, manager.client.get_status
    asleep = {"v": True}

    async def show(*a, **k):
        if asleep["v"]:
            raise SmartWizArtConnectionError("timeout")
        return await real_show(*a, **k)

    async def status(*a, **k):
        if asleep["v"]:
            raise SmartWizArtConnectionError("timeout")
        return await real_status(*a, **k)

    manager.client.show_s6, manager.client.get_status = show, status

    png = tmp = None
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 0, 0)).save(buf, "PNG")
    path = hass.config.path("q.png")
    open(path, "wb").write(buf.getvalue())
    hass.config.allowlist_external_dirs = {hass.config.config_dir}

    await hass.services.async_call(
        DOMAIN, "set_matter_image", {"event": "on", "path": path}, blocking=True
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_refresh_status"}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "display_image", {"path": path}, blocking=True)
    labels = manager.pending_labels
    assert len(labels) == 3, labels  # matter, status, picture
    state = hass.states.get("binary_sensor.art_frame_waiting_for_frame")
    assert state.state == "on" and len(state.attributes["pending"]) == 3

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.art_frame_clear_pending_actions"}, blocking=True
    )
    assert not manager.waiting_for_wake
    assert hass.states.get("binary_sensor.art_frame_waiting_for_frame").state == "off"

    # queue again, then let it wake: everything is delivered once
    await hass.services.async_call(DOMAIN, "display_image", {"path": path}, blocking=True)
    assert manager.waiting_for_wake
    asleep["v"] = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    for _ in range(50):
        await hass.async_block_till_done()
        if frame.displayed:
            break
        await asyncio.sleep(0.1)
    assert len(frame.displayed) == 1
    assert not manager.waiting_for_wake
