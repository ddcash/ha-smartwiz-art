"""BLUFI client <-> fake device loopback tests."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "smartwiz_art"
if "smartwiz_art" not in sys.modules:
    _pkg = types.ModuleType("smartwiz_art")
    _pkg.__path__ = [str(PKG_DIR)]
    sys.modules["smartwiz_art"] = _pkg
blufi = importlib.import_module("smartwiz_art.blufi")

from fake_blufi import FakeBlufiDevice  # noqa: E402


def make(mode_dev: str, mode_client: str, mtu: int = 185, **kw):
    dev = FakeBlufiDevice(mode_dev, **kw)

    async def write(frame: bytes):
        dev.write(frame)

    session = blufi.BlufiSession(write, mtu=mtu, security=mode_client, timeout=3)
    dev.notify = session.feed
    return dev, session


def test_crc_check_value():
    assert blufi.crc16(b"123456789") == 0xD64E  # CRC-16/GENIBUS


@pytest.mark.parametrize("mode", ["classic", "modern"])
async def test_negotiate_info_and_fragmentation(mode):
    dev, s = make(mode, mode)
    await s.negotiate()
    info = await s.get_device_info()
    assert info["device_id"].startswith("123456a1")
    # reply bigger than one frame -> fragmentation + encryption both ways
    names = await s.get_ssid_list()
    assert len(names) == 30 and names[0] == "Network-00-" + "x" * 20
    assert dev.errors_sent == []


@pytest.mark.parametrize("mode", ["classic", "modern"])
async def test_provision_ok_and_bad_password(mode):
    dev, s = make(mode, mode)
    await s.negotiate()
    state = await s.provision_sta("Home", "hunter2")
    assert state["sta_connected"] and state["ssid"] == "Home"
    assert (await s.get_device_info())["ipv4_addr"] == "192.168.1.77"
    bad = await s.provision_sta("Home", "wrong")
    assert not bad["sta_connected"]


async def test_long_password_is_fragmented_on_small_mtu():
    pw = "p" * 63
    dev, s = make("classic", "classic", mtu=23, wifi_password=pw)  # 20-byte frames
    await s.negotiate()
    state = await s.provision_sta("A-fairly-long-network-name", pw)
    assert state["sta_connected"]


async def test_wrong_flavour_is_detected():
    dev, s = make("modern", "classic")
    with pytest.raises(blufi.BlufiError):
        await s.negotiate()
        await s.get_device_info()


async def test_version_status_list_and_disconnect():
    dev, s = make("classic", "classic")
    await s.negotiate()
    assert await s.get_version() == "1.3"
    nets = await s.get_wifi_list()
    assert [n["ssid"] for n in nets] == ["Home", "Neighbour"] or {n["ssid"] for n in nets} == {"Home", "Neighbour"}
    await s.provision_sta("Home", "hunter2")
    await s.disconnect_wifi()
    assert dev.ssid == b"" and dev.password == b""
