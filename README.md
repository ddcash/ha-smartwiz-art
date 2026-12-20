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
| **Bluetooth setup** | Frames in pairing mode are **discovered by Home Assistant's Bluetooth integration** (local adapter or ESPHome Bluetooth proxy). Pick the Wi-Fi network from the frame's own scan, enter the password, and HA provisions it over BLUFI, reads back its IP, registers it and finishes setup. |
| **Bluetooth services** | `ble_get_info`, `ble_scan_wifi` (return data), `ble_set_wifi`, `ble_disconnect_wifi` – manage Wi-Fi any time the frame is in BLE range. |
| **Bluetooth entities** | *Bluetooth in range* (RSSI + which adapter/proxy sees it) and a *Bluetooth link* diagnostic. |
| **Discovery** | Bluetooth (`SMARTWiz*`), plus DHCP / mDNS matchers for `smartwiz-art-*` (best effort – manual entry always works). |

## Install

1. Copy `custom_components/smartwiz_art` into your HA `config/custom_components/` (or add this repo to HACS as a custom repository).
2. Restart Home Assistant.
3. **Prepare the frame** (needs USB power – on battery it sleeps for an hour at a time):
   delete it from the SMARTWIZ+ phone app, then hold the button > 10 s until the LED blinks fast
   (pairing mode). Registering with HA signs it out of the phone app (until you `device_unregister`).
4. **Bluetooth route (recommended):** HA shows a *Discovered* card for the frame. Click *Configure*, choose your
   2.4 GHz network and enter the password. You need a Bluetooth adapter on the HA host **or an ESPHome
   Bluetooth proxy with `bluetooth_proxy: active: true`** in range (BLUFI needs a GATT connection;
   passive proxies can see the frame but not connect to it).
   **Network route:** *Add integration → SMARTWIZ+ art → The frame is already on my network*, enter the IP
   (give it a DHCP reservation) and panel size.
   Either way you finish with **Register this frame**: HA generates an RSA-2048 key
   pair, exchanges keys with the frame and reads its device ID.
   Already registered with the vendor scripts? Choose **I already have keys** and point at
   `app_private.der` + `epd_public_key.der` (must be inside an allowed directory such as `/config`).
5. Optional Immich step: server URL + API key (permissions: `album.read`, `asset.read`, `asset.view`;
   add `asset.upload` + `albumAsset.create` for uploads – or use an all-access key).

Keys are stored in the config entry (`.storage/core.config_entries`, base64 DER); protect your HA backups accordingly.

**Moving to another Home Assistant:** restore a backup, or run the `smartwiz_art.export_keys` service (Developer tools →
Actions). It writes `app_private.der` and `epd_public_key.der` to `/config/smartwiz_art_keys/<device id>/`. Copy that
folder to the new server's `/config` and choose **I already have keys** when adding the frame there. Delete the
exported files afterwards: anyone holding the private key can control the frame.

## Bluetooth notes

* **What works over BLE:** device info, Wi-Fi scan, join/forget Wi-Fi (everything the vendor's `get_status.py`,
  `get_ssid_list.py`, `connect_wifi.py`, `disconnect_wifi.py` do) plus the standard BLUFI version / Wi-Fi status
  queries. **Image upload and display are HTTP-only** – the vendor API has no BLE command for them, so the
  frame must be on Wi-Fi to show pictures. I did not guess at undocumented BLE commands.
* **Two BLUFI crypto flavours** exist in ESP-IDF (older: 1024-bit DH + MD5 + AES-CFB; newer: ffdhe3072 + SHA-256 +
  AES-CTR). The frame's firmware isn't documented, so both are implemented; `security: auto` tries each and
  remembers the one that worked. Force one with the `security` field if you know.
* The BLE framing/crypto is written from the ESP-IDF BluFi docs and example source and tested against a simulated
  peripheral, **not a real frame**. If provisioning fails on hardware, enable debug logging for
  `custom_components.smartwiz_art.blufi` and share the log.
* After `ble_disconnect_wifi` the frame is off the network: only Bluetooth (or a factory reset) brings it back.
* To use the Bluetooth services on an existing frame, add its address in *Configure* (or pass `address:` per call).

## Frame mounting / orientation

Set **Frame mounting** (device page → Configuration) to how your frame hangs:

* **Landscape** (default): photos are never rotated; portrait photos are cropped (*Fill*) or letterboxed (*Fit*).
* **Portrait (rotate 90° clockwise / counter-clockwise)**: every photo, portrait or landscape, is laid out upright on a
  portrait canvas and rotated onto the panel, so nothing ends up sideways. If photos look upside-down, pick the other direction.

Changing **Frame mounting** or **Fit mode** re-renders the image on screen automatically (turn that off with the
*Reload image on fit/mounting change* switch; the **Reload image** button / `reload_image` service does it on demand,
and it waits for a sleeping frame to wake). The preview image and text cards follow the same setting. (The old behaviour only rotated portrait photos on the 10"
model, which left landscape photos sideways on a portrait-hung frame.) The *Rotate images* option still adds an
extra fixed rotation if you need it.

## Battery frames and sleep

Sleep is controlled by the frame's own firmware, not by Home Assistant: on battery it deep-sleeps and wakes about once an
hour for ~100 s (a short press of its button wakes it too). The integration never keeps it awake - it only sends
requests, and a sleeping frame simply doesn't answer.

* If a slideshow change or **Next photo** hits a sleeping frame, the integration queues it and probes the frame every
  15 s (short timeout), delivering the photo as soon as the frame answers - e.g. at its hourly check-in or when you press its button.
* **Battery saver** (Options, on by default): the integration never contacts the frame in the background - no status polling, no post-upload re-poll, no startup request. Sensors show the last known value and refresh only when you press *Refresh status*, or when a pending Next photo / reload finds the frame awake. Turn it off only for a USB-powered frame to get regular status polling.

**Pending actions.** The frame cannot be woken remotely (its Wi-Fi is off in deep sleep; only the physical button or its hourly check-in wakes it). So when the frame does not answer, *Next photo*, *Reload image*, *Refresh status*, the `display_*` services, `set_matter_image` and `set_device_config` are **queued** instead of failing. Queued picture changes collapse into the latest one. They run automatically when the frame answers (a probe every 30 s while something is queued). The *Waiting for frame* binary sensor lists what is queued, and a persistent notification asks you to short-press the frame's button (switch it off with the *Notify...* option). Use the *Clear pending actions* button or the `smartwiz_art.clear_pending` service to drop the queue. The queue is kept in memory, so a Home Assistant restart empties it.
* The frame can't be woken remotely over Wi-Fi. For reliable use, keep it on USB power.

## Matter

A frame commissioned with Matter is simply a Wi-Fi device, so choose **The frame is already set up with Matter** when
adding the integration: HA looks for the Matter device, tries to resolve the frame's address, and sets it up over the
normal HTTP API. Everything (image upload, Immich albums/slideshow, choosing the displayed image, device settings)
works through that connection.

Matter itself only carries an **On/Off light** on this frame - there is no Matter way to send images - so Immich and
image selection run over the network API. Per the vendor API guide, Matter On/Off can change the screen:

* `smartwiz_art.set_device_config`: `matter_on_event` / `matter_off_event` (react to On / Off) and
  `matter_on_action` / `matter_off_action` (`display-image` or `display-message`).
* `smartwiz_art.set_matter_image`: upload the picture the frame shows for `on`, `off`, `message_on` or `message_off`
  (stored on the frame; the screen doesn't change at upload time).

Not verified on hardware: whether registering for the network API affects the Matter pairing.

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
python -m pytest tests/test_protocol.py tests/test_blufi.py   # HTTP + BLUFI loop-back, no HA needed
# tests/test_integration.py runs inside a real HA core:
pip install pytest-homeassistant-custom-component   # use a Linux/WSL venv
python -m pytest tests/test_integration.py
```

`stucki_dither.py` and the palette/dither parameters are taken from the vendor repo (Apache-2.0, see `LICENSE`).

## Icon

The integration icon lives in `custom_components/smartwiz_art/brand/` (shown by Home Assistant 2026.3 or newer; older versions only show icons from the central brands repository). Regenerate it with `python tools/make_icon.py` (needs Pillow).
