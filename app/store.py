"""In-process shared disk sessions with optimistic concurrency checks."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field

from .fat12 import (
    Image,
    ImageError,
    normalize_name,
    parse_image,
    replace_files,
    split_short_name,
)

TARGET_CHANGED = "target_changed"
STALE_BASE = "stale_base"


class SessionNotFound(Exception):
    pass


def _entry_signature(entry) -> tuple:
    return (
        entry.first_cluster,
        entry.size,
        int.from_bytes(entry.raw[22:24], "little"),
        int.from_bytes(entry.raw[24:26], "little"),
        entry.attr,
        tuple(entry.chain),
    )


def _signature_map(image: Image) -> dict[str, tuple]:
    return {normalize_name(entry.name): _entry_signature(entry)
            for entry in image.entries}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_name(name: str) -> str:
    """Return the upper-case identity of a validated upload filename."""
    base, ext = split_short_name(name)
    return f"{base}.{ext}" if ext else base


def describe_image(image: Image) -> dict:
    return {
        "cluster_size": image.cluster_size,
        "cluster_count": image.cluster_count,
        "files": [
            {
                "name": entry.name,
                "size": entry.size,
                "first_cluster": entry.first_cluster,
                "clusters": list(entry.chain),
                "attr": entry.attr,
            }
            for entry in image.entries
        ],
    }


@dataclass
class Revision:
    index: int
    digest: str
    signatures: dict[str, tuple]
    touched: set[str]


@dataclass
class Session:
    session_id: str
    image: bytes
    lock: threading.Lock = field(default_factory=threading.Lock)
    revisions: list[Revision] = field(default_factory=list)
    touched_by_revision: list[set[str]] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @property
    def digest(self) -> str:
        return _digest(self.image)

    def add_revision(self, image: bytes, touched: set[str],
                     max_revisions: int) -> Revision:
        parsed = parse_image(image)
        revision = Revision(
            index=len(self.revisions),
            digest=_digest(image),
            signatures=_signature_map(parsed),
            touched=set(touched),
        )
        self.revisions.append(revision)
        self.touched_by_revision.append(set(touched))
        while len(self.revisions) > max_revisions:
            self.revisions.pop(0)
            self.touched_by_revision.pop(0)
        for offset, kept in enumerate(self.revisions):
            kept.index = offset
        self.image = image
        self.updated = time.time()
        return revision


class SessionStore:
    def __init__(self, max_sessions: int = 64, max_revisions: int = 128,
                 ttl_seconds: float = 3600.0):
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        self.max_sessions = max_sessions
        self.max_revisions = max_revisions
        self.ttl_seconds = ttl_seconds

    # -- housekeeping ---------------------------------------------------
    def _evict_locked(self) -> None:
        now = time.time()
        expired = [sid for sid, session in self._sessions.items()
                   if now - session.updated > self.ttl_seconds]
        for sid in expired:
            self._sessions.pop(sid, None)
        while len(self._sessions) >= self.max_sessions:
            oldest = min(self._sessions.values(), key=lambda s: s.updated)
            self._sessions.pop(oldest.session_id, None)

    def _get(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise SessionNotFound(session_id)
        return session

    # -- public API -----------------------------------------------------
    def create(self, data: bytes) -> dict:
        """Validate an uploaded image and start a shared session."""
        parse_image(data)
        with self._lock:
            self._evict_locked()
            session_id = hashlib.sha256(
                (str(time.time_ns()) + _digest(data)).encode()
            ).hexdigest()[:24]
            session = Session(session_id, bytes(data))
            session.add_revision(session.image, set(), self.max_revisions)
            self._sessions[session_id] = session
        with session.lock:
            return self._listing(session)

    def _listing(self, session: Session) -> dict:
        image = parse_image(session.image)
        return {
            "session_id": session.session_id,
            "digest": session.digest,
            "image_size": len(session.image),
            **describe_image(image),
        }

    def listing(self, session_id: str) -> dict:
        session = self._get(session_id)
        with session.lock:
            return self._listing(session)

    def image(self, session_id: str) -> tuple[bytes, str]:
        session = self._get(session_id)
        with session.lock:
            return session.image, session.digest

    def touched_since(self, session: Session, base_digest: str | None) -> set[str]:
        if not base_digest:
            raise ImageError(
                STALE_BASE, "缺少查看目录时得到的版本摘要，请重新查看目录")
        base = None
        for revision in session.revisions:
            if revision.digest == base_digest:
                base = revision
                break
        if base is None:
            raise ImageError(
                STALE_BASE,
                "提交所依据的版本已不在当前盘的历史中，请重新查看目录并再次提交",
            )
        touched: set[str] = set()
        position = session.revisions.index(base)
        for revision_touched in session.touched_by_revision[position + 1:]:
            touched |= revision_touched
        current_signatures = _signature_map(parse_image(session.image))
        for name in set(base.signatures) | set(current_signatures):
            if base.signatures.get(name) != current_signatures.get(name):
                touched.add(name)
        return touched

    def apply(self, session_id: str, base_digest: str | None,
              files: list[tuple[str, bytes]]) -> tuple[bytes, dict]:
        """Apply one batch atomically.

        ``base_digest`` is the version the client viewed.  If any target of
        the batch changed between that version and now (even if it was later
        restored), the whole batch is refused.
        """
        session = self._get(session_id)
        with session.lock:
            current = parse_image(session.image)
            requested = [canonical_name(name) for name, _ in files]
            touched = self.touched_since(session, base_digest)
            changed = sorted(set(requested) & touched)
            if changed:
                raise ImageError(
                    TARGET_CHANGED,
                    "查看目录后目标花样已被替换，整批拒绝且未改盘："
                    + ", ".join(changed),
                )

            new_image = replace_files(current, files)
            # Every requested target counts as touched, even if the new
            # bytes happen to produce an identical directory signature
            # (same size, same clusters, same DOS timestamp): the file was
            # replaced, and later batches based on this view must be told.
            touched_names = set(requested)
            new_signatures = _signature_map(parse_image(new_image))
            old_signatures = _signature_map(current)
            touched_names |= {
                name for name in set(old_signatures) | set(new_signatures)
                if old_signatures.get(name) != new_signatures.get(name)
            }
            session.add_revision(new_image, touched_names, self.max_revisions)
            parsed = parse_image(new_image)
            return new_image, {
                "session_id": session.session_id,
                "digest": session.digest,
                "replaced": [name for name, _ in files],
                "verified": True,
                **describe_image(parsed),
            }
