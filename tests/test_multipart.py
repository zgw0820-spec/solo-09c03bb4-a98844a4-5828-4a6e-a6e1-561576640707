"""Unit tests for the streaming multipart parser."""

from __future__ import annotations

import io
import unittest

from helpers import ROOT  # noqa: F401  (sys.path setup)
from app.httpd import (
    MAX_FILE_BYTES,
    ApiError,
    BodyStream,
    parse_multipart,
)


class Trickle:
    """A file-like that returns at most ``step`` bytes per read."""

    def __init__(self, data: bytes, step: int):
        self.data = data
        self.step = step
        self.pos = 0

    def read(self, n: int = -1) -> bytes:
        if self.pos >= len(self.data):
            return b""
        chunk = self.data[self.pos:self.pos + max(1, min(n, self.step))]
        self.pos += len(chunk)
        return chunk


def build(boundary: str, *parts: bytes, closing: bytes | None = None) -> bytes:
    out = bytearray()
    out += parts[0] if parts and False else b""
    for part in parts:
        out += part
    out += closing if closing is not None else f"--{boundary}--\r\n".encode()
    return bytes(out)


def file_part(boundary: str, filename: str, data: bytes,
              field: str = "files", tail: bytes = b"\r\n") -> bytes:
    return (
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode()
        + data + tail
    )


def field_part(boundary: str, name: str, value: str) -> bytes:
    return (f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n').encode()


def parse(body: bytes, step: int | None = None, **kwargs):
    if step is None:
        stream = BodyStream(io.BytesIO(body), len(body))
    else:
        stream = BodyStream(Trickle(body, step), len(body))
    return parse_multipart(stream, "multipart/form-data; boundary=sew", **kwargs)


class ParserTests(unittest.TestCase):
    def test_boundary_string_inside_content_is_data(self):
        rose = b"A--sew--B"
        plum = b"plum-content\n"
        body = build("sew",
                     field_part("sew", "base_digest", "d" * 64),
                     file_part("sew", "ROSE.PAT", rose),
                     file_part("sew", "PLUM.PAT", plum))
        fields, uploads = parse(body)
        self.assertEqual(fields["base_digest"], "d" * 64)
        self.assertEqual([u["filename"] for u in uploads],
                         ["ROSE.PAT", "PLUM.PAT"])
        self.assertEqual(uploads[0]["data"], rose)
        self.assertEqual(uploads[1]["data"], plum)

    def test_every_segmentation_gives_same_bytes(self):
        content = (b"A--sew--B\r\n--sewX not a delimiter\r\n"
                   b"tail ends with crlf\r\n")
        body = build("sew",
                     field_part("sew", "base_digest", "x"),
                     file_part("sew", "ROSE.PAT", content),
                     file_part("sew", "PLUM.PAT", b"p\n"))
        want_fields, want_uploads = parse(body)
        for step in (1, 2, 3, 5, 7, 13, 64, 4096):
            fields, uploads = parse(body, step=step)
            self.assertEqual(fields, want_fields, step)
            self.assertEqual([u["filename"] for u in uploads],
                             ["ROSE.PAT", "PLUM.PAT"], step)
            self.assertEqual(uploads[0]["data"], content, step)
            self.assertEqual(uploads[1]["data"], b"p\n", step)

    def test_trailing_newlines_preserved(self):
        for content in (b"n", b"n\n", b"n\r\n", b"n\r\n\r\n", b"\r\n"):
            body = build("sew", file_part("sew", "ROSE.PAT", content))
            _fields, uploads = parse(body)
            self.assertEqual(uploads[0]["data"], content, content)

    def test_empty_file_part(self):
        body = build("sew", file_part("sew", "ROSE.PAT", b""))
        _fields, uploads = parse(body)
        self.assertEqual(uploads[0]["data"], b"")

    def test_truncated_forms_are_rejected(self):
        good = file_part("sew", "ROSE.PAT", b"rose")
        cases = {
            "empty": b"",
            "no_boundary_at_all": b"hello world",
            "mid_first_header": b"--sew\r\nContent-Disposition: form-da",
            "mid_content": file_part("sew", "ROSE.PAT", b"rose")[:-4],
            "no_closing": good,
            "second_header": good + b"--sew\r\nContent-Disposition: filen",
            "delimiter_prefix_at_end": good + b"\r\n--sew",
            "dash_at_end": good + b"\r\n--sew-",
        }
        for label, body in cases.items():
            with self.assertRaises(ApiError, msg=label) as caught:
                parse(body)
            self.assertEqual(caught.exception.status, 400, label)
            self.assertEqual(caught.exception.code, "bad_multipart", label)

    def test_oversized_file_rejected_early(self):
        big = b"x" * (MAX_FILE_BYTES + 1)
        body = build("sew", file_part("sew", "ROSE.PAT", big))
        with self.assertRaises(ApiError) as caught:
            parse(body)
        self.assertEqual(caught.exception.code, "file_too_large")

    def test_exactly_floppy_sized_file_accepted(self):
        content = b"y" * MAX_FILE_BYTES
        body = build("sew", file_part("sew", "ROSE.PAT", content))
        _fields, uploads = parse(body)
        self.assertEqual(uploads[0]["data"], content)

    def test_oversized_file_does_not_buffer_whole_body(self):
        # 8 MiB of oversized content: the sink must refuse at the floppy
        # limit instead of accumulating the body.
        big = b"z" * (8 * 1024 * 1024)
        body = build("sew", file_part("sew", "ROSE.PAT", big))
        with self.assertRaises(ApiError) as caught:
            parse(body, step=1 << 20)
        self.assertEqual(caught.exception.code, "file_too_large")

    def test_max_files_enforced_while_parsing(self):
        parts = [file_part("sew", f"F{i}.PAT", b"x") for i in range(7)]
        with self.assertRaises(ApiError) as caught:
            parse(build("sew", *parts), max_files=6)
        self.assertEqual(caught.exception.code, "batch_size")

    def test_keep_file_filters_and_discards(self):
        huge = b"h" * (5 * 1024 * 1024)  # ignored parts are not stored
        body = build("sew",
                     file_part("sew", "JUNK.PAT", huge, field="junk"),
                     file_part("sew", "ROSE.PAT", b"rose"))
        _fields, uploads = parse(
            body, keep_file=lambda name, _fn, _i: name == "files")
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0]["data"], b"rose")

    def test_preamble_and_padding_and_epilogue(self):
        body = (b"junk preamble\r\nmore junk\r\n"
                + file_part("sew", "ROSE.PAT", b"rose").replace(
                    b"--sew\r\n", b"--sew \t \r\n", 1)
                + b"--sew--\r\nepilogue is ignored")
        _fields, uploads = parse(body)
        self.assertEqual(uploads[0]["data"], b"rose")

    def test_closing_without_trailing_crlf(self):
        body = build("sew", file_part("sew", "ROSE.PAT", b"rose"),
                     closing=b"--sew--")
        _fields, uploads = parse(body)
        self.assertEqual(uploads[0]["data"], b"rose")

    def test_filename_star_utf8(self):
        part = (
            b"--sew\r\nContent-Disposition: form-data; name=\"files\"; "
            b"filename*=utf-8''R%C3%98SE.PAT\r\n\r\nrose\r\n"
        )
        _fields, uploads = parse(build("sew", part))
        self.assertEqual(uploads[0]["filename"], "RØSE.PAT")
        self.assertEqual(uploads[0]["data"], b"rose")

    def test_huge_field_rejected(self):
        body = build("sew", field_part("sew", "base_digest", "d" * 70000))
        with self.assertRaises(ApiError) as caught:
            parse(body)
        self.assertEqual(caught.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
