"""Standard 1.44 MB FAT12 image validation and atomic pattern replacement.

Only bytes actually present in the image are trusted.  A directory entry's
declared size never drives allocation or a read loop; every cluster chain is
bounded by the number of data clusters in the BPB, so corrupt or hostile
images cannot cause large allocations.
"""

from __future__ import annotations

import datetime
import struct
from dataclasses import dataclass

BYTES_PER_SECTOR = 512
STANDARD_IMAGE_SIZE = 1474560  # 80 tracks * 18 sectors * 2 heads * 512

FAT12_FREE = 0x000
FAT12_RESERVED_MIN = 0xFF0
FAT12_BAD = 0xFF7
FAT12_EOC_MIN = 0xFF8

ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_LFN = 0x0F

MAX_BATCH_FILES = 6


class ImageError(Exception):
    """A rejected image or replacement request with a stable machine code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict:
        return {"code": self.code, "error": self.message}


@dataclass
class DirEntry:
    slot: int
    raw: bytes
    name: str
    attr: int
    size: int
    first_cluster: int
    chain: list[int]

    @property
    def offset(self) -> int:
        return self.slot * 32

@dataclass
class Image:
    data: bytes
    bytes_per_sector: int
    sectors_per_cluster: int
    cluster_size: int
    fat_offset: int
    num_fats: int
    fat_size_bytes: int
    root_offset: int
    root_entries_count: int
    data_offset: int
    cluster_count: int
    fat: list[int]
    entries: list[DirEntry]

    @property
    def max_cluster(self) -> int:
        return self.cluster_count + 1

    def entry_by_name(self, name: str) -> DirEntry | None:
        wanted = normalize_name(name)
        for entry in self.entries:
            if normalize_name(entry.name) == wanted:
                return entry
        return None

    def cluster_offset(self, cluster: int) -> int:
        return self.data_offset + (cluster - 2) * self.cluster_size

    def read_entry_data(self, entry: DirEntry) -> bytes:
        out = bytearray()
        for cluster in entry.chain:
            start = self.cluster_offset(cluster)
            out += self.data[start:start + self.cluster_size]
        return bytes(out[: entry.size])


# ---------------------------------------------------------------------------
# names


_FORBIDDEN_NAME_CHARS = set('"*+,/:;<=>?[\\]|')


def normalize_name(name: str) -> str:
    return name.strip().upper()


def parse_short_name(raw: bytes) -> str:
    """Decode a raw 8.3 directory name (11 bytes)."""
    base_raw = bytearray(raw[0:8])
    ext_raw = raw[8:11]
    if base_raw[0] == 0x05:
        base_raw[0] = 0xE5
    base = bytes(base_raw).decode("cp437").rstrip(" ")
    ext = bytes(ext_raw).decode("cp437").rstrip(" ")
    if not base:
        raise ValueError("empty base name")
    for ch in base + ext:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in _FORBIDDEN_NAME_CHARS:
            raise ValueError(f"illegal character in name {base}.{ext!r}")
    return f"{base}.{ext}" if ext else base


def split_short_name(name: str) -> tuple[str, str]:
    """Validate an upload filename and return upper-case (base, ext).

    Raises ImageError with code ``invalid_name`` when it is not a usable 8.3
    name.  The name is the identity used to find the target directory entry.
    """
    candidate = name.strip()
    if not candidate:
        raise ImageError("invalid_name", "文件名不能为空")
    if "/" in candidate or "\\" in candidate or "\x00" in candidate:
        raise ImageError("invalid_name", f"文件名不合法：{name!r}")
    if candidate in (".", ".."):
        raise ImageError("invalid_name", f"文件名不合法：{name!r}")
    if "." in candidate:
        base, ext = candidate.rsplit(".", 1)
    else:
        base, ext = candidate, ""
    if not (1 <= len(base) <= 8) or len(ext) > 3:
        raise ImageError("invalid_name", f"不是 8.3 文件名：{name!r}")
    for part, label in ((base, "主名"), (ext, "扩展名")):
        for ch in part:
            code = ord(ch)
            if code < 0x20 or code == 0x7F or ch in _FORBIDDEN_NAME_CHARS:
                raise ImageError("invalid_name", f"文件名{label}含非法字符：{name!r}")
    if base != base.rstrip(" ") or ext != ext.rstrip(" "):
        raise ImageError("invalid_name", f"文件名不合法：{name!r}")
    return base.upper(), ext.upper()


# ---------------------------------------------------------------------------
# FAT12 encoding


def fat12_get(fat: bytes | bytearray, index: int) -> int:
    offset = index + index // 2
    if offset + 1 >= len(fat):
        raise IndexError(index)
    if index % 2 == 0:
        return fat[offset] | ((fat[offset + 1] & 0x0F) << 8)
    return (fat[offset] >> 4) | (fat[offset + 1] << 4)


def fat12_set(fat: bytearray, index: int, value: int) -> None:
    offset = index + index // 2
    if offset + 1 >= len(fat):
        raise IndexError(index)
    value &= 0xFFF
    if index % 2 == 0:
        fat[offset] = value & 0xFF
        fat[offset + 1] = (fat[offset + 1] & 0xF0) | ((value >> 8) & 0x0F)
    else:
        fat[offset] = (fat[offset] & 0x0F) | ((value << 4) & 0xF0)
        fat[offset + 1] = (value >> 4) & 0xFF


def _walk_chain(
    fat: list[int], first: int, max_cluster: int, slot: int, name: str
) -> list[int]:
    chain: list[int] = []
    seen: set[int] = set()
    current = first
    while True:
        if current < 2 or current > max_cluster:
            raise ImageError(
                "cluster_out_of_range",
                f"目录项 #{slot}（{name}）的簇链指向越界簇号 {current}",
            )
        if current in seen:
            raise ImageError(
                "cluster_loop", f"目录项 #{slot}（{name}）的簇链成环（簇 {current}）"
            )
        seen.add(current)
        chain.append(current)
        if len(chain) > max_cluster:
            raise ImageError(
                "cluster_loop", f"目录项 #{slot}（{name}）的簇链成环"
            )
        nxt = fat[current]
        if nxt >= FAT12_EOC_MIN:
            break
        if nxt == FAT12_BAD:
            raise ImageError(
                "bad_cluster", f"目录项 #{slot}（{name}）的簇链含坏簇标记"
            )
        if nxt >= FAT12_RESERVED_MIN:
            raise ImageError(
                "reserved_cluster",
                f"目录项 #{slot}（{name}）的簇链含保留值 0x{nxt:03X}",
            )
        if nxt == FAT12_FREE:
            raise ImageError(
                "broken_chain",
                f"目录项 #{slot}（{name}）的簇链未以结束标记收尾（簇 {current}）",
            )
        current = nxt
    return chain


# ---------------------------------------------------------------------------
# image parsing


def _u16(data: bytes, off: int) -> int:
    return struct.unpack_from("<H", data, off)[0]


def _u32(data: bytes, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def parse_image(data: bytes) -> Image:
    """Fully validate a standard 1.44 MB FAT12 image.

    The declared length of every file is checked against the number of
    clusters actually reachable from its first cluster.  Nothing is allocated
    in proportion to a declared length, so a lying size field cannot exhaust
    memory.
    """
    data = bytes(data)
    if len(data) < STANDARD_IMAGE_SIZE:
        raise ImageError(
            "truncated",
            f"镜像被截断：标准 1.44 MB 应为 {STANDARD_IMAGE_SIZE} 字节，实际 {len(data)} 字节",
        )
    if len(data) > STANDARD_IMAGE_SIZE:
        raise ImageError(
            "bad_size",
            f"镜像大小不符：应为 {STANDARD_IMAGE_SIZE} 字节，实际 {len(data)} 字节",
        )
    signature = _u16(data, 510)
    if signature != 0xAA55:
        raise ImageError(
            "bad_boot_signature",
            f"引导扇区签名错误：偏移 510 处应为 55 AA，实际 {signature:04X}",
        )

    bytes_per_sector = _u16(data, 11)
    sectors_per_cluster = data[13]
    reserved_sectors = _u16(data, 14)
    num_fats = data[16]
    root_entries = _u16(data, 17)
    total_sectors = _u16(data, 19)
    media = data[21]
    fat_sectors = _u16(data, 22)

    expected = {
        "每扇区字节数": (bytes_per_sector, 512),
        "每簇扇区数": (sectors_per_cluster, 1),
        "保留扇区数": (reserved_sectors, 1),
        "FAT 份数": (num_fats, 2),
        "根目录项数": (root_entries, 224),
        "总扇区数": (total_sectors, 2880),
        "介质描述": (media, 0xF0),
        "每 FAT 扇区数": (fat_sectors, 9),
    }
    for label, (got, want) in expected.items():
        if got != want:
            raise ImageError(
                "bad_bpb",
                f"引导参数不是标准 1.44 MB 格式：{label}应为 {want}，实际 {got}",
            )

    cluster_size = bytes_per_sector * sectors_per_cluster
    fat_offset = reserved_sectors * bytes_per_sector
    fat_size_bytes = fat_sectors * bytes_per_sector
    root_offset = fat_offset + num_fats * fat_size_bytes
    root_bytes = root_entries * 32
    data_offset = root_offset + root_bytes
    cluster_count = (total_sectors - reserved_sectors - num_fats * fat_sectors
                     - root_bytes // bytes_per_sector) // sectors_per_cluster
    if cluster_count <= 0:
        raise ImageError("bad_bpb", "引导参数给出的数据簇数量不合法")
    if data_offset + cluster_count * cluster_size > len(data):
        raise ImageError("truncated", "镜像数据区被截断")

    fat1 = data[fat_offset:fat_offset + fat_size_bytes]
    fat2_off = fat_offset + fat_size_bytes
    fat2 = data[fat2_off:fat2_off + fat_size_bytes]
    if fat1 != fat2:
        raise ImageError(
            "fat_mismatch",
            "两份 FAT 内容不一致，无法确定应以哪份为准",
        )

    fat_count = fat_size_bytes * 2 // 3
    if fat_count < cluster_count + 2:
        raise ImageError("bad_bpb", "FAT 太小，无法覆盖全部数据簇")
    fat = [fat12_get(fat1, i) for i in range(fat_count)]

    entries: list[DirEntry] = []
    owners: dict[int, tuple[int, str]] = {}
    names: dict[str, int] = {}
    for slot in range(root_entries):
        off = root_offset + slot * 32
        raw = data[off:off + 32]
        first_byte = raw[0]
        if first_byte == 0x00:
            break
        if first_byte == 0xE5:
            continue
        attr = raw[11]
        if attr == ATTR_LFN:
            raise ImageError(
                "long_filename",
                f"目录项 #{slot} 使用了长文件名，只支持 8.3 普通文件",
            )
        if attr & ATTR_DIRECTORY:
            raise ImageError(
                "subdirectory",
                f"目录项 #{slot} 是子目录，根目录只支持 8.3 普通文件",
            )
        if attr & ATTR_VOLUME_ID:
            # Volume labels are preserved untouched but are not pattern files.
            continue
        try:
            name = parse_short_name(raw)
        except ValueError as exc:
            raise ImageError(
                "bad_directory_entry", f"目录项 #{slot} 名称不合法：{exc}"
            ) from None
        key = normalize_name(name)
        if key in names:
            raise ImageError(
                "duplicate_name",
                f"目录项 #{slot} 与 #{names[key]} 重名：{name}",
            )
        names[key] = slot

        size = _u32(raw, 28)
        first_cluster = _u16(raw, 26)
        if first_cluster == 0:
            if size != 0:
                raise ImageError(
                    "size_misreport",
                    f"目录项 #{slot}（{name}）虚报长度：声明 {size} 字节但没有分配任何簇",
                )
            chain: list[int] = []
        else:
            chain = _walk_chain(fat, first_cluster, cluster_count + 1, slot, name)
            capacity = len(chain) * cluster_size
            if size > capacity:
                raise ImageError(
                    "size_misreport",
                    f"目录项 #{slot}（{name}）虚报长度：声明 {size} 字节，"
                    f"但簇链只有 {len(chain)} 簇（{capacity} 字节）",
                )
        for cluster in chain:
            other = owners.get(cluster)
            if other is not None:
                raise ImageError(
                    "cluster_crossover",
                    f"簇 {cluster} 同时被目录项 #{other[0]}（{other[1]}）"
                    f"和 #{slot}（{name}）占用",
                )
            owners[cluster] = (slot, name)
        entries.append(DirEntry(slot, raw, name, attr, size, first_cluster, chain))

    return Image(
        data=data,
        bytes_per_sector=bytes_per_sector,
        sectors_per_cluster=sectors_per_cluster,
        cluster_size=cluster_size,
        fat_offset=fat_offset,
        num_fats=num_fats,
        fat_size_bytes=fat_size_bytes,
        root_offset=root_offset,
        root_entries_count=root_entries,
        data_offset=data_offset,
        cluster_count=cluster_count,
        fat=fat,
        entries=entries,
    )


# ---------------------------------------------------------------------------
# replacement planning


def _usable_free_clusters(image: Image, targets: set[str]) -> list[int]:
    """Clusters that may receive new data, in ascending order.

    A cluster qualifies when no surviving directory entry references it and
    its FAT entry is free.  Clusters belonging to the files being replaced are
    released for this batch regardless of their current FAT value.
    """
    occupied: set[int] = set()
    released: set[int] = set()
    for entry in image.entries:
        if normalize_name(entry.name) in targets:
            released.update(entry.chain)
        else:
            occupied.update(entry.chain)
    free: list[int] = []
    for cluster in range(2, image.max_cluster + 1):
        if cluster in occupied:
            continue
        if cluster in released:
            free.append(cluster)
        elif image.fat[cluster] == FAT12_FREE:
            free.append(cluster)
    return free


def _runs_from_clusters(clusters: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start = None
    previous = None
    for cluster in clusters:
        if start is None:
            start = previous = cluster
            continue
        if cluster == previous + 1:
            previous = cluster
            continue
        runs.append((start, previous - start + 1))
        start = previous = cluster
    if start is not None:
        runs.append((start, previous - start + 1))
    return runs


def _partitions(items: list[int]):
    if not items:
        yield []
        return
    first = items[0]
    for rest in _partitions(items[1:]):
        yield [[first]] + [group[:] for group in rest]
        for index in range(len(rest)):
            merged = [group[:] for group in rest]
            merged[index] = [first] + merged[index]
            yield merged


def _can_match(group_needs: list[int], runs: list[tuple[int, int]]) -> bool:
    """Whether every group need can be matched to a distinct large enough run."""
    if len(group_needs) > len(runs):
        return False
    capacities = [length for _, length in runs]
    match_run: dict[int, int] = {}

    def augment(group_pos: int, visited: set[int]) -> bool:
        for run_index, cap in enumerate(capacities):
            if cap < group_needs[group_pos] or run_index in visited:
                continue
            visited.add(run_index)
            if run_index not in match_run or augment(match_run[run_index], visited):
                match_run[run_index] = group_pos
                return True
        return False

    for pos in range(len(group_needs)):
        if not augment(pos, set()):
            return False
    return True


def _match_groups_to_runs(
    groups: list[list[int]], sizes: list[int], runs: list[tuple[int, int]]
) -> list[int] | None:
    """Return one run index per group, preferring low run starts.

    Groups are visited in order of their smallest file index, and runs in
    ascending start order, so earlier files land in earlier free space.
    """
    needs = [sum(sizes[i] for i in group) for group in groups]
    order = sorted(range(len(groups)), key=lambda g: min(groups[g]))
    result = [-1] * len(groups)

    def search(position: int, used: frozenset[int]) -> bool:
        if position == len(order):
            return True
        group = order[position]
        remaining_needs = [needs[order[p]] for p in range(position + 1, len(order))]
        for run_index, (start, length) in enumerate(runs):
            if run_index in used or length < needs[group]:
                continue
            remaining_runs = [run for index, run in enumerate(runs)
                              if index not in used and index != run_index]
            if not _can_match(remaining_needs, remaining_runs):
                continue
            result[group] = run_index
            if search(position + 1, used | {run_index}):
                return True
            result[group] = -1
        return False

    if not search(0, frozenset()):
        return None
    return result


def plan_allocation(
    sizes: list[int], runs: list[tuple[int, int]]
) -> list[tuple[int, int]] | None:
    """Assign every file its own contiguous segment inside one free run.

    ``sizes`` are cluster counts.  Returns ``(run_start, file_offset)`` per
    file.  The search is exact for up to six files: every set partition of the
    files is tried, with a bipartite matching of groups to runs.  Files in one
    group are laid end-to-end inside a single run.
    """
    if not sizes:
        return []
    if any(size <= 0 for size in sizes):
        return None
    largest_run = max((length for _, length in runs), default=0)
    if any(size > largest_run for size in sizes):
        return None
    best: tuple | None = None
    best_plan: list[tuple[int, int]] | None = None
    for groups in _partitions(list(range(len(sizes)))):
        group_sizes = [sum(sizes[i] for i in group) for group in groups]
        if any(total > largest_run for total in group_sizes):
            continue
        matching = _match_groups_to_runs(groups, sizes, runs)
        if matching is None:
            continue
        # Within a run, give each file the lowest still-free start offset so
        # small files pack into the front of the segment deterministically.
        plan: list[tuple[int, int] | None] = [None] * len(sizes)
        for group, run_index in zip(groups, matching):
            start, _length = runs[run_index]
            order = sorted(group, key=lambda index: (-sizes[index], index))
            offset = 0
            for file_index in order:
                plan[file_index] = (start, offset)
                offset += sizes[file_index]
        starts = [item[0] if item is not None else 0 for item in plan]
        score = (len(groups), starts,
                 sorted(offset for _, offset in plan if offset is not None))
        if best is None or score < best:
            best = score
            best_plan = [item for item in plan if item is not None]
    return best_plan


def _dos_datetime() -> tuple[int, int]:
    now = datetime.datetime.now()
    if now.year < 1980:
        now = datetime.datetime(1980, 1, 1)
    date = ((now.year - 1980) << 9) | (now.month << 5) | now.day
    time = (now.hour << 11) | (now.minute << 5) | (now.second // 2)
    return date, time


def replace_files(image: Image, files: list[tuple[str, bytes]]) -> bytes:
    """Return a new image with the named files replaced, or raise ImageError.

    ``image`` must already have passed :func:`parse_image`.  The operation is
    atomic: no bytes are returned unless the whole batch can be placed.
    """
    if not 1 <= len(files) <= MAX_BATCH_FILES:
        raise ImageError("batch_size", f"一次必须替换 1 到 {MAX_BATCH_FILES} 个文件")
    targets: list[DirEntry] = []
    seen: set[str] = set()
    for name, content in files:
        base, ext = split_short_name(name)
        normalized = f"{base}.{ext}" if ext else base
        if normalized in seen:
            raise ImageError("duplicate_target", f"本批重复选择了目标文件：{name}")
        seen.add(normalized)
        if len(content) == 0:
            raise ImageError("empty_file", f"文件 {name} 内容为空，不能替换花样")
        entry = image.entry_by_name(normalized)
        if entry is None:
            raise ImageError(
                "unknown_target", f"根目录中不存在名为 {name} 的 8.3 普通文件"
            )
        targets.append(entry)

    cluster_size = image.cluster_size
    sizes = [(len(content) + cluster_size - 1) // cluster_size
             for _, content in files]
    free_clusters = _usable_free_clusters(image, seen)
    runs = _runs_from_clusters(free_clusters)
    plan = plan_allocation(sizes, runs)
    if plan is None:
        total_free = len(free_clusters)
        total_need = sum(sizes)
        largest_run = max((length for _, length in runs), default=0)
        largest_file = max(sizes)
        raise ImageError(
            "no_space",
            "整批花样无法各占一段连续的好簇："
            f"需要 {total_need} 簇，可用 {total_free} 簇，"
            f"最大连续空段 {largest_run} 簇，最大文件需 {largest_file} 簇；整批未写入",
        )

    data = bytearray(image.data)
    fat = bytearray(image.fat_size_bytes + 2)
    fat[:image.fat_size_bytes] = image.data[
        image.fat_offset:image.fat_offset + image.fat_size_bytes
    ]
    released: set[int] = set()
    for entry in targets:
        released.update(entry.chain)
    for cluster in released:
        fat12_set(fat, cluster, FAT12_FREE)

    # Reserve each file's contiguous segment; verify no overlap before writing.
    claimed: dict[int, str] = {}
    chains: dict[str, list[int]] = {}
    for (name, content), (run_start, offset), need in zip(files, plan, sizes):
        first = run_start + offset
        chain = list(range(first, first + need))
        for cluster in chain:
            if cluster in claimed:
                raise ImageError(
                    "internal_error", f"分配冲突：簇 {cluster} 同时分给 {name}"
                )
            claimed[cluster] = name
        chains[name] = chain
        body = content + b"\x00" * (need * cluster_size - len(content))
        for index, cluster in enumerate(chain):
            start = image.cluster_offset(cluster)
            data[start:start + cluster_size] = body[
                index * cluster_size:(index + 1) * cluster_size
            ]
            fat12_set(
                fat,
                cluster,
                FAT12_EOC_MIN if index == len(chain) - 1 else chain[index + 1],
            )

    date, time = _dos_datetime()
    for entry, (name, content), chain in zip(targets, files, (chains[n] for n, _ in files)):
        off = image.root_offset + entry.offset
        raw = bytearray(data[off:off + 32])
        struct.pack_into("<H", raw, 20, 0)  # high word of first cluster (FAT12)
        struct.pack_into("<H", raw, 26, chain[0])
        struct.pack_into("<I", raw, 28, len(content))
        struct.pack_into("<H", raw, 22, time)
        struct.pack_into("<H", raw, 24, date)
        raw[11] = entry.attr | 0x20  # archive
        data[off:off + 32] = raw

    fat_bytes = fat[:image.fat_size_bytes]
    data[image.fat_offset:image.fat_offset + image.fat_size_bytes] = fat_bytes
    fat2_off = image.fat_offset + image.fat_size_bytes
    if image.num_fats >= 2:
        data[fat2_off:fat2_off + image.fat_size_bytes] = fat_bytes
    for extra in range(2, image.num_fats):
        off = image.fat_offset + extra * image.fat_size_bytes
        data[off:off + image.fat_size_bytes] = fat_bytes

    new_data = bytes(data)
    check = parse_image(new_data)
    for name, content in files:
        entry = check.entry_by_name(name)
        if entry is None or check.read_entry_data(entry) != content:
            raise ImageError("internal_error", f"写入后校验失败：{name}")
    off = check.fat_offset
    size = check.fat_size_bytes
    for extra in range(1, check.num_fats):
        if new_data[off:off + size] != new_data[off + extra * size:off + (extra + 1) * size]:
            raise ImageError("internal_error", "写入后两份 FAT 不一致")
    return new_data
