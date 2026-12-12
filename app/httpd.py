"""HTTP front end for the pattern-image workshop (stdlib only)."""

from __future__ import annotations

import base64
import json
import os
import posixpath
import re
import sys
import traceback
from email.utils import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .fat12 import ImageError, MAX_BATCH_FILES
from .store import SessionNotFound, SessionStore

MAX_REQUEST_BYTES = 32 * 1024 * 1024
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# request body parsing


def _parse_disposition(value: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for match in re.finditer(r';\s*([^=;\s]+)\s*=\s*("([^"]*)"|[^;]*)', value):
        key = match.group(1).lower()
        raw = match.group(3) if match.group(3) is not None else match.group(2)
        params[key] = unquote(raw.strip())
    return params


def parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], list[dict]]:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not match:
        raise ApiError(400, "bad_request", "multipart 请求缺少 boundary")
    boundary = (match.group(1) or match.group(2)).strip()
    delimiter = b"--" + boundary.encode("latin-1")
    fields: dict[str, str] = {}
    uploads: list[dict] = []
    for chunk in body.split(delimiter)[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        head, sep, content = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers: dict[str, str] = {}
        for line in head.decode("latin-1").split("\r\n"):
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        params = _parse_disposition(disposition)
        filename = params.get("filename*") or params.get("filename")
        name = params.get("name", "")
        if filename is not None:
            if filename.lower().startswith("utf-8''"):
                filename = unquote(filename[7:], encoding="utf-8", errors="replace")
            uploads.append({"field": name, "filename": filename, "data": content})
        else:
            fields[name] = content.decode("utf-8", errors="replace")
    return fields, uploads


def _json_body(body: bytes) -> dict:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(400, "bad_request", f"请求不是合法 JSON：{exc}") from None
    if not isinstance(payload, dict):
        raise ApiError(400, "bad_request", "请求 JSON 必须是对象")
    return payload


def _decode_base64(value: str, label: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, base64.binascii.Error):
        raise ApiError(400, "bad_request", f"{label} 不是合法 base64") from None


# ---------------------------------------------------------------------------
# handler


class App:
    def __init__(self) -> None:
        self.store = SessionStore()

    def handle(self, method: str, path: str, headers, body: bytes):
        """Return (status, content_type, payload, extra_headers)."""
        parts = [p for p in urlsplit(path).path.split("/") if p]
        if method == "GET" and not parts:
            return self._static("index.html")
        if method == "GET" and parts[0] == "healthz":
            return 200, "application/json", json.dumps({"ok": True}).encode(), {}
        if len(parts) >= 2 and parts[0] == "api" and parts[1] == "sessions":
            if len(parts) == 2:
                if method != "POST":
                    raise ApiError(405, "method_not_allowed", "请使用 POST 上传镜像")
                return self._create_session(headers, body)
            session_id = parts[2]
            if len(parts) == 3:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "请使用 GET 查看目录")
                return self._session_listing(session_id)
            action = parts[3]
            if action == "apply" and method == "POST":
                return self._apply(session_id, headers, body)
            if action == "image" and method == "GET":
                return self._download(session_id)
            raise ApiError(404, "not_found", "接口不存在")
        if method == "GET" and parts and parts[0] == "static":
            return self._static(posixpath.basename(parts[-1]))
        raise ApiError(404, "not_found", "接口不存在")

    # -- endpoints ------------------------------------------------------
    def _create_session(self, headers, body: bytes):
        content_type = headers.get("Content-Type", "")
        image_bytes: bytes | None = None
        if content_type.startswith("application/json"):
            payload = _json_body(body)
            value = payload.get("image_base64")
            if not isinstance(value, str):
                raise ApiError(400, "bad_request", "缺少 image_base64 字段")
            image_bytes = _decode_base64(value, "镜像")
        elif content_type.startswith("multipart/form-data"):
            fields, uploads = parse_multipart(body, content_type)
            if uploads:
                image_bytes = uploads[0]["data"]
            elif "image_base64" in fields:
                image_bytes = _decode_base64(fields["image_base64"], "镜像")
        else:
            image_bytes = body
        if image_bytes is None:
            raise ApiError(400, "bad_request", "没有收到镜像文件")
        try:
            listing = self.store.create(image_bytes)
        except ImageError as exc:
            raise ApiError(422, exc.code, exc.message) from None
        return 201, "application/json", json.dumps(
            listing, ensure_ascii=False).encode(), {}

    def _session_listing(self, session_id: str):
        try:
            listing = self.store.listing(session_id)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "制盘会话不存在或已过期") from None
        return 200, "application/json", json.dumps(
            listing, ensure_ascii=False).encode(), {}

    def _apply(self, session_id: str, headers, body: bytes):
        content_type = headers.get("Content-Type", "")
        base_digest: str | None = None
        files: list[tuple[str, bytes]] = []
        if content_type.startswith("application/json"):
            payload = _json_body(body)
            base_digest = payload.get("base_digest")
            items = payload.get("files")
            if not isinstance(items, list) or not items:
                raise ApiError(400, "bad_request", "files 必须是非空数组")
            for item in items:
                if not isinstance(item, dict):
                    raise ApiError(400, "bad_request", "files 元素必须是对象")
                name = item.get("name")
                content = item.get("content_base64")
                if not isinstance(name, str) or not isinstance(content, str):
                    raise ApiError(400, "bad_request", "文件项需要 name 与 content_base64")
                files.append((name, _decode_base64(content, f"{name} 的内容")))
        elif content_type.startswith("multipart/form-data"):
            fields, uploads = parse_multipart(body, content_type)
            base_digest = fields.get("base_digest")
            for upload in uploads:
                if upload["field"] not in ("files", "file", ""):
                    continue
                files.append((upload["filename"], upload["data"]))
        else:
            raise ApiError(
                400, "bad_request",
                "请使用 multipart/form-data 或 application/json 提交替换文件",
            )
        if not files:
            raise ApiError(400, "bad_request", "没有收到任何替换文件")
        if len(files) > MAX_BATCH_FILES:
            raise ApiError(
                400, "batch_size",
                f"一次最多替换 {MAX_BATCH_FILES} 个文件，收到 {len(files)} 个",
            )
        for name, content in files:
            if not name:
                raise ApiError(400, "invalid_name", "上传文件缺少文件名")
            if len(content) == 0:
                raise ApiError(400, "empty_file", f"文件 {name} 内容为空")
            if len(content) > 1474560:
                raise ApiError(400, "file_too_large", f"文件 {name} 超过一张 1.44 MB 软盘容量")
        try:
            image, result = self.store.apply(session_id, base_digest, files)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "制盘会话不存在或已过期") from None
        except ImageError as exc:
            extra = {}
            try:
                extra["digest"] = self.store.listing(session_id)["digest"]
            except SessionNotFound:
                pass
            raise ApiError(409, exc.code, exc.message, extra) from None
        result["image_url"] = f"/api/sessions/{session_id}/image"
        return 200, "application/json", json.dumps(
            result, ensure_ascii=False).encode(), {}

    def _download(self, session_id: str):
        try:
            image, digest = self.store.image(session_id)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "制盘会话不存在或已过期") from None
        return 200, "application/octet-stream", image, {
            "Content-Disposition": 'attachment; filename="patterns.img"',
            "X-Image-SHA256": digest,
        }

    def _static(self, filename: str):
        if filename not in ("index.html", "app.js", "style.css"):
            raise ApiError(404, "not_found", "文件不存在")
        path = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(path):
            raise ApiError(404, "not_found", "文件不存在")
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
        }[os.path.splitext(filename)[1]]
        with open(path, "rb") as handle:
            return 200, content_type, handle.read(), {}


APP = App()


class Handler(BaseHTTPRequestHandler):
    server_version = "PatternWorkshop/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if length is None:
            return b""
        try:
            size = int(length)
        except ValueError:
            raise ApiError(400, "bad_request", "Content-Length 不合法") from None
        if size < 0 or size > MAX_REQUEST_BYTES:
            raise ApiError(413, "request_too_large", "请求体过大")
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 20))
            if not chunk:
                raise ApiError(400, "bad_request", "请求体被截断")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _send(self, status: int, content_type: str, payload: bytes,
              extra_headers: dict) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self, method: str) -> None:
        try:
            body = self._read_body()
            status, content_type, payload, extra = APP.handle(
                method, self.path, self.headers, body)
            self._send(status, content_type, payload, extra)
        except ApiError as exc:
            payload = json.dumps(
                {"code": exc.code, "error": exc.message, **exc.extra},
                ensure_ascii=False,
            ).encode()
            self._send(exc.status, "application/json; charset=utf-8", payload, {})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # keep the process alive for the next batch
            traceback.print_exc()
            payload = json.dumps(
                {"code": "internal_error", "error": "服务器内部错误，当前盘未被修改"},
                ensure_ascii=False,
            ).encode()
            try:
                self._send(500, "application/json; charset=utf-8", payload, {})
            except OSError:
                pass

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Pattern image workshop listening on http://0.0.0.0:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
