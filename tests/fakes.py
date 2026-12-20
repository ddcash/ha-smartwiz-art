"""Fake frame + fake Immich servers used by the offline tests."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import struct

from aiohttp import web
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

SIGNATURE_HEADER = "X-SmartWizArt-Signature"

DEVICE_ID = "123456a12345abcde123456789a1234f"  # 32 chars


class FakeFrame:
    """Implements the frame side of the protocol, verifying everything."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.app_pub = None
        self.received_images: list[dict] = []
        self.upload_event_types: list = []
        self.displayed: list[dict] = []

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        sig = base64.b64decode(request.headers[SIGNATURE_HEADER])
        payload = json.loads(body)
        cmd = payload["command"]
        if cmd == "device_register_request":
            self.app_pub = serialization.load_der_public_key(
                base64.b64decode(payload["public_key"])
            )
        assert self.app_pub is not None, "not registered"
        self.app_pub.verify(sig, body, asym_padding.PKCS1v15(), hashes.SHA256())

        resp = {
            "request_id": payload["request_id"],
            "response_utc": "2026-01-01T00:00:00Z",
            "response": cmd.replace("_request", ""),
            "result": True,
        }
        if cmd == "device_register_request":
            resp["public_key"] = base64.b64encode(
                self.key.public_key().public_bytes(
                    serialization.Encoding.DER,
                    serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            ).decode()
        elif cmd == "get_device_status_request":
            resp.update(
                device_id=DEVICE_ID,
                device_name="Art Frame",
                model="SA073-ES3-B1",
                battery_status={"charge": True, "voltage": 4100, "level": 90},
            )
        elif cmd == "image_upload_request":
            self.upload_event_types.append(payload.get("display_event_type"))
            raw = base64.b64decode(payload["contents"])
            assert raw[:4] == b"S6SA"
            (image_id,) = struct.unpack("<I", raw[4:8])
            block2 = self.key.decrypt(raw[8:264], asym_padding.PKCS1v15())
            aes_key, sha = block2[:32], block2[32:64]
            x, y, w, h = struct.unpack("<HHHH", block2[64:72])
            caption = block2[72:136].rstrip(b"\x00").decode()
            orientation = block2[136]
            dec = Cipher(
                algorithms.AES(aes_key), modes.CBC(DEVICE_ID[16:].encode())
            ).decryptor()
            padded = dec.update(raw[264:]) + dec.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            image = unpadder.update(padded) + unpadder.finalize()
            assert hashlib.sha256(image).digest() == sha
            self.received_images.append(
                dict(image=image, w=w, h=h, caption=caption, orientation=orientation)
            )
            resp["file"] = f"image_{len(self.received_images) - 1}"
        elif cmd == "display_request":
            self.displayed.append(payload)
        return web.json_response(resp)




def make_jpeg(color=(200, 60, 20), size=(640, 360)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


class FakeImmich:
    """Just enough of the Immich REST API."""

    def __init__(self) -> None:
        self.assets = {
            "a1": {"id": "a1", "type": "IMAGE", "originalFileName": "beach.jpg",
                   "fileCreatedAt": "2024-01-01T00:00:00Z"},
            "a2": {"id": "a2", "type": "IMAGE", "originalFileName": "forest.jpg",
                   "fileCreatedAt": "2025-01-01T00:00:00Z"},
            "v1": {"id": "v1", "type": "VIDEO", "originalFileName": "clip.mp4"},
        }
        self.album_members = {"alb1": ["a1", "a2", "v1"], "alb2": []}
        self.uploads: list[dict] = []
        self.api_keys_seen: set[str] = set()

    def _auth(self, request: web.Request) -> None:
        key = request.headers.get("x-api-key", "")
        self.api_keys_seen.add(key)
        if key != "good-key":
            raise web.HTTPUnauthorized()

    def app(self) -> web.Application:
        app = web.Application()
        r = app.router
        r.add_get("/api/albums", self.albums)
        r.add_get("/api/albums/{id}", self.album)
        r.add_put("/api/albums/{id}/assets", self.album_add)
        r.add_get("/api/assets/{id}", self.asset)
        r.add_get("/api/assets/{id}/thumbnail", self.thumb)
        r.add_post("/api/assets", self.upload)
        r.add_get("/img.jpg", self.plain_image)
        return app

    async def plain_image(self, request):
        return web.Response(body=make_jpeg((20, 120, 200)), content_type="image/jpeg")

    async def albums(self, request):
        self._auth(request)
        return web.json_response([
            {"id": "alb1", "albumName": "Holiday", "assetCount": 3},
            {"id": "alb2", "albumName": "Empty", "assetCount": 0},
        ])

    async def album(self, request):
        self._auth(request)
        ids = self.album_members[request.match_info["id"]]
        return web.json_response({"id": request.match_info["id"], "assets": [self.assets[i] for i in ids]})

    async def album_add(self, request):
        self._auth(request)
        body = await request.json()
        self.album_members[request.match_info["id"]].extend(body["ids"])
        return web.json_response([{"id": i, "success": True} for i in body["ids"]])

    async def asset(self, request):
        self._auth(request)
        return web.json_response(self.assets[request.match_info["id"]])

    async def thumb(self, request):
        self._auth(request)
        assert request.query.get("size") == "preview"
        return web.Response(body=make_jpeg(), content_type="image/jpeg")

    async def upload(self, request):
        self._auth(request)
        reader = await request.multipart()
        fields = {}
        async for part in reader:
            fields[part.name] = (part.filename, await part.read())
        new_id = f"up{len(self.uploads) + 1}"
        self.assets[new_id] = {"id": new_id, "type": "IMAGE", "originalFileName": fields["assetData"][0]}
        self.uploads.append(fields)
        return web.json_response({"id": new_id, "status": "created"})


async def serve(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"127.0.0.1:{port}"
