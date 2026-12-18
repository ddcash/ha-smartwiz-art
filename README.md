# SMARTWIZ+ art (Immich) – Home Assistant integration

Local control of a [SMARTWIZ+ art](https://github.com/smartwiz-plus/art) Spectra 6 e-paper frame
(7.3" 6-colour or 10" 9-colour) from Home Assistant, with an **Immich album slideshow**.
Built on the vendor's local HTTP API – no cloud, no phone app.

## Features

| | |
|---|---|
| **Immich album slideshow** | Pick an album from a dropdown, set an interval (min 15 min – vendor guidance to protect the panel), flip the switch. Shuffle / newest-first / oldest-first, no repeats until the album is exhausted, new photos picked up automatically, position survives restarts. |
| **Next photo** button / service | Advance on demand (automations, dashboards, a physical button). |
| **Show anything** | `display_image` (URL, `/local/...`, file, or media-source item), `display_camera` (snapshot), `display_text` (title + message card for notices), `display_immich_asset`. |
| **Upload to Immich** | `immich_upload` pushes a URL / file / media item / camera snapshot into Immich (optionally into an album). |
| **On-device conversion** | Vendor Stucki dither + measured ink palette, in pure Pillow – no ImageMagick. Fit modes: fill (crop), letterbox, stretch; optional rotation for vertically-mounted frames. EXIF-rotation handled. |
| **Preview** | `image.<frame>_preview` shows the dithered result with the panel's real ink colours. |
| **Status** | Battery %, voltage, charging, Wi-Fi, firmware, last caption/uploader/time, plus *Now showing*, *Album photos* and *Next photo change* sensors. |
| **Settings** | `set_device_config` (device name, UTC offset). |
| **Discovery** | DHCP / mDNS matchers for `smartwiz-art-*` (best effort – manual entry always works). |

## Install

1. Copy `custom_components/smartwiz_art` into your HA `config/custom_components/` (or add this repo to HACS as a custom repository).
2. Restart Home Assistant.
3. **Prepare the frame** (needs USB power – on battery it sleeps for an hour at a time):
   delete it from the SMARTWIZ+ phone app, then hold the button > 10 s until the LED blinks fast.
   Registering with HA signs it out of the phone app permanently (until you `device_unregister`).
   Join it to your 2.4 GHz Wi-Fi first with the vendor's BLE scripts (`connect_wifi.py`) – the integration
   does not do Bluetooth provisioning.
4. *Settings → Devices & services → Add integration → SMARTWIZ+ art*. Enter the frame's IP
   (give it a DHCP reservation) and panel size, choose **Register this frame**. HA generates an RSA-2048 key
   pair, exchanges keys with the frame and reads its device ID.
   Already registered with the vendor scripts? Choose **I already have keys** and point at
   `app_private.der` + `epd_public_key.der` (must be inside an allowed directory such as `/config`).
5. Optional Immich step: server URL + API key (permissions: `album.read`, `asset.read`, `asset.view`;
   add `asset.upload` + `albumAsset.create` for uploads – or use an all-access key).

Keys are stored in the config entry (`.storage`); protect your HA backups accordingly.

## Entities (per frame)

`select` Immich album · Photo order · Fit mode, `switch` Album slideshow, `number` Slideshow interval,
`button` Next photo · Refresh album · Refresh status, `image` Preview, `sensor`/`binary_sensor` as above.
Immich entities only appear when Immich is configured (Options lets you add/remove it later).

## Example automations

```yaml
# New photo every morning at 7, nothing overnight
automation:
  - alias: Morning photo
    trigger: { platform: time, at: "07:00:00" }
    action: { service: smartwiz_art.next_photo }

# Doorbell snapshot on the frame
  - alias: Show visitor
    trigger: { platform: state, entity_id: binary_sensor.front_door_person, to: "on" }
    action:
      - service: smartwiz_art.display_camera
        data: { camera_entity_id: camera.front_door, caption: Visitor }

# Reminder card
  - alias: Bin day
    trigger: { platform: time, at: "19:00:00" }
    condition: { condition: time, weekday: [wed] }
    action:
      - service: smartwiz_art.display_text
        data: { title: Tomorrow, message: "Bins out tonight" }
```

## Things to know

* **E-paper is slow and wears.** A refresh takes ~30 s and flashes. The slideshow interval is clamped to ≥ 15 minutes; don't script faster.
* **Battery frames sleep**; entities show *unavailable* and slideshow ticks are skipped until it wakes (short-press the button to wake it for ~100 s).
* Converting is CPU-bound pure Python: ~2 s (7.3") or ~10 s (10") per photo, run in a worker thread.
* The frame's API mandates RSA-2048 with PKCS#1 v1.5 / SHA-256 signing; that is the device's protocol, not a choice made here.
* The 10" vendor script lays portrait photos on their side; this integration does the same. If the frame hangs on a wall in portrait, use Options → *Rotate images*.
* Caption is ASCII-only (64 bytes) – non-ASCII characters are dropped.

## Development

```
python -m pytest tests/test_protocol.py            # protocol round-trip + conversion, no HA needed
# tests/test_integration.py runs inside a real HA core:
pip install pytest-homeassistant-custom-component   # use a Linux/WSL venv
python -m pytest tests/test_integration.py
```

`stucki_dither.py` and the palette/dither parameters are taken from the vendor repo (Apache-2.0, see `LICENSE`).
