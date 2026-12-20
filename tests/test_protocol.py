"""Offline tests: protocol round-trip against a fake frame + image conversion.

Run with:  python -m pytest tests -q
No Home Assistant install needed; the HA-free modules are loaded under a stub
package so ``custom_components/smartwiz_art/__init__.py`` is never executed.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import io
import json
import struct
import sys
import types
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "smartwiz_art"
_pkg = types.ModuleType("smartwiz_art")
_pkg.__path__ = [str(PKG_DIR)]
sys.modules["smartwiz_art"] = _pkg

api = importlib.import_module("smartwiz_art.api")
const = importlib.import_module("smartwiz_art.const")
converter = importlib.import_module("smartwiz_art.converter")
immich = importlib.import_module("smartwiz_art.immich")

from fakes import DEVICE_ID, FakeFrame, serve


@pytest.fixture
async def frame():
    fake = FakeFrame()
    app = web.Application()
    app.router.add_post("/api/control/request", fake.handle)
    runner, fake.host = await serve(app)
    yield fake
    await runner.cleanup()


@pytest.mark.asyncio
async def test_register_status_upload_display(frame):
    priv, _pub = api.generate_keypair()
    async with aiohttp.ClientSession() as session:
        client = api.SmartWizArtClient(session, frame.host, priv)
        epd_pub = await client.register()
        assert epd_pub
        status = await client.get_status()
        assert status["device_id"] == DEVICE_ID
        assert client.device_id == DEVICE_ID

        panel = const.PANELS[const.PANEL_73]
        s6 = bytes(range(256)) * 750  # 192000 bytes
        assert len(s6) == panel.width * panel.height // 2
        await client.show_s6(
            s6, panel.width, panel.height, caption="Café ☕ photo", user_comment="hi"
        )

    got = frame.received_images[0]
    assert got["image"] == s6
    assert (got["w"], got["h"]) == (800, 480)
    assert got["caption"] == "Caf  photo".replace("  ", " ") or got["caption"].startswith("Caf")
    assert frame.displayed[0]["file"] == "image_0"
    assert frame.displayed[0]["user_name"] == "home-assistant"


def _test_photo(size=(640, 360)) -> bytes:
    img = Image.new("RGB", size)
    px = img.load()
    for x in range(size[0]):
        for y in range(size[1]):
            px[x, y] = (x * 255 // size[0], y * 255 // size[1], 128)
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


def test_convert_73():
    panel = const.PANELS[const.PANEL_73]
    out = converter.convert_bytes(_test_photo(), panel)
    assert len(out.s6) == 800 * 480 // 2
    nibbles = set()
    for b in out.s6:
        nibbles.update((b >> 4, b & 15))
    assert nibbles <= set(panel.palette_code)  # code 4 never used
    prev = Image.open(io.BytesIO(out.preview_png))
    assert prev.size == (800, 480)


@pytest.mark.parametrize("fit", const.FIT_MODES)
def test_fit_modes(fit):
    panel = const.PANELS[const.PANEL_73]
    portrait = Image.new("RGB", (300, 600), (10, 200, 30))
    img = converter.fit_image(portrait, panel, fit=fit)
    assert img.size == (800, 480)
    if fit == const.FIT_CONTAIN:
        assert img.getpixel((5, 5)) == (255, 255, 255)  # letterbox bar


def _red_over_blue(size):
    img = Image.new("RGB", size, (0, 0, 255))
    img.paste((255, 0, 0), (0, 0, size[0], size[1] // 2))
    return img


def _is_red(px):
    return px[0] > 200 and px[2] < 60


def test_landscape_mount_never_rotates_photos():
    panel = const.PANELS[const.PANEL_10]
    for src in (_red_over_blue((300, 600)), _red_over_blue((600, 300))):
        img = converter.fit_image(src, panel)  # default: landscape
        assert img.size == (1600, 1200)
        assert _is_red(img.getpixel((800, 100)))  # top stays top
        assert not _is_red(img.getpixel((800, 1100)))


@pytest.mark.parametrize(
    "mount,red_x",
    [(const.MOUNT_PORTRAIT_CW, 1500), (const.MOUNT_PORTRAIT_CCW, 100)],
)
@pytest.mark.parametrize("src_size", [(300, 600), (600, 300)])
def test_portrait_mount_rotates_every_photo(mount, red_x, src_size):
    panel = const.PANELS[const.PANEL_10]
    img = converter.fit_image(_red_over_blue(src_size), panel, mount=mount)
    assert img.size == (1600, 1200)  # still the panel's raster
    assert _is_red(img.getpixel((red_x, 600)))  # photo top ends up at the rotated edge
    assert not _is_red(img.getpixel((1600 - red_x, 600)))


def test_portrait_preview_is_upright():
    buf = io.BytesIO()
    _red_over_blue((300, 600)).save(buf, format="JPEG")
    out = converter.convert_bytes(
        buf.getvalue(), const.PANELS[const.PANEL_10], mount=const.MOUNT_PORTRAIT_CW
    )
    prev = Image.open(io.BytesIO(out.preview_png))
    assert prev.size == (1200, 1600)
    assert prev.getpixel((600, 100))[0] > 180  # red-ish on top, as the photo


def test_text_card():
    panel = const.PANELS[const.PANEL_73]
    png = converter.render_text_card(panel, "Hello", "A fairly long message " * 8)
    assert Image.open(io.BytesIO(png)).size == (800, 480)


def test_ascii_caption():
    assert api.ascii_caption("Zürich – 2026") == "Zrich  2026"
    assert len(api.ascii_caption("x" * 200)) == 64
