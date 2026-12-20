"""Async client for the SMARTWIZ+ art local HTTP API.

Protocol (from the vendor's developer guide and example scripts):

* ``POST http://<frame>/api/control/request`` with a JSON body.
* The body is signed with our RSA-2048 private key (PKCS#1 v1.5 / SHA-256) and
  the base64 signature is sent in ``X-SmartWizArt-Signature``.
* Images are sent as ``"S6SA" + image_id(u32 LE) + RSA(block2) + AES-CBC(image)``
  where block2 carries the AES key, a SHA-256 of the image, geometry, caption
  and orientation, encrypted with the *frame's* public key.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import struct
from typing import Any

import aiohttp
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-SmartWizArt-Signature"
DATA_TYPE = b"S6SA"
CAPTION_LEN = 64

# The frame does one thing at a time and an e-paper refresh is slow.
REQUEST_TIMEOUT = 60
UPLOAD_TIMEOUT = 180


class SmartWizArtError(Exception):
    """Base error."""


class SmartWizArtConnectionError(SmartWizArtError):
    """Frame unreachable (asleep, off, wrong address)."""


class SmartWizArtResponseError(SmartWizArtError):
    """Frame answered but refused the request."""


def generate_keypair() -> tuple[bytes, bytes]:
    """Return (private PKCS8 DER, public SPKI DER) for a fresh RSA-2048 key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private, public


def public_der_from_private(private_der: bytes) -> bytes:
    """Derive the public SPKI DER from a private DER."""
    key = serialization.load_der_private_key(private_der, password=None)
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ascii_caption(text: str | None) -> str:
    """The frame stores the caption as 64 raw ASCII bytes."""
    if not text:
        return ""
    cleaned = text.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch for ch in cleaned if ch.isprintable())
    return cleaned[:CAPTION_LEN]


def build_encrypted_image(
    s6_data: bytes,
    epd_public_key_der: bytes,
    device_id: str,
    width: int,
    height: int,
    caption: str = "",
    orientation: int = 0,
    image_id: int = 0,
) -> bytes:
    """Encrypt a converted ``.s6`` payload for upload (CPU bound)."""
    epd_key = serialization.load_der_public_key(epd_public_key_der)
    iv = device_id[16:].encode("ascii")
    aes_key = os.urandom(32)

    padder = padding.PKCS7(128).padder()
    padded = padder.update(s6_data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(aes_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    block2 = aes_key + hashlib.sha256(s6_data).digest()
    block2 += struct.pack("<HHHH", 0, 0, width, height)
    block2 += ascii_caption(caption).encode("ascii").ljust(CAPTION_LEN, b"\x00")
    block2 += bytes([orientation])
    rsa_block2 = epd_key.encrypt(block2, asym_padding.PKCS1v15())

    return DATA_TYPE + struct.pack("<I", image_id) + rsa_block2 + ciphertext


class SmartWizArtClient:
    """Talks to one frame."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        private_key_der: bytes,
        epd_public_key_der: bytes | None = None,
        device_id: str | None = None,
    ) -> None:
        self._session = session
        self.host = host
        self._private_key_der = private_key_der
        self._private_key = serialization.load_der_private_key(
            private_key_der, password=None
        )
        self.epd_public_key_der = epd_public_key_der
        self.device_id = device_id
        self._lock = asyncio.Lock()
        self._request_counter = 0

    @property
    def url(self) -> str:
        host = self.host.removeprefix("http://").rstrip("/")
        return f"http://{host}/api/control/request"

    def _sign(self, body: bytes) -> str:
        sig = self._private_key.sign(body, asym_padding.PKCS1v15(), hashes.SHA256())
        return base64.b64encode(sig).decode()

    async def _post(
        self, payload: dict[str, Any], timeout: int = REQUEST_TIMEOUT
    ) -> dict[str, Any]:
        self._request_counter += 1
        payload = {
            "request_id": str(self._request_counter),
            "request_utc": _utc_now(),
            **payload,
        }
        # The frame verifies the signature over the exact bytes we send, so
        # sign the same pretty-printed serialisation the vendor scripts use.
        body = json.dumps(payload, ensure_ascii=False, indent=4).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: self._sign(body),
        }
        try:
            async with self._lock:
                async with self._session.post(
                    self.url,
                    data=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    text = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise SmartWizArtConnectionError(
                f"Cannot reach frame at {self.host}: {err}"
            ) from err

        try:
            data = json.loads(text)
        except ValueError as err:
            raise SmartWizArtResponseError(
                f"Frame returned non-JSON response: {text[:200]!r}"
            ) from err
        if not data.get("result", False):
            raise SmartWizArtResponseError(
                data.get("msg") or data.get("message") or f"Request failed: {data}"
            )
        return data

    # ------------------------------------------------------------------ API

    async def register(self) -> bytes:
        """Exchange public keys; returns (and stores) the frame's public key."""
        public = await asyncio.get_running_loop().run_in_executor(
            None, public_der_from_private, self._private_key_der
        )
        data = await self._post(
            {
                "command": "device_register_request",
                "public_key": base64.b64encode(public).decode(),
            }
        )
        self.epd_public_key_der = base64.b64decode(data["public_key"])
        return self.epd_public_key_der

    async def unregister(self) -> None:
        await self._post({"command": "device_unregister_request"})

    async def get_status(self, timeout: int = REQUEST_TIMEOUT) -> dict[str, Any]:
        data = await self._post({"command": "get_device_status_request"}, timeout=timeout)
        if data.get("device_id"):
            self.device_id = data["device_id"]
        return data

    async def get_config(self) -> dict[str, Any]:
        return await self._post({"command": "device_config_request"})

    async def set_config(self, **fields: Any) -> dict[str, Any]:
        payload = {"command": "device_config_request"}
        payload.update({k: v for k, v in fields.items() if v is not None})
        return await self._post(payload)

    async def show_s6(
        self,
        s6_data: bytes,
        width: int,
        height: int,
        caption: str = "",
        user_name: str = "home-assistant",
        user_comment: str = "",
        orientation: int = 0,
        event_type: str = "manual",
    ) -> None:
        """Encrypt, upload and (for ``manual``) display a converted image.

        Other ``event_type`` values (matter_onoff_on/off/msg_on/msg_off) only
        store the image on the frame for its Matter On/Off feature.
        """
        if not (self.epd_public_key_der and self.device_id):
            raise SmartWizArtError("Frame is not registered")

        encrypted = await asyncio.get_running_loop().run_in_executor(
            None,
            build_encrypted_image,
            s6_data,
            self.epd_public_key_der,
            self.device_id,
            width,
            height,
            caption,
            orientation,
        )
        contents = base64.b64encode(encrypted).decode()
        upload = {
            "command": "image_upload_request",
            "display_event_type": event_type,
            "contents": contents,
        }
        try:
            data = await self._post(upload, timeout=UPLOAD_TIMEOUT)
        except SmartWizArtResponseError:
            # The vendor example scripts omit display_event_type; fall back to
            # that exact shape in case this firmware rejects the extra field.
            if event_type != "manual":
                raise
            upload.pop("display_event_type")
            data = await self._post(upload, timeout=UPLOAD_TIMEOUT)

        if event_type != "manual":
            return

        await self._post(
            {
                "command": "display_request",
                "file": data["file"],
                "user_name": user_name.encode("utf-8")[:32].decode("utf-8", "ignore"),
                "user_comment": user_comment.encode("utf-8")[:64].decode(
                    "utf-8", "ignore"
                ),
            },
            timeout=UPLOAD_TIMEOUT,
        )
