"""Regenerate the sample floppy images shipped in ``samples/``.

Run from the repository root::

    python3 -I tools/make_samples.py

The ``bad-*`` images are intentionally malformed one way each, so the web
service can be exercised against every rejection path.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import fatimg  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")


def pattern(tag: str, clusters: int) -> bytes:
    body = (f"PATTERN {tag} ".encode("ascii") * 400)
    size = clusters * fatimg.CLUSTER_SIZE - 17
    return body[:size]


def write(name: str, data: bytes) -> None:
    with open(os.path.join(SAMPLES, name), "wb") as handle:
        handle.write(data)
    print(f"{name}: {len(data)} bytes")


def normal() -> None:
    files = [
        {"name": "ROSE.PAT", "data": pattern("ROSE", 1)},
        {"name": "PEONY.PAT", "data": pattern("PEONY", 3)},
        {"name": "PLUM.PAT", "data": pattern("PLUM", 2)},
        {"name": "ORCHID.PAT", "data": pattern("ORCHID", 4)},
        {"name": "LOTUS.PAT", "data": pattern("LOTUS", 1)},
        {"name": "MAPLE.PAT", "data": pattern("MAPLE", 5)},
    ]
    write("good.img", bytes(fatimg.build_image(files)))


def fragmented() -> None:
    """Good image whose free space is split by scattered pattern files."""
    files = [
        {"name": "ROSE.PAT", "data": pattern("ROSE", 2), "clusters": [2, 7]},
        {"name": "PEONY.PAT", "data": pattern("PEONY", 1), "clusters": [3]},
        {"name": "PLUM.PAT", "data": pattern("PLUM", 2), "clusters": [4, 9]},
        {"name": "ORCHID.PAT", "data": pattern("ORCHID", 1), "clusters": [5]},
        {"name": "LOTUS.PAT", "data": pattern("LOTUS", 2), "clusters": [6, 11]},
        {"name": "MAPLE.PAT", "data": pattern("MAPLE", 1), "clusters": [8]},
    ]
    write("good-fragmented.img", bytes(fatimg.build_image(files)))


def truncated() -> None:
    image = fatimg.build_image([{"name": "ROSE.PAT", "data": pattern("ROSE", 2)}])
    write("bad-truncated.img", bytes(image)[: 1474560 - 4096])


def bad_signature() -> None:
    image = fatimg.build_image(
        [{"name": "ROSE.PAT", "data": pattern("ROSE", 2)}], boot_signature=0x0000)
    write("bad-boot-signature.img", bytes(image))


def fat_mismatch() -> None:
    image = fatimg.build_image([
        {"name": "ROSE.PAT", "data": pattern("ROSE", 2)},
        {"name": "PLUM.PAT", "data": pattern("PLUM", 2)},
    ])
    fatimg.set_fat(image, 4, 0x003, which=1)
    write("bad-fat-mismatch.img", bytes(image))


def size_misreport() -> None:
    image = fatimg.build_image([
        {"name": "ROSE.PAT", "data": pattern("ROSE", 1), "size_override": 900000},
        {"name": "PLUM.PAT", "data": pattern("PLUM", 2)},
    ])
    write("bad-size-misreport.img", bytes(image))


def cluster_crossover() -> None:
    image = fatimg.build_image([
        {"name": "ROSE.PAT", "data": pattern("ROSE", 2), "clusters": [2, 3]},
        {"name": "PLUM.PAT", "data": pattern("PLUM", 2), "clusters": [3, 4]},
    ])
    write("bad-cluster-crossover.img", bytes(image))


def cluster_loop() -> None:
    image = fatimg.build_image([
        {"name": "ROSE.PAT", "data": pattern("ROSE", 3), "clusters": [2, 3, 4]},
    ])
    fatimg.set_fat(image, 4, 2)
    write("bad-cluster-loop.img", bytes(image))


def cluster_out_of_range() -> None:
    image = fatimg.build_image([
        {"name": "ROSE.PAT", "data": pattern("ROSE", 2), "clusters": [2, 3]},
    ])
    fatimg.set_fat(image, 3, 0xFEE)
    write("bad-cluster-out-of-range.img", bytes(image))


def main() -> None:
    os.makedirs(SAMPLES, exist_ok=True)
    for make in (normal, fragmented, truncated, bad_signature, fat_mismatch,
                 size_misreport, cluster_crossover, cluster_loop,
                 cluster_out_of_range):
        make()


if __name__ == "__main__":
    main()
