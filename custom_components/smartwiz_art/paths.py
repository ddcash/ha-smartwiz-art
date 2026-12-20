"""Path checks for key import/export."""

from __future__ import annotations

import os

from homeassistant.core import HomeAssistant


def key_path_allowed(hass: HomeAssistant, path: str) -> bool:
    """Allowed if HA's allowlist says so, or the path is inside the config folder.

    HA's default allowlist is only ``/config/www`` and ``/config/media``, but the
    key files live (and are exported) in a normal sub-folder of the config dir.
    """
    if hass.config.is_allowed_path(path):
        return True
    config = os.path.realpath(hass.config.config_dir)
    target = os.path.realpath(path)
    return os.path.commonpath([config, target]) == config
