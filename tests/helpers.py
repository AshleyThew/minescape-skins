"""Shared fixtures: throwaway skin trees, and a stand-in for the MineSkin API on localhost."""

import base64
import email.parser
import hashlib
import io
import json
import random
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
POSES = FIXTURES / "poses.json"


def skin_png(seed, size=(64, 64), corner=None):
    """A deterministic noisy skin. `corner` sets pixel (0,0) (and (1,0)) to that RGBA."""
    rnd = random.Random(seed)
    im = Image.new("RGBA", size)
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256), rnd.choice((0, 255)))
                for _ in range(size[0] * size[1])])
    if corner is not None:
        im.putpixel((0, 0), corner)
        im.putpixel((1, 0), corner)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class SkinTree:
    """A temporary repository root: skins/<region>/<file> plus posed.json."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="skins-test-")
        self.root = Path(self._tmp.name)
        self.skins = self.root / "skins"
        self.skins.mkdir()
        self.list = self.root / "posed.json"

    def add(self, relpath, data=None, seed=None):
        path = self.skins / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if data is not None else skin_png(seed if seed is not None else relpath))
        return path

    def remove(self, relpath):
        (self.skins / relpath).unlink()

    def move(self, src, dst):
        target = self.skins / dst
        target.parent.mkdir(parents=True, exist_ok=True)
        (self.skins / src).rename(target)

    def posed(self, mapping, raw=None):
        self.list.write_text(raw if raw is not None else json.dumps({"skins": mapping}, indent=2), encoding="utf-8")

    def cleanup(self):
        self._tmp.cleanup()


class FakeMineSkin:
    """
    Enough of MineSkin v2 for upload.Client: /me, POST /queue (a job), GET /queue/<id>.

    Records every upload (name, variant, image bytes). After `quota` uploads in the current
    window it answers 429 with an hour's Retry-After, as a key does whose hour was partly
    spent elsewhere (its /me still advertises 100 an hour).
    """

    def __init__(self, quota=100):
        self.quota = quota
        self.uploads = []
        self.window = 0
        self.jobs = {}
        # Errors the next jobs fail with, one each, before any completes.
        self.failures = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, headers=None):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if not self.headers.get("Authorization", "").startswith("Bearer "):
                    return self._send(401, {"errors": [{"code": "unauthorized", "message": "no key"}]})
                if self.path == "/v2/me":
                    return self._send(200, {"grants": {"delay": 0, "per_minute": 6000, "per_hour": 100}})
                if self.path.startswith("/v2/queue/"):
                    job = fake.jobs.get(self.path.rsplit("/", 1)[1])
                    if job is None:
                        return self._send(404, {"errors": [{"code": "not_found", "message": "job"}]})
                    if "errors" in job:
                        return self._send(200, {"job": {"status": "failed"}, "errors": job["errors"]})
                    return self._send(200, {"job": {"status": "completed"}, "skin": job})
                return self._send(404, {})

            def do_POST(self):
                if self.path != "/v2/queue":
                    return self._send(404, {})
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                msg = email.parser.BytesParser().parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                fields = {}
                for part in msg.get_payload():
                    fields[part.get_param("name", header="content-disposition")] = part.get_payload(decode=True)
                with fake.lock:
                    if fake.window >= fake.quota:
                        return self._send(429, {"errors": [{"code": "rate_limit", "message": "hourly"}]},
                                          {"Retry-After": "3600"})
                    fake.window += 1
                    image = fields["file"]
                    variant = fields["variant"].decode()
                    name = fields["name"].decode()
                    fake.uploads.append({"name": name, "variant": variant, "image": image})
                    digest = hashlib.sha256(image).hexdigest()
                    skin = {"SKIN": {"url": "http://textures.minecraft.net/texture/" + digest}}
                    if variant == "slim":
                        skin["SKIN"]["metadata"] = {"model": "slim"}
                    value = base64.b64encode(json.dumps({"textures": skin}).encode()).decode()
                    job_id = "job" + str(len(fake.uploads))
                    if fake.failures:
                        fake.jobs[job_id] = {"errors": [fake.failures.pop(0)]}
                        return self._send(200, {"job": {"id": job_id, "status": "waiting"}})
                    fake.jobs[job_id] = {"texture": {"data": {"value": value, "signature": "sig-" + digest[:16]}}}
                return self._send(200, {"job": {"id": job_id, "status": "waiting"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1]) + "/v2"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def reset_window(self):
        self.window = 0

    def names(self):
        return [u["name"] for u in self.uploads]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
