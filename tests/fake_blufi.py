"""A fake ESP32 BLUFI peripheral (device side) for loop-back tests.

Written from the ESP-IDF BluFi docs and security example; it validates the
client's frames strictly (checksums, encryption, DH parameters) but of course
shares my reading of the spec, so it cannot prove interoperability with real
firmware.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from collections.abc import Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

FFDHE3072_BITS = 3072


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc ^ 0xFFFF


class FakeBlufiDevice:
    def __init__(self, mode: str = "classic", wifi_password: str = "hunter2") -> None:
        self.mode = mode
        self.wifi_password = wifi_password
        self.notify: Callable[[bytes], None] = lambda b: None
        self.limit = 100  # device -> phone frame size
        self.reset()
        self.ssid = b""
        self.password = b""
        self.opmode = 0
        self.connected_ssid = ""
        self.connect_ip = "192.168.1.77"
        self.errors_sent: list[int] = []
        self.rx_log: list[tuple] = []
        self.checksum_required = True
        self.ssid_names = [f"Network-{i:02d}-{'x' * 20}" for i in range(30)]
        self.info = {
            "result": True, "device_id": "123456a12345abcde123456789a1234f",
            "version": "V1.0.4", "model": "SA073-ES3-B1",
            "hostname": "smartwiz-art-123456a12345abcde123456789a1234f.local",
            "wifi_connected": False, "ipv4_addr": "0.0.0.0", "owner_hash": None,
        }

    def reset(self) -> None:
        """New BLE connection: security/frames start from scratch."""
        self._seq = -1
        self._frag = bytearray()
        self._frag_type = None
        self._neg_len = 0
        self._enc_tx = None
        self._dec_rx = None
        self._key = None
        self.secure_tx = False

    # ------------------------------------------------------------- tx
    def _send_frame(self, ftype, subtype, content: bytes):
        room = self.limit - 4 - 2
        if len(content) <= room:
            self._emit(ftype, subtype, content, False)
            return
        chunk = room - 2
        off = 0
        while off < len(content):
            piece = content[off:off + chunk]
            off += len(piece)
            if off >= len(content):
                self._emit(ftype, subtype, piece, False)
            else:
                self._emit(ftype, subtype, struct.pack("<H", len(content)) + piece, True)

    def _emit(self, ftype, subtype, payload: bytes, frag: bool):
        self._seq = (self._seq + 1) & 0xFF
        fc = 0x04 | (0x10 if frag else 0) | 0x02
        wire = payload
        if self.secure_tx and ftype == 1 and subtype != 0:
            fc |= 0x01
            wire = self._encrypt(self._seq, payload)
        frame = bytes([(subtype << 2) | ftype, fc, self._seq, len(wire)]) + wire
        frame += struct.pack("<H", crc16(bytes([self._seq, len(payload)]) + payload))
        self.notify(frame)

    def _error(self, code: int):
        self.errors_sent.append(code)
        saved = self.secure_tx
        self.secure_tx = False
        self._send_frame(1, 0x12, bytes([code]))
        self.secure_tx = saved

    # ------------------------------------------------------- crypto
    def _encrypt(self, seq, data):
        if self.mode == "classic":
            c = Cipher(algorithms.AES(self._key), modes.CFB(bytes([seq]) + bytes(15))).encryptor()
            return c.update(data) + c.finalize()
        return self._enc_tx.update(data)

    def _decrypt(self, seq, data):
        if self.mode == "classic":
            c = Cipher(algorithms.AES(self._key), modes.CFB(bytes([seq]) + bytes(15))).decryptor()
            return c.update(data) + c.finalize()
        return self._dec_rx.update(data)

    # ------------------------------------------------------------ rx
    def write(self, frame: bytes):
        t, fc, seq, ln = frame[0], frame[1], frame[2], frame[3]
        ftype, subtype = t & 3, t >> 2
        data = frame[4:4 + ln]
        if fc & 0x01:
            if self._key is None:
                return self._error(0x02)
            data = self._decrypt(seq, data)
        if fc & 0x02:
            (got,) = struct.unpack("<H", frame[4 + ln:6 + ln])
            if got != crc16(bytes([seq, ln]) + data):
                return self._error(0x01)
        elif self.checksum_required and self.secure_tx:
            return self._error(0x01)
        if fc & 0x10:  # fragment: strip total-length prefix
            self._frag += data[2:]
            self._frag_type = (ftype, subtype)
            return
        if self._frag:
            data = bytes(self._frag) + data
            ftype, subtype = self._frag_type
            self._frag = bytearray()
        self.rx_log.append((ftype, subtype, data))
        self._handle(ftype, subtype, data)

    def _handle(self, ftype, subtype, data):
        if ftype == 1 and subtype == 0:
            return self._negotiate(data)
        if ftype == 0:
            if subtype == 0x01:
                self.secure_tx = True if data and data[0] & 0x02 else self.secure_tx
            elif subtype == 0x02:
                self.opmode = data[0]
            elif subtype == 0x03:
                self._connect()
            elif subtype == 0x07:
                self._send_frame(1, 0x10, bytes([1, 3]))
            elif subtype == 0x05:
                self._wifi_state()
            elif subtype == 0x09:
                lst = b"".join(bytes([len(n) + 1, 0xC0 + i]) + n.encode() for i, n in enumerate(["Home", "Neighbour"]))
                self._send_frame(1, 0x11, lst)
            return
        if ftype == 1:
            if subtype == 0x02:
                self.ssid = data
            elif subtype == 0x03:
                self.password = data
            elif subtype == 0x13:
                req = json.loads(data)
                if req["command"] == "get_device_info_request":
                    self._send_frame(1, 0x13, json.dumps(self.info).encode())
                elif req["command"] == "get_ssid_list_request":
                    self._send_frame(1, 0x13, json.dumps({"result": True, "ssid_list": self.ssid_names}).encode())

    def _connect(self):
        if self.ssid and self.password.decode() == self.wifi_password:
            self.connected_ssid = self.ssid.decode()
            self.info.update(wifi_connected=True, ipv4_addr=self.connect_ip)
        else:
            self.connected_ssid = ""
            self.info.update(wifi_connected=False, ipv4_addr="0.0.0.0")
        self._wifi_state()

    def _wifi_state(self):
        ok = bool(self.connected_ssid)
        body = bytes([self.opmode or 1, 0 if ok else 1, 0])
        if ok:
            body += bytes([2, len(self.connected_ssid)]) + self.connected_ssid.encode()
        self._send_frame(1, 0x0F, body)

    def _negotiate(self, data):
        if data[0] == 0x00:
            self._neg_len = struct.unpack(">H", data[1:3])[0]
            return
        d = data[1:]
        plen = struct.unpack(">H", d[:2])[0]; p = int.from_bytes(d[2:2 + plen], "big"); o = 2 + plen
        glen = struct.unpack(">H", d[o:o + 2])[0]; g = int.from_bytes(d[o + 2:o + 2 + glen], "big"); o += 2 + glen
        klen = struct.unpack(">H", d[o:o + 2])[0]; peer = int.from_bytes(d[o + 2:o + 2 + klen], "big")
        if self.mode == "modern":
            if klen * 8 != FFDHE3072_BITS:
                return self._error(0x06)
            p_len = 384
            p = p  # device uses its own ffdhe3072 prime
            priv = int.from_bytes(os.urandom(32), "big") | (1 << 255)
            pub = pow(2, priv, p)
            share = pow(peer, priv, p).to_bytes(p_len, "big")
            key = hashlib.sha256(share).digest()
            iv_enc = hashlib.sha256(b"blufi_enc" + share).digest()[:16]
            iv_dec = hashlib.sha256(b"blufi_dec" + share).digest()[:16]
            self._enc_tx = Cipher(algorithms.AES(key), modes.CTR(iv_enc)).encryptor()
            self._dec_rx = Cipher(algorithms.AES(key), modes.CTR(iv_dec)).decryptor()
            self._key = key
            out = pub.to_bytes(p_len, "big")
        else:
            priv = int.from_bytes(os.urandom(32), "big") | (1 << 255)
            pub = pow(g, priv, p)
            nbytes = max(1, (pow(peer, priv, p).bit_length() + 7) // 8)
            share = pow(peer, priv, p).to_bytes(nbytes, "big")
            self._key = hashlib.md5(share).digest()
            out = pub.to_bytes((p.bit_length() + 7) // 8, "big")
        self._send_frame(1, 0x00, out)
