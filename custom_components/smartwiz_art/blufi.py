"""BLUFI (ESP32 Bluetooth provisioning) client, transport-agnostic.

Pure Python + ``cryptography``: it is given an async ``write`` callable and is
fed notification bytes, so it runs unchanged over Home Assistant's Bluetooth
stack (local adapters *and* ESPHome Bluetooth proxies).

Protocol reference: ESP-IDF "BluFi" guide + the security example. Frame layout::

    type(1) frame_ctrl(1) seq(1) data_len(1) data(data_len) [checksum(2, LE)]

Two negotiation/crypto flavours exist in the wild and the frame's firmware
version decides which one it speaks, so both are implemented:

``classic``  1024-bit DH (we send P, G, our public key), key = MD5(secret),
             AES-128-CFB128 with IV = [frame seq, 0 * 15]  (ESP-IDF <= 5.x,
             and what the vendor's pyBlufi scripts talk).
``modern``   RFC 7919 ffdhe3072, key = SHA-256(secret), AES-256-CTR with a
             persistent per-direction counter and domain-separated IVs
             (newer ESP-IDF example).

The checksum is CRC-16/GENIBUS (poly 0x1021, init/xorout 0xFFFF) over
``seq, data_len, plaintext data``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import struct
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

UUID_SERVICE = "0000ffff-0000-1000-8000-00805f9b34fb"
UUID_WRITE = "0000ff01-0000-1000-8000-00805f9b34fb"  # phone -> device
UUID_NOTIFY = "0000ff02-0000-1000-8000-00805f9b34fb"  # device -> phone

# frame type (low 2 bits)
TYPE_CTRL = 0
TYPE_DATA = 1

# control subtypes
CTRL_ACK = 0x00
CTRL_SET_SEC_MODE = 0x01
CTRL_SET_OPMODE = 0x02
CTRL_CONNECT_AP = 0x03
CTRL_DISCONNECT_AP = 0x04
CTRL_GET_WIFI_STATUS = 0x05
CTRL_DEAUTH_STA = 0x06
CTRL_GET_VERSION = 0x07
CTRL_DISCONNECT_BLE = 0x08
CTRL_GET_WIFI_LIST = 0x09

# data subtypes
DATA_NEG = 0x00
DATA_STA_BSSID = 0x01
DATA_STA_SSID = 0x02
DATA_STA_PASSWORD = 0x03
DATA_WIFI_STATE = 0x0F
DATA_VERSION = 0x10
DATA_WIFI_LIST = 0x11
DATA_ERROR = 0x12
DATA_CUSTOM = 0x13

# frame control bits
FC_ENCRYPTED = 0x01
FC_CHECKSUM = 0x02
FC_DEVICE_TO_PHONE = 0x04
FC_REQUIRE_ACK = 0x08
FC_FRAGMENT = 0x10

OPMODE_NULL = 0
OPMODE_STA = 1
OPMODE_SOFTAP = 2
OPMODE_SOFTAP_STA = 3

ERROR_TEXT = {
    0x00: "sequence error",
    0x01: "checksum error",
    0x02: "decrypt error",
    0x03: "encrypt error",
    0x04: "init security error",
    0x05: "DH malloc error",
    0x06: "DH param error",
    0x07: "read param error",
    0x08: "make public error",
    0x09: "data format error",
    0x0A: "MD5/SHA calculation error",
    0x0B: "Wi-Fi scan error",
}

SECURITY_CLASSIC = "classic"
SECURITY_MODERN = "modern"
SECURITY_MODES = (SECURITY_CLASSIC, SECURITY_MODERN)

# RFC 2409 Oakley group 2 (1024 bit, g = 2); derived + verified by tools/gen_dh_primes.py
_OAKLEY2_HEX = (
    "ffffffffffffffffc90fdaa22168c234c4c6628b80dc1cd129024e088a67cc74"
    "020bbea63b139b22514a08798e3404ddef9519b3cd3a431b302b0a6df25f1437"
    "4fe1356d6d51c245e485b576625e7ec6f44c42e9a637ed6b0bff5cb6f406b7ed"
    "ee386bfb5a899fa5ae9f24117c4b1fe649286651ece65381ffffffffffffffff"
)
# RFC 7919 ffdhe3072 (384 bytes, g = 2); verified safe prime
_FFDHE3072_HEX = (
    "ffffffffffffffffadf85458a2bb4a9aafdc5620273d3cf1d8b9c583ce2d3695"
    "a9e13641146433fbcc939dce249b3ef97d2fe363630c75d8f681b202aec4617a"
    "d3df1ed5d5fd65612433f51f5f066ed0856365553ded1af3b557135e7f57c935"
    "984f0c70e0e68b77e2a689daf3efe8721df158a136ade73530acca4f483a797a"
    "bc0ab182b324fb61d108a94bb2c8e3fbb96adab760d7f4681d4f42a3de394df4"
    "ae56ede76372bb190b07a7c8ee0a6d709e02fce1cdf7e2ecc03404cd28342f61"
    "9172fe9ce98583ff8e4f1232eef28183c3fe3b1b4c6fad733bb5fcbc2ec22005"
    "c58ef1837d1683b2c6f34a26c1b2effa886b4238611fcfdcde355b3b6519035b"
    "bc34f4def99c023861b46fc9d6e6c9077ad91d2691f7f7ee598cb0fac186d91c"
    "aefe130985139270b4130c93bc437944f4fd4452e2d74dd364f2e21e71f54bff"
    "5cae82ab9c9df69ee86d2bc522363a0dabc521979b0deada1dbf9a42d5c4484e"
    "0abcd06bfa53ddef3c1b20ee3fd59d7c25e41d2b66c62e37ffffffffffffffff"
)
OAKLEY2_P = int(_OAKLEY2_HEX, 16)
FFDHE3072_P = int(_FFDHE3072_HEX, 16)


class BlufiError(Exception):
    """Base error."""


class BlufiConnectionError(BlufiError):
    """Could not open the BLE link at all (out of range, adapter busy)."""


class BlufiTimeout(BlufiError):
    """Device did not answer in time."""


class BlufiSecurityError(BlufiError):
    """Negotiation or crypto failed (probably the wrong security flavour)."""


class BlufiDeviceError(BlufiError):
    """Device sent an error report frame."""

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(f"BLUFI error 0x{code:02x}: {ERROR_TEXT.get(code, 'unknown')}")


def crc16(data: bytes) -> int:
    """CRC-16/GENIBUS == ESP ``esp_crc16_be(0, ...)``."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc ^ 0xFFFF


# ----------------------------------------------------------------- security


class _Security:
    """Per-session crypto (no-op until negotiated)."""

    ready = False

    def encrypt(self, seq: int, data: bytes) -> bytes:  # phone -> device
        return data

    def decrypt(self, seq: int, data: bytes) -> bytes:  # device -> phone
        return data


class _ClassicSecurity(_Security):
    def __init__(self, shared_secret: bytes) -> None:
        self._key = hashlib.md5(shared_secret).digest()  # noqa: S324 (protocol)
        self.ready = True

    def _iv(self, seq: int) -> bytes:
        return bytes([seq]) + bytes(15)

    def encrypt(self, seq: int, data: bytes) -> bytes:
        enc = Cipher(algorithms.AES(self._key), modes.CFB(self._iv(seq))).encryptor()
        return enc.update(data) + enc.finalize()

    def decrypt(self, seq: int, data: bytes) -> bytes:
        dec = Cipher(algorithms.AES(self._key), modes.CFB(self._iv(seq))).decryptor()
        return dec.update(data) + dec.finalize()


class _ModernSecurity(_Security):
    def __init__(self, shared_secret: bytes) -> None:
        key = hashlib.sha256(shared_secret).digest()
        # The device's *decrypt* stream is our encrypt stream and vice versa.
        iv_to_device = hashlib.sha256(b"blufi_dec" + shared_secret).digest()[:16]
        iv_to_phone = hashlib.sha256(b"blufi_enc" + shared_secret).digest()[:16]
        self._enc = Cipher(algorithms.AES(key), modes.CTR(iv_to_device)).encryptor()
        self._dec = Cipher(algorithms.AES(key), modes.CTR(iv_to_phone)).decryptor()
        self.ready = True

    def encrypt(self, seq: int, data: bytes) -> bytes:
        return self._enc.update(data)

    def decrypt(self, seq: int, data: bytes) -> bytes:
        return self._dec.update(data)


def _int_bytes(value: int, length: int | None = None) -> bytes:
    n = length or max(1, (value.bit_length() + 7) // 8)
    return value.to_bytes(n, "big")


# ------------------------------------------------------------------ session


@dataclass
class Message:
    type: int
    subtype: int
    data: bytes


class BlufiSession:
    """One BLUFI conversation over an already-connected GATT link."""

    def __init__(
        self,
        write: Callable[[bytes], Awaitable[None]],
        *,
        mtu: int = 23,
        security: str = SECURITY_CLASSIC,
        timeout: float = 10.0,
    ) -> None:
        if security not in SECURITY_MODES:
            raise ValueError(f"unknown security mode {security!r}")
        self._write = write
        self.security_mode = security
        self.timeout = timeout
        # whole ATT payload per frame; the vendor scripts cap this at 256
        self.frame_limit = max(20, min(mtu - 3, 256))
        self._seq = -1  # our TX sequence (first frame is 0)
        self._sec: _Security = _Security()
        self._inbox: asyncio.Queue[Message] = asyncio.Queue()
        self._frag_buf: bytearray | None = None
        self._frag_head: tuple[int, int] | None = None
        self.wifi_state: dict[str, Any] | None = None
        self.last_error: BlufiDeviceError | None = None

    # -------------------------------------------------------------- framing

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFF
        return self._seq

    def _build_frame(
        self,
        ftype: int,
        subtype: int,
        payload: bytes,
        *,
        encrypt: bool,
        checksum: bool,
        fragment: bool,
        ack: bool = False,
    ) -> bytes:
        seq = self._next_seq()
        fc = 0
        if encrypt:
            fc |= FC_ENCRYPTED
        if checksum:
            fc |= FC_CHECKSUM
        if fragment:
            fc |= FC_FRAGMENT
        if ack:
            fc |= FC_REQUIRE_ACK
        wire = self._sec.encrypt(seq, payload) if encrypt else payload
        frame = bytes([(subtype << 2) | ftype, fc, seq, len(wire)]) + wire
        if checksum:
            # CRC covers seq, length and the *plaintext* data
            frame += struct.pack("<H", crc16(bytes([seq, len(payload)]) + payload))
        return frame

    async def _post(
        self,
        ftype: int,
        subtype: int,
        content: bytes = b"",
        *,
        secure: bool = True,
        checksum: bool = True,
        ack: bool = False,
    ) -> None:
        """Send ``content``, fragmenting to the frame limit."""
        encrypt = secure and self._sec.ready and ftype == TYPE_DATA
        overhead = 4 + (2 if checksum else 0)
        room = self.frame_limit - overhead
        if len(content) <= room:
            await self._write(
                self._build_frame(
                    ftype, subtype, content, encrypt=encrypt, checksum=checksum,
                    fragment=False, ack=ack,
                )
            )
            return
        chunk = room - 2  # first two bytes carry the total content length
        total = struct.pack("<H", len(content))
        offset = 0
        while offset < len(content):
            piece = content[offset : offset + chunk]
            offset += len(piece)
            last = offset >= len(content)
            if last:
                body, frag = piece, False
            else:
                body, frag = total + piece, True
            await self._write(
                self._build_frame(
                    ftype, subtype, body, encrypt=encrypt, checksum=checksum,
                    fragment=frag, ack=ack,
                )
            )
            await asyncio.sleep(0)  # let the radio breathe between writes

    # ------------------------------------------------------------ receiving

    def feed(self, frame: bytes) -> None:
        """Process one notification (call from the BLE notify callback)."""
        if len(frame) < 4:
            return
        type_byte, fc, seq, length = frame[0], frame[1], frame[2], frame[3]
        ftype, subtype = type_byte & 0x03, type_byte >> 2
        data = frame[4 : 4 + length]
        tail = frame[4 + length : 6 + length]
        if len(data) != length:
            _LOGGER.debug("Short BLUFI frame, dropping")
            return
        if fc & FC_ENCRYPTED:
            try:
                data = self._sec.decrypt(seq, data)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("BLUFI decrypt failed", exc_info=True)
                return
        if fc & FC_CHECKSUM and len(tail) == 2:
            (got,) = struct.unpack("<H", tail)
            want = crc16(bytes([seq, length]) + data)
            if got != want:
                _LOGGER.warning(
                    "BLUFI checksum mismatch (got %04x want %04x); keeping frame", got, want
                )
        if ftype == TYPE_CTRL and subtype == CTRL_ACK:
            return

        if fc & FC_FRAGMENT:
            if self._frag_buf is None:
                self._frag_buf = bytearray()
                self._frag_head = (ftype, subtype)
            self._frag_buf += data[2:]  # drop the 2-byte total length
            return
        if self._frag_buf is not None:
            data = bytes(self._frag_buf) + data
            ftype, subtype = self._frag_head or (ftype, subtype)
            self._frag_buf = None
            self._frag_head = None
        self._dispatch(Message(ftype, subtype, data))

    def _dispatch(self, msg: Message) -> None:
        if msg.type == TYPE_DATA and msg.subtype == DATA_ERROR:
            code = msg.data[0] if msg.data else 0xFF
            self.last_error = BlufiDeviceError(code)
            _LOGGER.debug("BLUFI error report 0x%02x", code)
        elif msg.type == TYPE_DATA and msg.subtype == DATA_WIFI_STATE:
            self.wifi_state = parse_wifi_state(msg.data)
        self._inbox.put_nowait(msg)

    async def _expect(self, ftype: int, subtype: int, timeout: float | None = None) -> Message:
        deadline = asyncio.get_running_loop().time() + (timeout or self.timeout)
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                if self.last_error:
                    raise self.last_error
                raise BlufiTimeout(f"No BLUFI reply (type {ftype}, subtype {subtype:#x})")
            try:
                msg = await asyncio.wait_for(self._inbox.get(), remaining)
            except asyncio.TimeoutError:
                continue
            if msg.type == ftype and msg.subtype == subtype:
                return msg
            if msg.type == TYPE_DATA and msg.subtype == DATA_ERROR:
                raise self.last_error or BlufiDeviceError(0xFF)

    # ---------------------------------------------------------- negotiation

    async def negotiate(self) -> None:
        """Diffie-Hellman key exchange, then switch both directions to secure."""
        if self.security_mode == SECURITY_CLASSIC:
            p_int, g_int, priv_bits = OAKLEY2_P, 2, 256
        else:
            p_int, g_int, priv_bits = FFDHE3072_P, 2, 320
        p_len = (p_int.bit_length() + 7) // 8
        priv = int.from_bytes(os.urandom(priv_bits // 8), "big") | (1 << (priv_bits - 1))
        pub = pow(g_int, priv, p_int)

        p_b, g_b, pub_b = _int_bytes(p_int, p_len), _int_bytes(g_int), _int_bytes(pub, p_len)
        params = (
            struct.pack(">H", len(p_b)) + p_b
            + struct.pack(">H", len(g_b)) + g_b
            + struct.pack(">H", len(pub_b)) + pub_b
        )
        # Negotiation frames are unencrypted and carry no checksum.
        await self._post(
            TYPE_DATA, DATA_NEG, bytes([0x00]) + struct.pack(">H", len(params)),
            secure=False, checksum=False,
        )
        await self._post(
            TYPE_DATA, DATA_NEG, bytes([0x01]) + params, secure=False, checksum=False
        )
        try:
            reply = await self._expect(TYPE_DATA, DATA_NEG, timeout=max(self.timeout, 20))
        except BlufiDeviceError as err:
            raise BlufiSecurityError(str(err)) from err
        except BlufiTimeout as err:
            raise BlufiSecurityError("No key-exchange reply from the frame") from err

        peer = int.from_bytes(reply.data, "big")
        if not 1 < peer < p_int - 1:
            raise BlufiSecurityError("Device sent an invalid DH public value")
        secret_int = pow(peer, priv, p_int)
        if self.security_mode == SECURITY_CLASSIC:
            self._sec = _ClassicSecurity(_int_bytes(secret_int))
        else:
            self._sec = _ModernSecurity(_int_bytes(secret_int, p_len))
        # control frames: checksum; data frames: checksum + encryption
        await self._post(TYPE_CTRL, CTRL_SET_SEC_MODE, bytes([0x13]))
        self.last_error = None

    # --------------------------------------------------------- operations

    async def get_version(self) -> str:
        await self._post(TYPE_CTRL, CTRL_GET_VERSION)
        msg = await self._expect(TYPE_DATA, DATA_VERSION)
        return ".".join(str(b) for b in msg.data)

    async def set_opmode(self, mode: int = OPMODE_STA) -> None:
        await self._post(TYPE_CTRL, CTRL_SET_OPMODE, bytes([mode]))

    async def get_wifi_status(self) -> dict[str, Any]:
        self.wifi_state = None
        await self._post(TYPE_CTRL, CTRL_GET_WIFI_STATUS)
        msg = await self._expect(TYPE_DATA, DATA_WIFI_STATE)
        return parse_wifi_state(msg.data)

    async def get_wifi_list(self) -> list[dict[str, Any]]:
        """Standard BLUFI scan (device scans, replies with RSSI + SSID)."""
        await self._post(TYPE_CTRL, CTRL_GET_WIFI_LIST)
        msg = await self._expect(TYPE_DATA, DATA_WIFI_LIST, timeout=max(self.timeout, 15))
        return parse_wifi_list(msg.data)

    async def provision_sta(self, ssid: str, password: str, *, wait: float = 40.0) -> dict[str, Any]:
        """Join ``ssid`` (empty ssid+password = forget/disconnect, as the vendor script does)."""
        self.wifi_state = None
        await self.set_opmode(OPMODE_STA)
        await self._post(TYPE_DATA, DATA_STA_SSID, ssid.encode("utf-8"))
        await self._post(TYPE_DATA, DATA_STA_PASSWORD, password.encode("utf-8"))
        await self._post(TYPE_CTRL, CTRL_CONNECT_AP)
        if not ssid:
            return {}
        msg = await self._expect(TYPE_DATA, DATA_WIFI_STATE, timeout=wait)
        return parse_wifi_state(msg.data)

    async def disconnect_wifi(self) -> None:
        await self.provision_sta("", "")

    async def disconnect_ble(self) -> None:
        try:
            await self._post(TYPE_CTRL, CTRL_DISCONNECT_BLE)
        except Exception:  # noqa: BLE001 - link may already be gone
            pass

    async def custom_json(
        self, command: str, args: Any = None, timeout: float | None = None
    ) -> dict[str, Any]:
        """Vendor custom-data API: JSON request, JSON reply."""
        request = {"command": command, "args": args, "agent": "home-assistant"}
        await self._post(TYPE_DATA, DATA_CUSTOM, json.dumps(request).encode("ascii"))
        buf = b""
        deadline = asyncio.get_running_loop().time() + (timeout or self.timeout)
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            msg = await self._expect(TYPE_DATA, DATA_CUSTOM, timeout=max(remaining, 0.1))
            buf += msg.data
            try:
                data = json.loads(buf.decode("utf-8"))
            except ValueError:
                continue  # reply split across several custom-data messages
            return data

    async def get_device_info(self) -> dict[str, Any]:
        """device_id, model, hostname, wifi state, IPv4 ... (vendor API)."""
        return await self.custom_json("get_device_info_request")

    async def get_ssid_list(self) -> list[str]:
        """Networks the *frame* can see (vendor API, deduplicated, strongest unknown)."""
        data = await self.custom_json("get_ssid_list_request", timeout=max(self.timeout, 15))
        names = data.get("ssid_list") or []
        seen: list[str] = []
        for name in names:
            if name and name not in seen:
                seen.append(name)
        return seen


def parse_wifi_state(data: bytes) -> dict[str, Any]:
    """opmode, sta connection state (0 = connected), softap clients, then TLVs."""
    if len(data) < 3:
        return {}
    out: dict[str, Any] = {
        "opmode": data[0],
        "sta_connected": data[1] == 0,
        "softap_clients": data[2],
    }
    i = 3
    while i + 2 <= len(data):
        t, ln = data[i], data[i + 1]
        val = data[i + 2 : i + 2 + ln]
        i += 2 + ln
        if t == DATA_STA_BSSID:
            out["bssid"] = ":".join(f"{b:02x}" for b in val)
        elif t == DATA_STA_SSID:
            out["ssid"] = val.decode("utf-8", "replace")
        elif t == 0x14:
            out["max_reconnect_s"] = int.from_bytes(val, "little")
        elif t == 0x15:
            out["end_reason"] = int.from_bytes(val, "little")
        elif t == 0x16:
            out["end_rssi"] = int.from_bytes(val, "little", signed=True)
    return out


def parse_wifi_list(data: bytes) -> list[dict[str, Any]]:
    out = []
    i = 0
    while i < len(data):
        ln = data[i]
        if ln < 1 or i + 1 + ln > len(data):
            break
        rssi = struct.unpack("b", data[i + 1 : i + 2])[0]
        out.append({"ssid": data[i + 2 : i + 1 + ln].decode("utf-8", "replace"), "rssi": rssi})
        i += 1 + ln
    return sorted(out, key=lambda n: -n["rssi"])
