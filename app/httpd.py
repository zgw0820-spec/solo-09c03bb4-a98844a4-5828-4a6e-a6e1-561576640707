"""HTTP front end for the pattern-image workshop (stdlib only)."""

from __future__ import annotations

import base64
import io
import json
import os
import posixpath
import re
import sys
import traceback
from email.utils import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote as url_unquote
from urllib.parse import urlsplit

from .fat12 import ImageError, MAX_BATCH_FILES, STANDARD_IMAGE_SIZE
from .store import SessionNotFound, SessionStore

MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = STANDARD_IMAGE_SIZE  # 1 474 560, one floppy of pattern data
MAX_FIELD_BYTES = 64 * 1024
MAX_TOTAL_FIELD_BYTES = 256 * 1024
MAX_IMAGE_FIELD_BYTES = 2 * 1024 * 1024  # base64 of one floppy fits here
MAX_TOTAL_IMAGE_FIELD_BYTES = 3 * 1024 * 1024
MAX_HEADER_BYTES = 16 * 1024
MAX_PREAMBLE_BYTES = 64 * 1024
READ_CHUNK = 64 * 1024
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


class BodyShortRead(Exception):
    """The peer sent fewer bytes than the declared Content-Length."""


# ---------------------------------------------------------------------------
# request body parsing


class BodyStream:
    """The request body, read on demand and bounded by Content-Length.

    Only a small window is ever held in memory; :meth:`drain` consumes and
    discards whatever is left so the keep-alive connection stays in sync.
    """

    def __init__(self, rfile, length: int):
        self._rfile = rfile
        self.remaining = length

    def read(self, limit: int = READ_CHUNK) -> bytes:
        if self.remaining <= 0:
            return b""
        chunk = self._rfile.read(min(limit, self.remaining))
        if not chunk:
            raise BodyShortRead("请求体被截断")
        self.remaining -= len(chunk)
        return chunk

    def drain(self) -> None:
        while self.remaining > 0:
            self.read(1 << 20)


def _parse_disposition(value: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for match in re.finditer(r';\s*([^=;\s]+)\s*=\s*("([^"]*)"|[^;]*)', value):
        key = match.group(1).lower()
        raw = match.group(3) if match.group(3) is not None else match.group(2)
        params[key] = unquote(raw.strip())
    return params


class _FileSink:
    """Collects one uploaded file, refusing to grow past the floppy size."""

    __slots__ = ("filename", "buf")

    def __init__(self, filename: str):
        self.filename = filename
        self.buf: bytearray | None = bytearray()

    def write(self, data) -> None:
        if len(self.buf) + len(data) > MAX_FILE_BYTES:
            self.buf = None  # release what was collected; the batch is dead
            raise ApiError(
                400, "file_too_large",
                f"文件 {self.filename} 超过一张 1.44 MB 软盘容量"
                f"（{MAX_FILE_BYTES} 字节），整批未改盘")
        self.buf += data

    def value(self) -> bytes:
        return bytes(self.buf)


class _FieldSink:
    """Collects one plain form field, bounded so junk fields cannot grow."""

    __slots__ = ("field", "limit", "buf")

    def __init__(self, field: str, limit: int):
        self.field = field
        self.limit = limit
        self.buf = bytearray()

    def write(self, data) -> None:
        if len(self.buf) + len(data) > self.limit:
            raise ApiError(
                400, "bad_request",
                f"表单字段 {self.field or '(未命名)'} 超过 {self.limit} 字节上限")
        self.buf += data

    def value(self) -> bytes:
        return bytes(self.buf)


class _MultipartReader:
    """Incremental RFC 2046 multipart parser over a :class:`BodyStream`.

    A boundary only counts at the start of a line (after CRLF, or at the
    very beginning of the body) and only as a full delimiter line, so the
    boundary string may appear freely inside file content.  Part content is
    forwarded to a sink as it arrives; nothing is buffered beyond a small
    sliding window plus what the sinks choose to keep.
    """

    def __init__(self, stream: BodyStream, boundary: bytes):
        self.stream = stream
        self.delimiter = b"--" + boundary
        self.marker = b"\r\n" + self.delimiter
        self.buf = bytearray()
        self.pos = 0
        self.eof = False

    # -- low level ------------------------------------------------------
    def _read_more(self) -> None:
        chunk = self.stream.read(READ_CHUNK)
        if chunk:
            self.buf += chunk
        else:
            self.eof = True

    def _compact(self) -> None:
        if self.pos >= READ_CHUNK:
            del self.buf[:self.pos]
            self.pos = 0

    def _classify_delimiter(self, index: int):
        """Classify what follows the delimiter token at ``index``.

        Returns ``("part", end)`` / ``("close", None)`` / ``("invalid", None)``.
        Only a full delimiter line (optional transport padding, then CRLF)
        or a closing ``--`` counts; anything else means the matched bytes
        are ordinary content.
        """
        while len(self.buf) < index + 2 and not self.eof:
            self._read_more()
        avail = len(self.buf) - index
        if avail == 0:
            raise ApiError(400, "bad_multipart", "表单被截断：边界行不完整")
        first = self.buf[index]
        if first == 0x2D:  # '-'
            if avail >= 2 and self.buf[index + 1] == 0x2D:
                return "close", None
            if avail < 2:
                raise ApiError(400, "bad_multipart", "表单被截断：边界行不完整")
            return "invalid", None
        if first == 0x0D:  # '\r'
            if avail >= 2 and self.buf[index + 1] == 0x0A:
                return "part", index + 2
            if avail < 2:
                raise ApiError(400, "bad_multipart", "表单被截断：边界行不完整")
            return "invalid", None
        if first in (0x20, 0x09):  # transport padding
            j = index
            while True:
                while j < len(self.buf) and self.buf[j] in (0x20, 0x09):
                    j += 1
                if j - index > 256:
                    return "invalid", None
                if j < len(self.buf):
                    break
                if self.eof:
                    raise ApiError(400, "bad_multipart", "表单被截断：边界行不完整")
                self._read_more()
            while len(self.buf) < j + 2 and not self.eof:
                self._read_more()
            if len(self.buf) < j + 2:
                raise ApiError(400, "bad_multipart", "表单被截断：边界行不完整")
            if self.buf[j] == 0x0D and self.buf[j + 1] == 0x0A:
                return "part", j + 2
            return "invalid", None
        return "invalid", None

    # -- structure --------------------------------------------------------
    def prologue(self) -> str:
        """Skip any preamble and return the first delimiter's kind."""
        while True:
            index = self.buf.find(self.delimiter, self.pos)
            if index == -1:
                if self.eof:
                    raise ApiError(
                        400, "bad_multipart",
                        "表单被截断：找不到 multipart 起始边界")
                if len(self.buf) > MAX_PREAMBLE_BYTES:
                    raise ApiError(
                        400, "bad_multipart",
                        "multipart 起始边界缺失或前导过长")
                self._read_more()
                continue
            if index > 0 and self.buf[index - 1] != 0x0A:
                # not at the start of a line: preamble/content junk
                self.pos = index + 1
                continue
            kind, end = self._classify_delimiter(index + len(self.delimiter))
            if kind == "invalid":
                self.pos = index + 1
                continue
            if kind == "close":
                return "close"
            self.pos = end
            self._compact()
            return "part"

    def part_headers(self) -> bytes:
        """Read one part's header block (without the terminating CRLF)."""
        while len(self.buf) - self.pos < 2 and not self.eof:
            self._read_more()
        if (len(self.buf) - self.pos >= 2
                and self.buf[self.pos:self.pos + 2] == b"\r\n"):
            self.pos += 2  # a part with no headers at all
            return b""
        start = self.pos
        scan = self.pos
        while True:
            index = self.buf.find(b"\r\n\r\n", scan)
            if index != -1:
                head = bytes(self.buf[start:index])
                self.pos = index + 4
                self._compact()
                return head
            if self.eof:
                raise ApiError(
                    400, "bad_multipart", "表单被截断：分块头部不完整")
            if len(self.buf) - start > MAX_HEADER_BYTES:
                raise ApiError(400, "bad_multipart", "分块头部超过限制")
            scan = max(start, len(self.buf) - 3)
            self._read_more()

    def part_body(self, sink) -> str:
        """Stream one part's content to ``sink`` (may be None to discard).

        Returns the kind of the delimiter that ended the part.
        """
        marker = self.marker
        while True:
            index = self.buf.find(marker, self.pos)
            if index == -1:
                if self.eof:
                    raise ApiError(
                        400, "bad_multipart", "表单被截断：缺少结束边界")
                # Only the last len(marker)-1 bytes can still turn into a
                # delimiter; everything before is safe to emit.
                safe = len(self.buf) - (len(marker) - 1)
                if safe > self.pos:
                    if sink is not None:
                        sink.write(self.buf[self.pos:safe])
                    self.pos = safe
                    self._compact()
                else:
                    self._read_more()
                continue
            kind, end = self._classify_delimiter(index + len(marker))
            if kind == "invalid":
                # The CRLF belongs to the content; resume scanning after it.
                if sink is not None:
                    sink.write(self.buf[self.pos:index + 2])
                self.pos = index + 2
                self._compact()
                continue
            if sink is not None:
                sink.write(self.buf[self.pos:index])
            if kind == "close":
                self.pos = index + len(marker) + 2  # past the closing "--"
                return "close"
            self.pos = end
            self._compact()
            return "part"


def parse_multipart(body, content_type: str, keep_file=None, max_files=None,
                    max_field_bytes=MAX_FIELD_BYTES,
                    max_total_field_bytes=MAX_TOTAL_FIELD_BYTES):
    """Parse a multipart/form-data body into (fields, uploads).

    ``body`` is a :class:`BodyStream` (raw bytes are wrapped for tests).
    ``keep_file(field, filename, index)`` decides whether a file part is
    stored; other file parts are discarded without being buffered.  A form
    that ends early, or any part that exceeds its limit, raises ApiError
    with 400 and nothing is returned.
    """
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not match:
        raise ApiError(400, "bad_request", "multipart 请求缺少 boundary")
    boundary = (match.group(1) or match.group(2)).strip()
    if not boundary or len(boundary) > 200 or "\r" in boundary or "\n" in boundary:
        raise ApiError(400, "bad_request", "multipart boundary 不合法")
    try:
        delimiter = boundary.encode("latin-1")
    except UnicodeEncodeError:
        raise ApiError(400, "bad_request", "multipart boundary 不合法") from None
    if isinstance(body, (bytes, bytearray)):
        body = BodyStream(io.BytesIO(bytes(body)), len(body))
    reader = _MultipartReader(body, delimiter)
    fields: dict[str, str] = {}
    uploads: list[dict] = []
    stored = 0
    total_field_bytes = 0
    kind = reader.prologue()
    while kind == "part":
        head = reader.part_headers()
        headers: dict[str, str] = {}
        for line in head.decode("latin-1").split("\r\n"):
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
        params = _parse_disposition(headers.get("content-disposition", ""))
        filename = params.get("filename*") or params.get("filename")
        name = params.get("name", "")
        if filename is not None:
            if filename.lower().startswith("utf-8''"):
                filename = url_unquote(filename[7:], encoding="utf-8",
                                       errors="replace")
            if keep_file is None or keep_file(name, filename, stored):
                if max_files is not None and stored >= max_files:
                    raise ApiError(
                        400, "batch_size",
                        f"一次最多替换 {MAX_BATCH_FILES} 个文件，本批文件数已超过上限")
                sink = _FileSink(filename)
                kind = reader.part_body(sink)
                uploads.append({"field": name, "filename": filename,
                                "data": sink.value()})
                stored += 1
            else:
                kind = reader.part_body(None)
        else:
            sink = _FieldSink(name, max_field_bytes)
            kind = reader.part_body(sink)
            value = sink.value()
            total_field_bytes += len(value)
            if total_field_bytes > max_total_field_bytes:
                raise ApiError(400, "bad_request", "表单字段总量超过限制")
            fields[name] = value.decode("utf-8", errors="replace")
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


# base64 length of exactly MAX_FILE_BYTES data bytes
MAX_FILE_B64_CHARS = 4 * ((MAX_FILE_BYTES + 2) // 3)


# ---------------------------------------------------------------------------
# handler


class App:
    def __init__(self) -> None:
        self.store = SessionStore()

    def handle(self, method: str, path: str, headers, body):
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
    def _create_session(self, headers, body):
        content_type = headers.get("Content-Type", "")
        media_type = content_type.split(";")[0].strip().lower()
        image_bytes: bytes | None = None
        if media_type == "application/json":
            payload = _json_body(body)
            value = payload.get("image_base64")
            if not isinstance(value, str):
                raise ApiError(400, "bad_request", "缺少 image_base64 字段")
            image_bytes = _decode_base64(value, "镜像")
        elif media_type == "multipart/form-data":
            fields, uploads = parse_multipart(
                body, content_type,
                keep_file=lambda _name, _filename, index: index == 0,
                max_field_bytes=MAX_IMAGE_FIELD_BYTES,
                max_total_field_bytes=MAX_TOTAL_IMAGE_FIELD_BYTES)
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

    def _apply(self, session_id: str, headers, body):
        content_type = headers.get("Content-Type", "")
        media_type = content_type.split(";")[0].strip().lower()
        base_digest: str | None = None
        files: list[tuple[str, bytes]] = []
        if media_type == "application/json":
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
                if len(content) > MAX_FILE_B64_CHARS:
                    raise ApiError(
                        400, "file_too_large",
                        f"文件 {name} 超过一张 1.44 MB 软盘容量，整批未改盘")
                files.append((name, _decode_base64(content, f"{name} 的内容")))
        elif media_type == "multipart/form-data":
            fields, uploads = parse_multipart(
                body, content_type,
                keep_file=lambda name, _filename, _index:
                    name in ("files", "file", ""),
                max_files=MAX_BATCH_FILES)
            base_digest = fields.get("base_digest")
            for upload in uploads:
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
            if len(content) > MAX_FILE_BYTES:
                raise ApiError(
                    400, "file_too_large",
                    f"文件 {name} 超过一张 1.44 MB 软盘容量，整批未改盘")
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
    server_version = "PatternWorkshop/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _body_length(self) -> int:
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ApiError(
                    400, "bad_request",
                    "只支持按 Content-Length 收齐的请求体")
            values = self.headers.get_all("Content-Length")
            if not values:
                return 0
            if len({value.strip() for value in values}) != 1:
                raise ApiError(400, "bad_request", "Content-Length 不合法")
            try:
                size = int(values[0].strip())
            except ValueError:
                raise ApiError(400, "bad_request", "Content-Length 不合法") from None
            if size < 0:
                raise ApiError(400, "bad_request", "Content-Length 不合法")
            if size > MAX_REQUEST_BYTES:
                raise ApiError(
                    413, "request_too_large",
                    f"请求体超过 {MAX_REQUEST_BYTES // (1 << 20)} MiB 上限")
            return size
        except ApiError:
            # The body cannot be located reliably, so the connection cannot
            # be reused for another request.
            self.close_connection = True
            raise

    def _read_exactly(self, size: int) -> bytes:
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 20))
            if not chunk:
                raise BodyShortRead("请求体被截断")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _drain(self, stream: BodyStream) -> None:
        """Consume the rest of the body so the connection stays usable."""
        try:
            stream.drain()
        except (BodyShortRead, OSError):
            self.close_connection = True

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

    def _send_api_error(self, exc: ApiError) -> None:
        payload = json.dumps(
            {"code": exc.code, "error": exc.message, **exc.extra},
            ensure_ascii=False,
        ).encode()
        try:
            self._send(exc.status, "application/json; charset=utf-8", payload, {})
        except OSError:
            pass

    def _dispatch(self, method: str) -> None:
        stream: BodyStream | None = None
        try:
            length = self._body_length()
            content_type = self.headers.get("Content-Type", "")
            if (content_type.split(";")[0].strip().lower()
                    == "multipart/form-data"):
                # Streamed: oversized files are rejected while reading, so
                # peak memory stays flat no matter how large the body is.
                stream = BodyStream(self.rfile, length)
                body = stream
            else:
                body = self._read_exactly(length)
            status, out_type, payload, extra = APP.handle(
                method, self.path, self.headers, body)
            if stream is not None:
                self._drain(stream)
            self._send(status, out_type, payload, extra)
        except BodyShortRead:
            self.close_connection = True
            self._send_api_error(
                ApiError(400, "bad_request", "请求体被截断"))
        except ApiError as exc:
            if stream is not None:
                self._drain(stream)
            self._send_api_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # keep the process alive for the next batch
            traceback.print_exc()
            try:
                self._send(500, "application/json; charset=utf-8", json.dumps(
                    {"code": "internal_error",
                     "error": "服务器内部错误，当前盘未被修改"},
                    ensure_ascii=False).encode(), {})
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
