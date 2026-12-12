"""End-to-end HTTP tests against a real in-process server."""

from __future__ import annotations

import base64
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from helpers import CLUSTER, fat12, fatimg, make_files
import app.httpd as httpd


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), httpd.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, path, data=None, content_type=None, method=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, error.read(), dict(error.headers)

    def upload(self, image: bytes):
        body = json.dumps(
            {"image_base64": base64.b64encode(image).decode()}).encode()
        status, payload, _ = self.request(
            "/api/sessions", body, "application/json")
        return status, json.loads(payload)

    def apply(self, session, digest, files):
        body = json.dumps({
            "base_digest": digest,
            "files": [{"name": name, "content_base64": base64.b64encode(data).decode()}
                      for name, data in files],
        }).encode()
        status, payload, _ = self.request(
            f"/api/sessions/{session}/apply", body, "application/json")
        return status, json.loads(payload)

    # ------------------------------------------------------------------
    def test_static_page(self):
        status, payload, headers = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("制盘", payload.decode())
        status, payload, _ = self.request("/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"applyBatch", payload)

    def test_health(self):
        status, payload, _ = self.request("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {"ok": True})

    def test_full_round_trip(self):
        image = bytes(fatimg.build_image(make_files()))
        status, listing = self.upload(image)
        self.assertEqual(status, 201, listing)
        session, digest = listing["session_id"], listing["digest"]

        status, result = self.apply(session, digest, [
            ("ROSE.PAT", b"new rose"),
            ("MAPLE.PAT", b"new maple" * 100),
        ])
        self.assertEqual(status, 200, result)
        self.assertEqual(sorted(result["replaced"]), ["MAPLE.PAT", "ROSE.PAT"])

        status, payload, headers = self.request(f"/api/sessions/{session}/image")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload), 1474560)
        self.assertEqual(headers.get("X-Image-SHA256"), result["digest"])

        parsed = fat12.parse_image(payload)
        self.assertEqual(parsed.entry_by_name("ROSE.PAT").slot, 0)
        self.assertEqual(parsed.entry_by_name("MAPLE.PAT").slot, 5)
        self.assertEqual(parsed.read_entry_data(parsed.entry_by_name("ROSE.PAT")),
                         b"new rose")
        self.assertEqual(parsed.read_entry_data(parsed.entry_by_name("MAPLE.PAT")),
                         b"new maple" * 100)
        offset = parsed.fat_offset
        size = parsed.fat_size_bytes
        self.assertEqual(payload[offset:offset + size],
                         payload[offset + size:offset + 2 * size])

    def test_reject_target_changed(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        session, base = listing["session_id"], listing["digest"]
        self.assertEqual(self.apply(session, base, [("ROSE.PAT", b"one")])[0], 200)
        status, body = self.apply(session, base, [("ROSE.PAT", b"two")])
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "target_changed")

    def test_two_people_different_patterns(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        session, base = listing["session_id"], listing["digest"]
        status, first = self.apply(session, base, [("ROSE.PAT", b"rose2")])
        self.assertEqual(status, 200)
        status, second = self.apply(session, base, [("PLUM.PAT", b"plum2")])
        self.assertEqual(status, 200, second)

    def test_bad_images_are_rejected_with_reason(self):
        cases = {
            "truncated": bytes(fatimg.build_image(make_files(1)))[:-100],
            "bad_boot_signature": bytes(
                fatimg.build_image(make_files(1), boot_signature=0)),
            "fat_mismatch": bytes(self._fat_mismatch()),
            "size_misreport": bytes(self._size_lie()),
            "cluster_crossover": bytes(self._crossover()),
            "cluster_loop": bytes(self._loop()),
            "cluster_out_of_range": bytes(self._out_of_range()),
        }
        for expected, image in cases.items():
            status, body = self.upload(image)
            self.assertEqual(status, 422, (expected, body))
            self.assertEqual(body["code"], expected)
            self.assertTrue(body["error"])

    def test_bad_upload_keeps_existing_disk(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        session = listing["session_id"]
        before = self.request(f"/api/sessions/{session}/image")[1]
        status, body = self.upload(b"\x00" * 1474560)
        self.assertEqual(status, 422)
        after = self.request(f"/api/sessions/{session}/image")[1]
        self.assertEqual(before, after)
        self.assertEqual(
            self.request(f"/api/sessions/{session}/image")[2]["X-Image-SHA256"],
            listing["digest"])

    def test_no_space_keeps_disk(self):
        # Every other cluster is held by one large pattern file, so free
        # space consists of isolated single clusters only.  Replacing the
        # one-cluster ROSE.PAT with a two-cluster file cannot succeed, even
        # though both its old cluster and many others are free.
        files = [
            {"name": "ROSE.PAT", "data": b"r" * CLUSTER, "clusters": [2]},
            {"name": "BIG.PAT", "data": b"x" * 64,
             "clusters": list(range(3, 2849, 2))},
        ]
        image = bytes(fatimg.build_image(files))
        listing = self.upload(image)[1]
        session, digest = listing["session_id"], listing["digest"]
        status, body = self.apply(session, digest, [("ROSE.PAT", b"z" * 2 * CLUSTER)])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["code"], "no_space")
        _status, payload, headers = self.request(f"/api/sessions/{session}/image")
        self.assertEqual(headers["X-Image-SHA256"], digest)

    def test_batch_over_six_rejected(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        files = [(f["name"], b"x") for f in make_files()] + [("ROSE.PAT", b"y")]
        status, body = self.apply(listing["session_id"], listing["digest"], files)
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "batch_size")

    def test_empty_upload_rejected(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        status, body = self.apply(listing["session_id"], listing["digest"],
                                  [("ROSE.PAT", b"")])
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "empty_file")

    def test_unknown_target_rejected(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        status, body = self.apply(listing["session_id"], listing["digest"],
                                  [("GHOST.PAT", b"x")])
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "unknown_target")

    def test_missing_session(self):
        status, body = self.apply("nope", "0" * 64, [("ROSE.PAT", b"x")])
        self.assertEqual(status, 404)
        self.assertEqual(body["code"], "session_not_found")

    def test_multipart_round_trip(self):
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        session, digest = listing["session_id"], listing["digest"]
        boundary = "----testboundary1234"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="base_digest"\r\n\r\n{digest}\r\n'.encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="files"; filename="ROSE.PAT"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + b"multipart rose\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        status, payload, _ = self.request(
            f"/api/sessions/{session}/apply", b"".join(parts),
            f"multipart/form-data; boundary={boundary}")
        self.assertEqual(status, 200, payload)
        _s, image, _h = self.request(f"/api/sessions/{session}/image")
        parsed = fat12.parse_image(image)
        self.assertEqual(parsed.read_entry_data(parsed.entry_by_name("ROSE.PAT")),
                         b"multipart rose")

    def test_repeated_bad_uploads_do_not_leak(self):
        bad = b"\x00" * 1474560
        for _ in range(20):
            status, _body = self.upload(bad)
            self.assertEqual(status, 422)
        listing = self.upload(bytes(fatimg.build_image(make_files())))[1]
        self.assertEqual(self.apply(listing["session_id"], listing["digest"],
                                    [("ROSE.PAT", b"still works")])[0], 200)

    def test_pages_do_not_crash_on_garbage_requests(self):
        status, _payload, _h = self.request(
            "/api/sessions", b"not json", "application/json")
        self.assertEqual(status, 400)
        status, _payload, _h = self.request(
            "/api/sessions/../../etc/passwd")
        self.assertEqual(status, 404)
        status, _payload, _h = self.request("/static/../app/httpd.py")
        self.assertEqual(status, 404)

    # -- bad image builders ---------------------------------------------
    def _fat_mismatch(self):
        image = fatimg.build_image(make_files(2))
        fatimg.set_fat(image, 3, 0x004, which=1)
        return image

    def _size_lie(self):
        files = make_files(1)
        files[0]["size_override"] = 900000
        return fatimg.build_image(files)

    def _crossover(self):
        files = make_files(2)
        files[0]["clusters"] = [2, 3]
        files[1]["clusters"] = [3, 4]
        return fatimg.build_image(files)

    def _loop(self):
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 2)
        return image

    def _out_of_range(self):
        image = fatimg.build_image(make_files(1))
        fatimg.set_fat(image, 2, 0xFEE)
        return image


if __name__ == "__main__":
    unittest.main()
