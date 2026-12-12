"""Shared helpers for the test-suite."""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import fatimg  # noqa: E402
from app import fat12  # noqa: E402

CLUSTER = fatimg.CLUSTER_SIZE


def make_files(count: int = 6, clusters: int = 2) -> list[dict]:
    names = ["ROSE.PAT", "PEONY.PAT", "PLUM.PAT", "ORCHID.PAT", "LOTUS.PAT",
             "MAPLE.PAT"]
    files = []
    for index in range(count):
        data = bytes([65 + index]) * (clusters * CLUSTER - index)
        files.append({"name": names[index], "data": data})
    return files


def entry_offsets(image: bytes) -> dict[str, int]:
    parsed = fat12.parse_image(image)
    return {entry.name: entry.offset for entry in parsed.entries}
