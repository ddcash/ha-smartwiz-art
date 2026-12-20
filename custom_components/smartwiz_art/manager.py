"""Display pipeline + Immich slideshow state for one frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import random
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import converter
from .api import (
    SmartWizArtClient,
    SmartWizArtConnectionError,
    SmartWizArtError,
    ascii_caption,
)
from .const import (
    ALBUM_NONE,
    CONF_ROTATE,
    CONF_USER_NAME,
    DEFAULT_SLIDESHOW_MINUTES,
    DEFAULT_USER_NAME,
    DOMAIN,
    FIT_COVER,
    FIT_MODES,
    MOUNT_LANDSCAPE,
    MOUNT_MODES,
    MIN_SLIDESHOW_MINUTES,
    ORDER_MODES,
    ORDER_NEWEST,
    ORDER_OLDEST,
    ORDER_SHUFFLE,
    PanelSpec,
)
from .immich import ImmichClient, ImmichError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import SmartWizArtCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


WAKE_PROBE_SECONDS = 30  # the battery wake window is only ~100 s


class FrameAsleep(HomeAssistantError):
    """The frame did not answer (battery frames sleep between check-ins)."""


class FrameManager:
    """Owns everything that is not raw device status."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SmartWizArtClient,
        panel: PanelSpec,
        immich: ImmichClient | None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.panel = panel
        self.immich = immich
        self.coordinator: SmartWizArtCoordinator | None = None

        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsub_timer: Callable[[], None] | None = None
        self._unsub_refresh: Callable[[], None] | None = None

        # user-facing, persisted state
        self.album_id: str | None = None
        self.order: str = ORDER_SHUFFLE
        self._next_lock = asyncio.Lock()
        self._unsub_wake: Callable[[], None] | None = None
        self._wake_busy = False
        self.fit: str = FIT_COVER
        self.mount: str = MOUNT_LANDSCAPE
        self.auto_reload: bool = True
        self._last_image: dict[str, Any] | None = None  # for re-rendering
        self._saved_asset_id: str | None = None
        self._wake_action = "next"
        self.slideshow: bool = False
        self.interval_minutes: int = DEFAULT_SLIDESHOW_MINUTES
        self._queue: list[str] = []

        # runtime state
        self.albums: dict[str, str] = {}  # id -> name
        self.assets: dict[str, dict[str, Any]] = {}  # id -> asset (current album)
        self.current_asset: dict[str, Any] | None = None
        self.last_source: str | None = None
        self.last_error: str | None = None
        self.preview_png: bytes | None = None
        self.preview_updated: datetime | None = None
        self.next_change: datetime | None = None
        self.converting: bool = False

    # ------------------------------------------------------------ listeners

    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(update)

        def _remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return _remove

    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # ------------------------------------------------------------ options

    @property
    def _rotate(self) -> int:
        return int(self.entry.options.get(CONF_ROTATE, 0))

    @property
    def _user_name(self) -> str:
        return self.entry.options.get(CONF_USER_NAME, DEFAULT_USER_NAME)

    # -------------------------------------------------------- persistence

    def _data(self) -> dict[str, Any]:
        return {
            "album_id": self.album_id,
            "order": self.order,
            "fit": self.fit,
            "mount": self.mount,
            "auto_reload": self.auto_reload,
            "current_asset_id": (self.current_asset or {}).get("id") or self._saved_asset_id,
            "slideshow": self.slideshow,
            "interval": self.interval_minutes,
            "queue": self._queue,
        }

    def _save(self) -> None:
        self._store.async_delay_save(self._data, 2)

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.album_id = data.get("album_id")
        if data.get("order") in ORDER_MODES:
            self.order = data["order"]
        if data.get("fit") in FIT_MODES:
            self.fit = data["fit"]
        if data.get("mount") in MOUNT_MODES:
            self.mount = data["mount"]
        self.auto_reload = bool(data.get("auto_reload", True))
        self._saved_asset_id = data.get("current_asset_id")
        self.interval_minutes = max(
            MIN_SLIDESHOW_MINUTES, int(data.get("interval", DEFAULT_SLIDESHOW_MINUTES))
        )
        self._queue = list(data.get("queue", []))
        self.slideshow = bool(data.get("slideshow")) and self.immich is not None

        if self.immich:
            await self.async_refresh_albums()
            if self.album_id and self.album_id not in self.albums:
                _LOGGER.warning("Saved Immich album %s no longer exists", self.album_id)
                self.album_id = None
                self.slideshow = False
        self._reschedule()

    # ---------------------------------------------------------- wake watcher

    @property
    def waiting_for_wake(self) -> bool:
        return self._unsub_wake is not None

    def _start_wake_watch(self, action: str = "next") -> None:
        """Retry (next photo / reload) as soon as a sleeping frame answers again."""
        if action == "next" and not (self.immich and self.album_id):
            return
        if self._unsub_wake:
            if action == "next":  # a new photo supersedes a pending reload
                self._wake_action = "next"
            return
        self._wake_action = action
        _LOGGER.info("Frame asleep: will update it as soon as it wakes")

        async def _probe(_now: datetime) -> None:
            if self._wake_busy:
                return
            self._wake_busy = True
            try:
                status = await self.client.get_status(timeout=6)  # asleep = no answer
            except SmartWizArtError:
                return
            finally:
                self._wake_busy = False
            self._stop_wake_watch()
            try:
                if self._wake_action == "reload":
                    await self.async_reload_current()
                else:
                    await self.async_next_photo()
            except HomeAssistantError as err:
                _LOGGER.warning("Update after wake failed: %s", err)
            if self.coordinator:  # reuse the answer, no extra request
                self.coordinator.async_set_updated_data(status)

        self._unsub_wake = async_track_time_interval(
            self.hass, _probe, timedelta(seconds=WAKE_PROBE_SECONDS)
        )
        self._notify()

    def _stop_wake_watch(self) -> None:
        if self._unsub_wake:
            self._unsub_wake()
            self._unsub_wake = None
            self._notify()

    async def async_stop(self) -> None:
        self._stop_wake_watch()
        self._cancel_timer()
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None
        await self._store.async_save(self._data())

    # --------------------------------------------------------- Immich meta

    async def async_refresh_albums(self) -> None:
        if not self.immich:
            return
        try:
            albums = await self.immich.list_albums()
        except ImmichError as err:
            self.last_error = f"Immich: {err}"
            _LOGGER.warning("Could not list Immich albums: %s", err)
        else:
            self.albums = {a["id"]: a.get("albumName", a["id"]) for a in albums}
        self._notify()

    @property
    def album_options(self) -> list[str]:
        return [ALBUM_NONE, *self._option_map().keys()]

    def _option_map(self) -> dict[str, str]:
        """display name -> album id, de-duplicating identical names."""
        out: dict[str, str] = {}
        for album_id, name in sorted(self.albums.items(), key=lambda kv: kv[1].lower()):
            label = name
            n = 2
            while label in out:
                label = f"{name} ({n})"
                n += 1
            out[label] = album_id
        return out

    @property
    def album_option(self) -> str:
        if not self.album_id:
            return ALBUM_NONE
        for label, album_id in self._option_map().items():
            if album_id == self.album_id:
                return label
        return ALBUM_NONE

    async def async_select_album(self, option: str) -> None:
        album_id = None if option == ALBUM_NONE else self._option_map().get(option)
        if option != ALBUM_NONE and album_id is None:
            raise HomeAssistantError(f"Unknown Immich album: {option}")
        self.album_id = album_id
        self.assets = {}
        self._queue = []
        if album_id is None:
            self.slideshow = False
        else:
            try:
                await self.async_refresh_album_assets()
            except HomeAssistantError as err:
                _LOGGER.warning("Album selected but not loaded yet: %s", err)
        self._reschedule()
        self._save()
        self._notify()

    async def async_refresh_album_assets(self) -> None:
        if not self.immich:
            raise HomeAssistantError("Immich is not configured for this frame")
        if not self.album_id:
            raise HomeAssistantError("No Immich album selected")
        try:
            assets = await self.immich.get_album_assets(self.album_id)
        except ImmichError as err:
            self.last_error = f"Immich: {err}"
            self._notify()
            raise HomeAssistantError(str(err)) from err
        self.assets = {a["id"]: a for a in assets}
        self._queue = [i for i in self._queue if i in self.assets]
        self._notify()

    # ------------------------------------------------------------- display

    async def async_display_bytes(
        self,
        data: bytes,
        *,
        source: str,
        caption: str = "",
        comment: str = "",
        fit: str | None = None,
        asset: dict[str, Any] | None = None,
        event_type: str = "manual",
    ) -> None:
        """Convert, upload and show an image. Serialised: one at a time."""
        async with self._lock:
            self.converting = True
            self._notify()
            try:
                result = await self.hass.async_add_executor_job(
                    converter.convert_bytes,
                    data,
                    self.panel,
                    fit or self.fit,
                    self._rotate,
                    self.mount,
                )
                await self.client.show_s6(
                    result.s6,
                    self.panel.width,
                    self.panel.height,
                    caption=ascii_caption(caption),
                    user_name=self._user_name,
                    user_comment=comment or source,
                    event_type=event_type,
                )
            except SmartWizArtConnectionError as err:
                self.last_error = f"Frame not reachable (asleep?): {err}"
                raise FrameAsleep(
                    "The frame did not answer - it is probably asleep on battery. "
                    "Short-press its button to wake it."
                ) from err
            except SmartWizArtError as err:
                self.last_error = str(err)
                raise HomeAssistantError(f"Frame error: {err}") from err
            except HomeAssistantError:
                raise
            except Exception as err:  # image decode problems etc.
                self.last_error = f"Could not process image: {err}"
                raise HomeAssistantError(self.last_error) from err
            finally:
                self.converting = False
                self._notify()

            self.last_error = None
            if event_type != "manual":  # stored for Matter; screen unchanged
                self._notify()
                return
            self.last_source = source
            self.current_asset = asset
            self._last_image = {
                "data": data, "source": source, "caption": caption,
                "comment": comment, "asset": asset,
            }
            self.preview_png = result.preview_png
            self.preview_updated = dt_util.utcnow()
            self._notify()

        if self.coordinator and not self.coordinator.battery_saver:
            # Let the frame settle after an e-paper refresh, then re-poll it.
            if self._unsub_refresh:
                self._unsub_refresh()

            async def _refresh(_now: datetime) -> None:
                self._unsub_refresh = None
                await self.coordinator.async_request_refresh()

            self._unsub_refresh = async_call_later(self.hass, 5, _refresh)

    # ------------------------------------------------------ Immich display

    def _caption_for(self, asset: dict[str, Any]) -> str:
        info = asset.get("exifInfo") or {}
        if info.get("description"):
            return info["description"]
        return (asset.get("originalFileName") or "").rsplit(".", 1)[0]

    async def async_display_asset(self, asset_id: str, *, source: str | None = None) -> None:
        if not self.immich:
            raise HomeAssistantError("Immich is not configured for this frame")
        try:
            asset = self.assets.get(asset_id) or await self.immich.get_asset(asset_id)
            data = await self.immich.get_preview(asset_id)
        except ImmichError as err:
            self.last_error = f"Immich: {err}"
            self._notify()
            raise HomeAssistantError(str(err)) from err
        await self.async_display_bytes(
            data,
            source=source or "immich",
            caption=self._caption_for(asset),
            comment=f"immich:{asset_id}",
            asset=asset,
        )

    def _build_queue(self) -> None:
        ids = list(self.assets)
        if self.order == ORDER_SHUFFLE:
            random.shuffle(ids)
            last = (self.current_asset or {}).get("id")
            if len(ids) > 1 and ids[0] == last:
                ids.append(ids.pop(0))
        else:

            def key(i: str) -> str:
                a = self.assets[i]
                return a.get("fileCreatedAt") or a.get("localDateTime") or ""

            ids.sort(key=key, reverse=(self.order == ORDER_NEWEST))
        self._queue = ids

    async def async_next_photo(self) -> None:
        if not self.immich or not self.album_id:
            raise HomeAssistantError("Select an Immich album first")
        if not self.assets or not self._queue:
            await self.async_refresh_album_assets()
            if not self.assets:
                raise HomeAssistantError("The selected Immich album has no photos")
            if not self._queue:
                self._build_queue()
        try:
            await self._async_next_photo_locked()
        except FrameAsleep:
            self._start_wake_watch()
            raise

    async def _async_next_photo_locked(self) -> None:
        async with self._next_lock:  # rapid double-presses must not race to one photo
            # drop photos that left the album, and never repeat the one on screen
            self._queue = [i for i in self._queue if i in self.assets]
            cur = (self.current_asset or {}).get("id")
            if len(self.assets) > 1:
                if not self._queue or all(i == cur for i in self._queue):
                    self._build_queue()
                if self._queue and self._queue[0] == cur:
                    self._queue.append(self._queue.pop(0))
            elif not self._queue:
                self._build_queue()
            asset_id = self._queue[0]
            await self.async_display_asset(asset_id, source="immich-album")
            # Only consume the entry once it actually reached the frame.
            if self._queue and self._queue[0] == asset_id:
                self._queue.pop(0)
            self._save()
            self._notify()

    async def async_set_order(self, order: str) -> None:
        self.order = order
        self._queue = []
        self._save()
        self._notify()

    async def async_set_mount(self, mount: str) -> None:
        self.mount = mount
        self._save()
        self._notify()
        self._maybe_reload()

    async def async_set_auto_reload(self, on: bool) -> None:
        self.auto_reload = on
        self._save()
        self._notify()

    def _can_reload(self) -> bool:
        return bool(
            self._last_image
            or (self.immich and ((self.current_asset or {}).get("id") or self._saved_asset_id))
        )

    def _maybe_reload(self) -> None:
        """Re-render what is showing after a layout setting changed."""
        if self.auto_reload and self._can_reload():
            self.hass.async_create_task(self._reload_quietly())

    async def _reload_quietly(self) -> None:
        try:
            await self.async_reload_current()
        except FrameAsleep:
            pass  # wake watcher already queued the reload
        except HomeAssistantError as err:
            _LOGGER.warning("Could not re-render the current image: %s", err)

    async def async_reload_current(self) -> None:
        """Re-convert and re-send the image on screen with the current fit/mounting."""
        try:
            if self._last_image:
                li = self._last_image
                await self.async_display_bytes(
                    li["data"], source=li["source"], caption=li["caption"],
                    comment=li["comment"], asset=li["asset"],
                )
            elif self.immich and (
                aid := (self.current_asset or {}).get("id") or self._saved_asset_id
            ):
                await self.async_display_asset(aid, source="immich-reload")
            else:
                raise HomeAssistantError("Nothing to reload yet - show an image first")
        except FrameAsleep:
            self._start_wake_watch("reload")
            raise

    async def async_set_fit(self, fit: str) -> None:
        self.fit = fit
        self._save()
        self._notify()
        self._maybe_reload()

    # ----------------------------------------------------------- slideshow

    async def async_set_slideshow(self, on: bool) -> None:
        if not on:
            self._stop_wake_watch()
        if on and not (self.immich and self.album_id):
            raise HomeAssistantError("Select an Immich album before enabling the slideshow")
        self.slideshow = on
        self._reschedule()
        self._save()
        self._notify()

    async def async_set_interval(self, minutes: int) -> None:
        self.interval_minutes = max(MIN_SLIDESHOW_MINUTES, int(minutes))
        self._reschedule()
        self._save()
        self._notify()

    def _cancel_timer(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        self.next_change = None

    def _reschedule(self) -> None:
        self._cancel_timer()
        if not (self.slideshow and self.immich and self.album_id):
            return
        delta = timedelta(minutes=self.interval_minutes)
        self._unsub_timer = async_track_time_interval(
            self.hass, self._async_tick, delta
        )
        self.next_change = dt_util.utcnow() + delta

    async def _async_tick(self, _now: datetime) -> None:
        self.next_change = dt_util.utcnow() + timedelta(minutes=self.interval_minutes)
        self._notify()
        try:
            await self.async_next_photo()
        except FrameAsleep:
            self._start_wake_watch()  # deliver the moment it wakes up
        except HomeAssistantError as err:
            # Immich down etc.: skip this cycle, try again next time.
            _LOGGER.warning("Slideshow update skipped: %s", err)
