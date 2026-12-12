"""Builder for standard 1.44 MB FAT12 floppy images (tests and samples)."""

from __future__ import annotations

import struct

BYTES_PER_SECTOR = 512
SECTORS_PER_CLUSTER = 1
RESERVED_SECTORS = 1
NUM_FATS = 2
FAT_SECTORS = 9
ROOT_ENTRIES = 224
TOTAL_SECTORS = 2880
IMAGE_SIZE = TOTAL_SECTORS * BYTES_PER_SECTOR

FAT_OFFSET = RESERVED_SECTORS * BYTES_PER_SECTOR
FAT_SIZE = FAT_SECTORS * BYTES_PER_SECTOR
ROOT_OFFSET = FAT_OFFSET + NUM_FATS * FAT_SIZE
DATA_OFFSET = ROOT_OFFSET + ROOT_ENTRIES * 32
CLUSTER_SIZE = BYTES_PER_SECTOR * SECTORS_PER_CLUSTER
CLUSTER_COUNT = (TOTAL_SECTORS - RESERVED_SECTORS - NUM_FATS * FAT_SECTORS
                 - ROOT_ENTRIES * 32 // BYTES_PER_SECTOR) // SECTORS_PER_CLUSTER
MAX_CLUSTER = CLUSTER_COUNT + 1


def set_fat_entry(fat: bytearray, index: int, value: int) -> None:
    offset = index + index // 2
    value &= 0xFFF
    if index % 2 == 0:
        fat[offset] = value & 0xFF
        fat[offset + 1] = (fat[offset + 1] & 0xF0) | ((value >> 8) & 0x0F)
    else:
        fat[offset] = (fat[offset] & 0x0F) | ((value << 4) & 0xF0)
        fat[offset + 1] = (value >> 4) & 0xFF


def get_fat_entry(fat: bytes, index: int) -> int:
    offset = index + index // 2
    if index % 2 == 0:
        return fat[offset] | ((fat[offset + 1] & 0x0F) << 8)
    return (fat[offset] >> 4) | (fat[offset + 1] << 4)


def name_bytes(name: str) -> bytes:
    if "." in name:
        base, ext = name.rsplit(".", 1)
    else:
        base, ext = name, ""
    return base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")


def build_image(files: list[dict], boot_signature: int = 0xAA55) -> bytearray:
    """Build a standard image from ``{"name", "data", ...}`` dicts.

    Optional per-file keys: ``clusters`` (explicit chain), ``size_override``
    (declare a different length), ``attr``, ``date``, ``time``,
    ``cluster_high``.  Files without ``clusters`` are placed in the lowest
    unused clusters.
    """
    image = bytearray(IMAGE_SIZE)
    boot = bytearray(512)
    boot[0:3] = b"\xEB\x3C\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", boot, 11, BYTES_PER_SECTOR)
    boot[13] = SECTORS_PER_CLUSTER
    struct.pack_into("<H", boot, 14, RESERVED_SECTORS)
    boot[16] = NUM_FATS
    struct.pack_into("<H", boot, 17, ROOT_ENTRIES)
    struct.pack_into("<H", boot, 19, TOTAL_SECTORS)
    boot[21] = 0xF0
    struct.pack_into("<H", boot, 22, FAT_SECTORS)
    struct.pack_into("<H", boot, 24, 18)
    struct.pack_into("<H", boot, 26, 2)
    boot[36] = 0x00
    boot[38] = 0x29
    struct.pack_into("<I", boot, 39, 0x12345678)
    boot[43:54] = b"PATTERNS   "
    boot[54:62] = b"FAT12   "
    struct.pack_into("<H", boot, 510, boot_signature)
    image[0:512] = boot

    fat = bytearray(FAT_SIZE)
    set_fat_entry(fat, 0, 0xFF0)
    set_fat_entry(fat, 1, 0xFFF)

    used: set[int] = set()
    chains: list[list[int]] = []
    next_free = 2
    for file in files:
        size = len(file["data"])
        need = (size + CLUSTER_SIZE - 1) // CLUSTER_SIZE
        if "clusters" in file:
            chain = list(file["clusters"])
        else:
            chain = []
            while len(chain) < need:
                while next_free in used:
                    next_free += 1
                chain.append(next_free)
                used.add(next_free)
                next_free += 1
        chains.append(chain)

    for slot, (file, chain) in enumerate(zip(files, chains)):
        raw = bytearray(32)
        raw[0:11] = name_bytes(file["name"])
        raw[11] = file.get("attr", 0x20)
        struct.pack_into("<H", raw, 22, file.get("time", 0))
        struct.pack_into("<H", raw, 24, file.get("date", 0x21))
        struct.pack_into("<H", raw, 20, file.get("cluster_high", 0))
        struct.pack_into("<H", raw, 26, chain[0] if chain else 0)
        struct.pack_into("<I", raw, 28, file.get("size_override", len(file["data"])))
        off = ROOT_OFFSET + slot * 32
        image[off:off + 32] = raw
        for index, cluster in enumerate(chain):
            start = DATA_OFFSET + (cluster - 2) * CLUSTER_SIZE
            chunk = file["data"][index * CLUSTER_SIZE:(index + 1) * CLUSTER_SIZE]
            image[start:start + len(chunk)] = chunk

    for file, chain in zip(files, chains):
        chain = list(file.get("fat_chain", chain))
        for index, cluster in enumerate(chain):
            value = chain[index + 1] if index + 1 < len(chain) else 0xFFF
            set_fat_entry(fat, cluster, value)

    image[FAT_OFFSET:FAT_OFFSET + FAT_SIZE] = fat
    image[FAT_OFFSET + FAT_SIZE:FAT_OFFSET + 2 * FAT_SIZE] = fat
    return image


def set_fat(image: bytearray, cluster: int, value: int, which: int | None = None) -> None:
    """Patch a FAT entry; ``which=None`` patches both FAT copies."""
    fat = bytearray(image[FAT_OFFSET:FAT_OFFSET + FAT_SIZE])
    set_fat_entry(fat, cluster, value)
    if which in (None, 0):
        image[FAT_OFFSET:FAT_OFFSET + FAT_SIZE] = fat
    if which in (None, 1):
        image[FAT_OFFSET + FAT_SIZE:FAT_OFFSET + 2 * FAT_SIZE] = fat


def dir_entry(image: bytes, slot: int) -> bytes:
    off = ROOT_OFFSET + slot * 32
    return bytes(image[off:off + 32])


def file_data(image: bytes, chain: list[int], size: int) -> bytes:
    out = bytearray()
    for cluster in chain:
        start = DATA_OFFSET + (cluster - 2) * CLUSTER_SIZE
        out += image[start:start + CLUSTER_SIZE]
    return bytes(out[:size])
