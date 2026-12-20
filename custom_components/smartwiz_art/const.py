"""Constants for the SMARTWIZ+ art integration.

Kept free of Home Assistant imports so the protocol/conversion modules can be
unit-tested standalone.
"""

from __future__ import annotations

from dataclasses import dataclass

DOMAIN = "smartwiz_art"

# Config entry data
CONF_HOST = "host"
CONF_PANEL = "panel"
CONF_DEVICE_ID = "device_id"
CONF_PRIVATE_KEY = "private_key"  # base64 PKCS8 DER
CONF_EPD_PUBLIC_KEY = "epd_public_key"  # base64 SPKI DER (the frame's key)
CONF_IMMICH_URL = "immich_url"
CONF_IMMICH_API_KEY = "immich_api_key"
CONF_IMMICH_VERIFY_SSL = "immich_verify_ssl"

# Options
CONF_BLE_ADDRESS = "ble_address"
CONF_POLL_INTERVAL = "poll_interval"
CONF_BATTERY_SAVER = "battery_saver"
CONF_NOTIFY_PENDING = "notify_pending"
CONF_ROTATE = "rotate"
CONF_USER_NAME = "user_name"

DEFAULT_POLL_INTERVAL = 300  # seconds
DEFAULT_USER_NAME = "home-assistant"
DEFAULT_SLIDESHOW_MINUTES = 60
MIN_SLIDESHOW_MINUTES = 15  # vendor guidance: never refresh faster than 15-30 min

PANEL_73 = "7.3"
PANEL_10 = "10"

FIT_COVER = "cover"
FIT_CONTAIN = "contain"
FIT_STRETCH = "stretch"
FIT_MODES = [FIT_COVER, FIT_CONTAIN, FIT_STRETCH]

# How the frame hangs. Portrait modes lay every photo out on a portrait canvas and
# rotate that canvas onto the panel's landscape raster (so nothing ends up sideways).
MOUNT_LANDSCAPE = "landscape"
MOUNT_PORTRAIT_CW = "portrait_cw"
MOUNT_PORTRAIT_CCW = "portrait_ccw"
MOUNT_MODES = [MOUNT_LANDSCAPE, MOUNT_PORTRAIT_CW, MOUNT_PORTRAIT_CCW]

ORDER_SHUFFLE = "shuffle"
ORDER_NEWEST = "newest_first"
ORDER_OLDEST = "oldest_first"
ORDER_MODES = [ORDER_SHUFFLE, ORDER_NEWEST, ORDER_OLDEST]

ALBUM_NONE = "None"

# Services
SERVICE_DISPLAY_IMAGE = "display_image"
SERVICE_DISPLAY_URL = "display_url"
SERVICE_DISPLAY_CAMERA = "display_camera"
SERVICE_DISPLAY_TEXT = "display_text"
SERVICE_DISPLAY_IMMICH_ASSET = "display_immich_asset"
SERVICE_NEXT_PHOTO = "next_photo"
SERVICE_REFRESH_ALBUM = "refresh_album"
SERVICE_IMMICH_UPLOAD = "immich_upload"
SERVICE_SET_DEVICE_CONFIG = "set_device_config"
SERVICE_EXPORT_KEYS = "export_keys"
SERVICE_BLE_GET_INFO = "ble_get_info"
SERVICE_BLE_SCAN_WIFI = "ble_scan_wifi"
SERVICE_BLE_SET_WIFI = "ble_set_wifi"
SERVICE_BLE_DISCONNECT_WIFI = "ble_disconnect_wifi"


@dataclass(frozen=True)
class PanelSpec:
    """Geometry and palette of one panel variant."""

    key: str
    name: str
    width: int
    height: int
    # RGB of every ink as the panel actually renders it (measured values from
    # the vendor's converter scripts), and the nibble code the device expects
    # for each palette entry (same order).
    palette_rgb: tuple[tuple[int, int, int], ...]
    palette_code: tuple[int, ...]
    diffusion_strength: float
    min_single_dist_for_blend: float | None
    gamma: float = 0.68
    black_point_percentile: float = 0.5
    black_point_fade_to: int = 150
    saturation_boost: float = 1.5


PANELS: dict[str, PanelSpec] = {
    PANEL_73: PanelSpec(
        key=PANEL_73,
        name="7.3 inch (6 colour)",
        width=800,
        height=480,
        palette_rgb=(
            (0, 0, 0),  # BLACK
            (255, 255, 255),  # WHITE
            (255, 255, 0),  # YELLOW
            (134, 0, 0),  # RED
            (0, 28, 138),  # BLUE
            (20, 93, 20),  # GREEN
        ),
        # Code 4 is reserved on this panel.
        palette_code=(0, 1, 2, 3, 5, 6),
        diffusion_strength=0.35,
        min_single_dist_for_blend=1000.0,
    ),
    PANEL_10: PanelSpec(
        key=PANEL_10,
        name="10 inch (9 colour)",
        width=1600,
        height=1200,
        palette_rgb=(
            (0, 0, 0),  # 0 BLACK
            (255, 255, 0),  # 1 YELLOW
            (155, 0, 0),  # 2 RED
            (193, 21, 0),  # 3 ORANGE
            (0, 45, 161),  # 4 BLUE
            (10, 68, 20),  # 5 GREEN
            (0, 65, 86),  # 6 CYAN
            (0, 48, 21),  # 7 DARK_GREEN
            (255, 255, 255),  # 8 WHITE
        ),
        palette_code=(0, 1, 2, 3, 4, 5, 6, 7, 8),
        diffusion_strength=0.75,
        min_single_dist_for_blend=None,  # use stucki_dither default
    ),
}
