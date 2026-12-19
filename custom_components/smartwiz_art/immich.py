"""Minimal async Immich client (albums, thumbnails, uploads)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)


class ImmichError(Exception):
    """Base error."""


class ImmichAuthError(ImmichError):
    """API key rejected."""


class ImmichConnectionError(ImmichError):
    """Server unreachable."""


class ImmichClient:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        api_key: str,
        verify_ssl: bool = True,
    ) -> None:
        self._session = session
        self._base = url.rstrip("/")
        if not self._base.endswith("/api"):
            self._base += "/api"
        self._headers = {"x-api-key": api_key, "Accept": "application/json"}
        self._ssl = None if verify_ssl else False

    async def _request(
        self,
        method: str,
        path: str,
        *,
        raw: bool = False,
        timeout: int = 60,
        **kwargs: Any,
    ) -> Any:
        try:
            async with self._session.request(
                method,
                f"{self._base}{path}",
                headers=self._headers,
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=timeout),
                **kwargs,
            ) as resp:
                if resp.status in (401, 403):
                    raise ImmichAuthError(f"Immich rejected the API key ({resp.status})")
                if resp.status >= 400:
                    body = (await resp.text())[:200]
                    raise ImmichError(f"Immich {method} {path} -> {resp.status}: {body}")
                return await resp.read() if raw else await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise ImmichConnectionError(f"Cannot reach Immich: {err}") from err

    async def validate(self) -> None:
        """Raise if the server or key is unusable (needs album.read)."""
        await self._request("GET", "/albums")

    async def list_albums(self) -> list[dict[str, Any]]:
        albums = await self._request("GET", "/albums")
        return sorted(albums, key=lambda a: a.get("albumName", "").lower())

    async def get_album_assets(self, album_id: str) -> list[dict[str, Any]]:
        """Image assets in an album (videos and trashed items skipped)."""
        album = await self._request("GET", f"/albums/{album_id}")
        raw = album.get("assets") or []
        count = album.get("assetCount", len(raw))
        if not raw and count:
            # newer servers / limited keys may omit the embedded list: search instead
            _LOGGER.debug(
                "Album %s reports %s assets but returned none inline; using search",
                album_id, count,
            )
            raw = await self._search_album(album_id)
        images = [
            a for a in raw
            if str(a.get("type", "")).upper() == "IMAGE" and not a.get("isTrashed")
        ]
        _LOGGER.debug(
            "Immich album %s: assetCount=%s, listed=%s, images=%s, types=%s",
            album_id, count, len(raw), len(images),
            sorted({str(a.get("type")) for a in raw}),
        )
        if not images:
            _LOGGER.warning(
                "Immich album %s has no usable photos (assetCount=%s, listed=%s). "
                "If the album has photos, check the API key permissions "
                "(album.read, asset.read, asset.view) or use an all-access key.",
                album_id, count, len(raw),
            )
        return images

    async def _search_album(self, album_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page: int | None = 1
        while page:
            res = await self._request(
                "POST",
                "/search/metadata",
                json={"albumIds": [album_id], "type": "IMAGE", "page": page, "size": 250},
            )
            block = res.get("assets", res)
            out.extend(block.get("items", []))
            nxt = block.get("nextPage")
            page = int(nxt) if nxt else None
        return out

    async def get_asset(self, asset_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/assets/{asset_id}")

    async def get_preview(self, asset_id: str) -> bytes:
        """JPEG preview (~1440px): plenty for 800x480 / 1600x1200 panels."""
        return await self._request(
            "GET",
            f"/assets/{asset_id}/thumbnail",
            params={"size": "preview"},
            raw=True,
            timeout=120,
        )

    async def get_original(self, asset_id: str) -> bytes:
        return await self._request(
            "GET", f"/assets/{asset_id}/original", raw=True, timeout=300
        )

    async def upload_asset(
        self, data: bytes, filename: str, created: datetime | None = None
    ) -> dict[str, Any]:
        created = created or datetime.now(timezone.utc)
        stamp = created.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        form = aiohttp.FormData()
        form.add_field("deviceAssetId", f"ha-{hashlib.sha1(data).hexdigest()[:20]}")
        form.add_field("deviceId", "home-assistant")
        form.add_field("fileCreatedAt", stamp)
        form.add_field("fileModifiedAt", stamp)
        form.add_field("assetData", data, filename=filename)
        return await self._request("POST", "/assets", data=form, timeout=300)

    async def add_to_album(self, album_id: str, asset_ids: list[str]) -> None:
        await self._request(
            "PUT", f"/albums/{album_id}/assets", json={"ids": asset_ids}
        )
