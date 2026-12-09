"""Dual-library retention archive for radio episode manuscripts.

The operational brief asks for 双库留档 on top of the existing SQLite
snapshot tooling:

* an episode (期) is identified by its issue number (期号) and counted once
  in each library;
* every manuscript is an ordered list of segments (片段); segment bytes are
  content-addressed by SHA-256 and shared between episodes;
* each of the two libraries (库) has its own capacity ceiling;
* when one library is offline the two operator seats work from the survivor:
  the replay desk restores the newest episode (复播日期) and the archive desk
  reads the largest number of complete episode originals (原稿);
* two retention methods (存法) expose the count/recency trade-off;
* the duty officer replays by issue number from the manifest and every
  segment is verified against its fingerprint;
* manifest queries are metadata-only and fast enough for four concurrent
  readers at the 120 ms p95 target.

The module is transport-agnostic: ``service.archive_cli`` and
``service.archive_http`` are thin adapters over it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

MANIFEST_VERSION = 1
DEFAULT_OBJECT_DIR = "segments"
INDEX_NAME = "archive.sqlite3"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ArchiveError(Exception):
    """Base class for dual-archive failures."""

    status = 422
    code = "archive_error"

    def __init__(self, message: str = "", *, code: str | None = None,
                 status: int | None = None):
        super().__init__(message or self.__class__.__name__)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status


class ArchiveConflict(ArchiveError):
    """The same issue number carries different manuscript content."""

    status = 409
    code = "episode_conflict"


class CapacityExceeded(ArchiveError):
    """Storing the incoming segments would pass a library capacity cap."""

    status = 422
    code = "archive_capacity"


class SegmentMissing(ArchiveError):
    """A manifest segment has no payload file in the library."""

    status = 409
    code = "segment_missing"


class SegmentCorrupt(ArchiveError):
    """A stored segment fails its content fingerprint check."""

    status = 409
    code = "segment_corrupt"


class LibraryUnavailable(ArchiveError):
    """A named library is offline or its index cannot be read."""

    status = 503
    code = "library_offline"


# ---------------------------------------------------------------------------
# Fingerprints and value normalization
# ---------------------------------------------------------------------------

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_bytes(value: Any) -> bytes:
    """Deterministic JSON encoding used for every content fingerprint."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def segment_digest(data: bytes) -> str:
    if isinstance(data, memoryview):
        data = data.tobytes()
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("segment content must be bytes-like")
    return sha256_hex(bytes(data))


def normalize_replay_date(value: Any) -> str:
    """Normalize dates to ``YYYY-MM-DD``; accept compact and ordinal forms."""
    if value is None:
        raise ValueError("replay_date is required")
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        raise ValueError("invalid replay_date: %r" % (value,))
    if isinstance(value, int):
        if 19000101 <= value <= 29991231:
            year, month, day = value // 10000, (value // 100) % 100, value % 100
            try:
                return date(year, month, day).isoformat()
            except ValueError as exc:
                raise ValueError("invalid replay_date: %r" % (value,)) from exc
        try:
            return date.fromordinal(value).isoformat()
        except ValueError as exc:
            raise ValueError("invalid replay_date: %r" % (value,)) from exc
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
            try:
                return datetime.strptime(text, fmt).date().isoformat()
            except ValueError:
                continue
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ValueError("invalid replay_date: %r" % (value,)) from exc
    raise TypeError("unsupported replay_date type: %s" % type(value).__name__)


def date_ordinal(value: Any) -> int:
    return date.fromisoformat(normalize_replay_date(value)).toordinal()


def episode_fingerprint(*, episode_no: int, replay_date: str,
                        segment_digests: Sequence[str]) -> str:
    """Stable content fingerprint of one episode.

    The fingerprint covers only the issue number, replay date and the
    ordered segment digests.  Query counts, audit rows, wall clocks and file
    mtimes never enter it, so repeatedly checking the same episode leaves
    the backup fingerprint unchanged.
    """
    return sha256_hex(canonical_bytes({
        "v": MANIFEST_VERSION,
        "episode_no": int(episode_no),
        "replay_date": normalize_replay_date(replay_date),
        "segments": list(segment_digests),
    }))


def manifest_fingerprint(episodes: Sequence[Mapping[str, Any]]) -> str:
    """Content-only fingerprint of a retention manifest."""
    entries = sorted(
        ((int(item["episode_no"]), str(item["fingerprint"])) for item in episodes),
        key=lambda pair: pair[0],
    )
    return sha256_hex(canonical_bytes({"v": MANIFEST_VERSION, "episodes": entries}))


def _segment_bytes(item: Any) -> bytes:
    if isinstance(item, (bytes, bytearray, memoryview)):
        return bytes(item)
    if isinstance(item, str):
        return item.encode("utf-8")
    if isinstance(item, int):
        return str(item).encode("utf-8")
    if isinstance(item, Mapping):
        if "base64" in item and item["base64"] is not None:
            return base64.b64decode(str(item["base64"]))
        if "bytes" in item and item["bytes"] is not None:
            raw = item["bytes"]
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw)
            return bytes(int(chunk) for chunk in raw)
        for key in ("data", "content", "text", "payload", "body", "value"):
            if key in item and item[key] is not None:
                raw = item[key]
                if isinstance(raw, str):
                    if str(item.get("encoding", "")).lower() == "base64":
                        return base64.b64decode(raw)
                    return raw.encode("utf-8")
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    return bytes(raw)
                if isinstance(raw, Sequence):
                    return bytes(int(chunk) for chunk in raw)
    raise ValueError("cannot coerce segment payload: %r" % (item,))


@dataclass(frozen=True)
class Segment:
    """One content-addressed piece of an episode manuscript."""

    digest: str
    length: int
    data: bytes | None = field(default=None, compare=False, repr=False)

    @classmethod
    def from_content(cls, content: Any) -> "Segment":
        raw = _segment_bytes(content)
        return cls(segment_digest(raw), len(raw), raw)

    @classmethod
    def from_ref(cls, ref: Any) -> "Segment":
        if isinstance(ref, Segment):
            return ref
        if isinstance(ref, Mapping):
            digest = ref.get("digest") or ref.get("sha256") or ref.get("id")
            if digest is None:
                return cls.from_content(ref)
            length = ref.get("length", ref.get("size", ref.get("bytes")))
            return cls(str(digest), int(length) if length is not None else 0)
        if isinstance(ref, str) and len(ref) == 64:
            return cls(ref, 0)
        return cls.from_content(ref)


@dataclass(frozen=True)
class Episode:
    """A radio episode: issue number, replay date and ordered segments."""

    episode_no: int
    replay_date: str
    segments: tuple[Segment, ...]
    title: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.episode_no, int) or isinstance(self.episode_no, bool):
            object.__setattr__(self, "episode_no", int(self.episode_no))
        if self.episode_no < 0:
            raise ValueError("episode_no must be non-negative")
        object.__setattr__(self, "replay_date", normalize_replay_date(self.replay_date))
        segments = tuple(self.segments)
        for seg in segments:
            if not isinstance(seg, Segment):
                raise TypeError("Episode segments must be Segment instances")
        object.__setattr__(self, "segments", segments)

    @property
    def date_ordinal(self) -> int:
        return date.fromisoformat(self.replay_date).toordinal()

    @property
    def digests(self) -> list[str]:
        return [segment.digest for segment in self.segments]

    @property
    def fingerprint(self) -> str:
        return episode_fingerprint(
            episode_no=self.episode_no,
            replay_date=self.replay_date,
            segment_digests=self.digests,
        )

    @property
    def total_bytes(self) -> int:
        return sum(segment.length for segment in self.segments)

    @property
    def manuscript_bytes(self) -> bytes:
        return b"".join(segment.data or b"" for segment in self.segments)


def _first_key(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def coerce_episode(value: Any) -> Episode:
    """Normalize an ``Episode`` or a JSON-friendly episode mapping."""
    if isinstance(value, Episode):
        return value
    if not isinstance(value, Mapping):
        raise ValueError("episode must be an object")
    episode_no = _first_key(value, "episode_no", "issue_no", "no", "number")
    if episode_no is None:
        raise ValueError("episode requires episode_no")
    replay_date = _first_key(value, "replay_date", "air_date", "broadcast_date",
                             "date", "replay_at")
    raw_segments = _first_key(value, "segments", "parts", "chunks",
                              "pieces", "fragment")
    if raw_segments is None:
        manuscript = _first_key(value, "manuscript", "script", "original", "text")
        if manuscript is None:
            raise ValueError("episode %s requires segments or manuscript" % episode_no)
        raw_segments = manuscript if isinstance(manuscript, Sequence) and not isinstance(manuscript, str) else [manuscript]
    if isinstance(raw_segments, (bytes, bytearray)):
        raw_segments = [raw_segments]
    if not isinstance(raw_segments, Sequence) or isinstance(raw_segments, str):
        raise ValueError("episode segments must be a list")
    segments = tuple(Segment.from_ref(item) for item in raw_segments)
    title = _first_key(value, "title", "name")
    return Episode(
        episode_no=int(episode_no),
        replay_date=replay_date,
        segments=segments,
        title=str(title) if title is not None else None,
    )


def read_catalog(payload: Any) -> list[Episode]:
    """Accept a catalog list or ``{"episodes": [...]}`` envelope."""
    if isinstance(payload, Mapping):
        for key in ("episodes", "catalog", "items", "programs"):
            if key in payload:
                payload = payload[key]
                break
        else:
            payload = [payload]
    if not isinstance(payload, Sequence) or isinstance(payload, str):
        raise ValueError("catalog must be a list of episodes")
    return [coerce_episode(item) for item in payload]


class Record(dict):
    """JSON-friendly manifest record that also supports attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


# ---------------------------------------------------------------------------
# One library
# ---------------------------------------------------------------------------

class ArchiveLibrary:
    """A content-addressed segment store with an episode index and a cap."""

    def __init__(self, root: str | Path, *, capacity_bytes: int | None = None,
                 capacity_episodes: int | None = None, capacity: int | None = None,
                 max_bytes: int | None = None, max_episodes: int | None = None,
                 name: str | None = None, offline: bool = False,
                 read_only: bool = False):
        self.root = Path(root)
        if capacity_bytes is None:
            capacity_bytes = max_bytes if max_bytes is not None else capacity
        self.capacity_bytes = None if capacity_bytes is None else int(capacity_bytes)
        self.capacity_episodes = (
            capacity_episodes if capacity_episodes is not None else max_episodes
        )
        self.capacity_episodes = (
            None if self.capacity_episodes is None else int(self.capacity_episodes)
        )
        self.name = name or self.root.name
        self._forced_offline = bool(offline)
        self.read_only = bool(read_only)
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self._manifest_cache: Record | None = None
        self.objects_dir = self.root / DEFAULT_OBJECT_DIR
        self.db_path = self.root / INDEX_NAME
        self.root.mkdir(parents=True, exist_ok=True)
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._load_and_persist_config()

    # -- connection / schema ------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def _init_schema(self) -> None:
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS archive_meta(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS segment(
                    digest TEXT PRIMARY KEY,
                    length INTEGER NOT NULL CHECK(length >= 0)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS episode(
                    episode_no INTEGER PRIMARY KEY CHECK(episode_no >= 0),
                    replay_date TEXT NOT NULL,
                    date_ordinal INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT,
                    segment_count INTEGER NOT NULL,
                    bytes INTEGER NOT NULL,
                    stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS episode_segment(
                    episode_no INTEGER NOT NULL
                        REFERENCES episode(episode_no) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    digest TEXT NOT NULL REFERENCES segment(digest),
                    length INTEGER NOT NULL,
                    PRIMARY KEY(episode_no, position)
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_episode_date "
                       "ON episode(date_ordinal DESC, episode_no DESC)")

    def _read_meta(self) -> dict[str, str]:
        if not self.db_path.exists():
            return {}
        with closing(self._connect()) as db:
            return {row["key"]: row["value"]
                    for row in db.execute("SELECT key, value FROM archive_meta")}

    def _load_and_persist_config(self) -> None:
        meta = self._read_meta()
        if self.capacity_bytes is None and meta.get("capacity_bytes"):
            self.capacity_bytes = int(meta["capacity_bytes"])
        if self.capacity_episodes is None and meta.get("capacity_episodes"):
            self.capacity_episodes = int(meta["capacity_episodes"])
        if name := meta.get("name"):
            if not name or self.name == self.root.name:
                self.name = name
        values = {
            "capacity_bytes": "" if self.capacity_bytes is None else str(self.capacity_bytes),
            "capacity_episodes": "" if self.capacity_episodes is None else str(self.capacity_episodes),
            "name": self.name,
        }
        with closing(self._connect()) as db:
            for key, value in values.items():
                db.execute("INSERT INTO archive_meta(key, value) VALUES(?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (key, value))

    # -- availability --------------------------------------------------------

    def is_available(self) -> bool:
        if self._forced_offline:
            return False
        try:
            return self.root.is_dir() and self.db_path.is_file()
        except OSError:
            return False

    def mark_offline(self, offline: bool = True) -> None:
        self._forced_offline = bool(offline)
        self._invalidate_cache()

    def mark_online(self) -> None:
        self.mark_offline(False)

    def _require_index(self) -> None:
        if self._forced_offline:
            raise LibraryUnavailable("library %r is marked offline" % self.name)
        if not self.db_path.exists():
            raise LibraryUnavailable(
                "library %r index is missing: %s" % (self.name, self.db_path))

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._manifest_cache = None

    # -- accounting ---------------------------------------------------------

    def used_bytes(self) -> int:
        self._require_index()
        with closing(self._connect()) as db:
            return int(db.execute("SELECT COALESCE(SUM(length), 0) FROM segment")
                       .fetchone()[0])

    def episode_count(self) -> int:
        self._require_index()
        with closing(self._connect()) as db:
            return int(db.execute("SELECT COUNT(*) FROM episode").fetchone()[0])

    def object_path(self, digest: str) -> Path:
        return self.objects_dir / digest

    def _write_segment_file(self, digest: str, data: bytes) -> None:
        target = self.object_path(digest)
        if target.exists() and target.stat().st_size == len(data):
            return
        fd, tmp_name = tempfile.mkstemp(prefix=".seg-", dir=self.objects_dir)
        os.close(fd)
        temporary = Path(tmp_name)
        try:
            with temporary.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            directory = os.open(self.objects_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    # -- ingestion ----------------------------------------------------------

    def add_episode(self, episode: Episode | Mapping[str, Any]) -> Record:
        """Archive one episode idempotently.

        Re-archiving the same issue number with identical content is a
        no-op that returns the same stable fingerprint and consumes no
        additional capacity or episode slot.
        """
        ep = coerce_episode(episode)
        if self.read_only:
            raise ArchiveError("library %r is read-only" % self.name,
                                code="library_read_only", status=403)
        with self._lock:
            self._require_index()
            db = self._connect()
            added_bytes = 0
            used_before = 0
            try:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT fingerprint FROM episode WHERE episode_no=?",
                    (ep.episode_no,)).fetchone()
                if existing is not None:
                    if existing["fingerprint"] == ep.fingerprint:
                        db.commit()
                        record = self._episode_record(db, ep.episode_no)
                        record["unchanged"] = True
                        return record
                    raise ArchiveConflict(
                        "episode %s already archived with different content"
                        % ep.episode_no)
                if self.capacity_episodes is not None:
                    count = int(db.execute("SELECT COUNT(*) FROM episode")
                                .fetchone()[0])
                    if count >= self.capacity_episodes:
                        raise CapacityExceeded(
                            "library %r episode capacity %d reached"
                            % (self.name, self.capacity_episodes),
                            code="archive_episode_capacity")
                stored = {row["digest"]: int(row["length"])
                          for row in db.execute("SELECT digest, length FROM segment")}
                used_before = sum(stored.values())
                new_segments: list[Segment] = []
                seen_new: set[str] = set()
                for seg in ep.segments:
                    # The same content segment may recur at several positions
                    # inside one episode; storage charges it once.
                    if seg.digest not in stored and seg.digest not in seen_new:
                        seen_new.add(seg.digest)
                        added_bytes += seg.length
                        new_segments.append(seg)
                if (self.capacity_bytes is not None
                        and used_before + added_bytes > self.capacity_bytes):
                    raise CapacityExceeded(
                        "library %r byte capacity %d exceeded: used %d, "
                        "incoming unique segments %d"
                        % (self.name, self.capacity_bytes, used_before, added_bytes))
                for seg in new_segments:
                    if seg.data is None:
                        raise ArchiveError(
                            "new segment %s has no payload to store" % seg.digest,
                            code="segment_payload_missing")
                    self._write_segment_file(seg.digest, seg.data)
                    db.execute("INSERT INTO segment(digest, length) VALUES(?, ?)",
                               (seg.digest, seg.length))
                db.execute(
                    "INSERT INTO episode(episode_no, replay_date, date_ordinal, "
                    "fingerprint, title, segment_count, bytes) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (ep.episode_no, ep.replay_date, ep.date_ordinal,
                     ep.fingerprint, ep.title, len(ep.segments), ep.total_bytes))
                db.executemany(
                    "INSERT INTO episode_segment(episode_no, position, digest, length) "
                    "VALUES(?, ?, ?, ?)",
                    [(ep.episode_no, position, seg.digest, seg.length)
                     for position, seg in enumerate(ep.segments)])
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
        self._invalidate_cache()
        record = self.get_episode(ep.episode_no)
        record["unchanged"] = False
        record["added_bytes"] = added_bytes
        record["used_bytes"] = used_before + added_bytes
        return record

    # -- reads --------------------------------------------------------------

    @staticmethod
    def _segment_records(db: sqlite3.Connection, episode_no: int) -> list[Record]:
        rows = db.execute(
            "SELECT position, digest, length FROM episode_segment "
            "WHERE episode_no=? ORDER BY position", (episode_no,)).fetchall()
        return [Record({"position": int(row["position"]),
                        "digest": row["digest"],
                        "length": int(row["length"])}) for row in rows]

    def _episode_record(self, db: sqlite3.Connection, episode_no: int) -> Record:
        row = db.execute("SELECT * FROM episode WHERE episode_no=?",
                         (episode_no,)).fetchone()
        if row is None:
            raise KeyError(episode_no)
        return Record({
            "episode_no": int(row["episode_no"]),
            "replay_date": row["replay_date"],
            "date_ordinal": int(row["date_ordinal"]),
            "title": row["title"],
            "fingerprint": row["fingerprint"],
            "segment_count": int(row["segment_count"]),
            "bytes": int(row["bytes"]),
            "segments": self._segment_records(db, episode_no),
        })

    def get_episode(self, episode_no: int) -> Record:
        self._require_index()
        with closing(self._connect()) as db:
            try:
                return self._episode_record(db, int(episode_no))
            except KeyError:
                raise ArchiveError("episode %s is not retained in library %r"
                                   % (episode_no, self.name),
                                   code="episode_not_found", status=404) from None

    def has_episode(self, episode_no: int) -> bool:
        try:
            self._require_index()
        except LibraryUnavailable:
            return False
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM episode WHERE episode_no=?",
                              (int(episode_no),)).fetchone() is not None

    def list_episodes(self) -> list[Record]:
        """All retained episodes ordered by issue number ascending."""
        self._require_index()
        with closing(self._connect()) as db:
            numbers = [int(row["episode_no"]) for row in db.execute(
                "SELECT episode_no FROM episode ORDER BY episode_no")]
            return [self._episode_record(db, no) for no in numbers]

    def _episode_files_present(self, episode: Mapping[str, Any]) -> bool:
        for seg in episode.get("segments", []):
            path = self.object_path(seg["digest"])
            try:
                if not path.is_file() or path.stat().st_size != int(seg["length"]):
                    return False
            except OSError:
                return False
        return True

    def episode_is_complete(self, episode_no: int) -> bool:
        try:
            return self._episode_files_present(self.get_episode(episode_no))
        except (KeyError, LibraryUnavailable, OSError):
            return False

    def newest_episode(self, *, complete: bool = True) -> Record | None:
        """The episode with the newest replay date (issue number breaks ties)."""
        candidates = self.list_episodes()
        candidates.sort(key=lambda ep: (ep["date_ordinal"], ep["episode_no"]),
                        reverse=True)
        for episode in candidates:
            if not complete or self._episode_files_present(episode):
                return episode
        return None

    def complete_episodes(self) -> list[Record]:
        return [ep for ep in self.list_episodes()
                if self._episode_files_present(ep)]

    def manifest(self, *, refresh: bool = False) -> Record:
        """Return the metadata-only retention manifest (cached after writes)."""
        with self._cache_lock:
            if self._manifest_cache is not None and not refresh:
                # A forced outage or an externally removed index must not be
                # hidden by a cached healthy manifest.
                if self.is_available():
                    return self._manifest_cache
        self._require_index()
        episodes = self.list_episodes()
        with closing(self._connect()) as db:
            used = int(db.execute("SELECT COALESCE(SUM(length), 0) FROM segment")
                       .fetchone()[0])
            segment_count = int(db.execute("SELECT COUNT(*) FROM segment")
                                 .fetchone()[0])
        fingerprint = manifest_fingerprint(episodes)
        manifest = Record({
            "type": "library-manifest",
            "library": self.name,
            "library_id": self.name,
            "root": str(self.root),
            "available": self.is_available(),
            "capacity_bytes": self.capacity_bytes,
            "capacity_episodes": self.capacity_episodes,
            "used_bytes": used,
            "free_bytes": (None if self.capacity_bytes is None
                           else max(0, self.capacity_bytes - used)),
            "episode_count": len(episodes),
            "segment_count": segment_count,
            "fingerprint": fingerprint,
            "backup_fingerprint": fingerprint,
            "episodes": episodes,
        })
        with self._cache_lock:
            self._manifest_cache = manifest
        return manifest

    # -- verification and replay --------------------------------------------

    def verify_episode(self, episode_no: int) -> Record:
        episode = self.get_episode(episode_no)
        checks: list[Record] = []
        all_ok = True
        for seg in episode["segments"]:
            path = self.object_path(seg["digest"])
            check = Record({
                "position": seg["position"],
                "digest": seg["digest"],
                "expected_length": seg["length"],
                "exists": path.is_file(),
                "ok": False,
            })
            if path.is_file():
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(65536), b""):
                        digest.update(chunk)
                        size += len(chunk)
                observed = digest.hexdigest()
                check.update({
                    "observed_digest": observed,
                    "observed_length": size,
                    "ok": observed == seg["digest"] and size == int(seg["length"]),
                })
            else:
                check.update({"observed_digest": None, "observed_length": 0})
            all_ok = all_ok and bool(check["ok"])
            checks.append(check)
        return Record({
            "episode_no": int(episode_no),
            "replay_date": episode["replay_date"],
            "fingerprint": episode["fingerprint"],
            "verified": all_ok,
            "segments": checks,
        })

    def restore(self, episode_no: int, *, verify: bool = True,
                encoding: str | None = "utf-8") -> Record:
        """Reassemble an episode in position order and check every segment."""
        episode = self.get_episode(episode_no)
        verification = self.verify_episode(episode_no) if verify else None
        if verify and not verification["verified"]:
            failed = [c for c in verification["segments"] if not c["ok"]]
            first = failed[0] if failed else {}
            if not first.get("exists", True):
                raise SegmentMissing(
                    "episode %s segment %s is missing"
                    % (episode_no, first.get("digest")))
            raise SegmentCorrupt(
                "episode %s segment %s fingerprint mismatch"
                % (episode_no, first.get("digest")))
        parts: list[bytes] = []
        segment_output: list[Record] = []
        for seg in episode["segments"]:
            path = self.object_path(seg["digest"])
            if not path.is_file():
                raise SegmentMissing(
                    "episode %s segment %s is missing" % (episode_no, seg["digest"]))
            data = path.read_bytes()
            parts.append(data)
            item = Record({
                "position": seg["position"],
                "digest": seg["digest"],
                "length": len(data),
                "ok": True,
            })
            if encoding is not None:
                try:
                    item["text"] = data.decode(encoding)
                except UnicodeDecodeError:
                    item["text"] = None
                    item["base64"] = base64.b64encode(data).decode("ascii")
            segment_output.append(item)
        manuscript_bytes = b"".join(parts)
        result = Record({
            "episode_no": int(episode_no),
            "replay_date": episode["replay_date"],
            "title": episode.get("title"),
            "fingerprint": episode["fingerprint"],
            "verified": True if verify else None,
            "segment_count": len(segment_output),
            "segment_sha256": sha256_hex(manuscript_bytes),
            "byte_length": len(manuscript_bytes),
            "segments": segment_output,
            "manuscript": None,
            "manuscript_base64": None,
        })
        if encoding is not None:
            try:
                result["manuscript"] = manuscript_bytes.decode(encoding)
            except UnicodeDecodeError:
                result["manuscript"] = None
                result["manuscript_base64"] = base64.b64encode(
                    manuscript_bytes).decode("ascii")
        return result

    # -- retention replacement ---------------------------------------------

    def delete_episode(self, episode_no: int) -> bool:
        """Remove an episode and prune segments no longer referenced."""
        with self._lock:
            self._require_index()
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                existed = db.execute("SELECT 1 FROM episode WHERE episode_no=?",
                                    (int(episode_no),)).fetchone()
                if existed is None:
                    db.commit()
                    return False
                db.execute("DELETE FROM episode WHERE episode_no=?",
                           (int(episode_no),))
                orphans = [row["digest"] for row in db.execute(
                    "SELECT digest FROM segment WHERE digest NOT IN "
                    "(SELECT DISTINCT digest FROM episode_segment)")]
                for digest in orphans:
                    db.execute("DELETE FROM segment WHERE digest=?", (digest,))
                    try:
                        self.object_path(digest).unlink(missing_ok=True)
                    except OSError:
                        pass
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
        self._invalidate_cache()
        return True


# ---------------------------------------------------------------------------
# Retention planning: the count / recency trade-off
# ---------------------------------------------------------------------------

POLICY_ALIASES = {
    "count": "count", "max-count": "count", "max_episodes": "count",
    "episodes": "count", "archive": "count", "多留期": "count",
    "newest": "newest", "latest": "newest", "recency": "newest",
    "date": "newest", "replay": "newest", "复播日期": "newest",
}


def normalize_policy(policy: str | None) -> str:
    if policy is None:
        return "count"
    key = str(policy).strip().lower().replace("-", "_").replace(" ", "_")
    key = key.replace("max_episodes", "count")
    if key in POLICY_ALIASES:
        return POLICY_ALIASES[key]
    if str(policy) in POLICY_ALIASES:
        return POLICY_ALIASES[str(policy)]
    raise ValueError("unknown retention policy: %r (use 'count' or 'newest')"
                     % policy)


def _segment_lengths(episodes: Sequence[Episode]) -> dict[str, int]:
    lengths: dict[str, int] = {}
    for episode in episodes:
        for seg in episode.segments:
            previous = lengths.get(seg.digest)
            if previous is not None and previous != seg.length:
                raise ArchiveError(
                    "segment %s is declared with conflicting lengths %d and %d"
                    % (seg.digest, previous, seg.length),
                    code="segment_conflict")
            lengths[seg.digest] = seg.length
    return lengths


def incremental_cost(episode: Episode, held: Any,
                     seg_lengths: Mapping[str, int]) -> int:
    """Bytes newly occupied by an episode given segments already stored.

    Repeated positions inside one episode reference the same content and
    count once, matching content-addressed storage.
    """
    return sum(int(seg_lengths[digest])
               for digest in dict.fromkeys(episode.digests)
               if digest not in held)


def _plan_summary(policy: str, episodes: Sequence[Episode],
                  selected_nos: Sequence[int], capacity_bytes: int | None,
                  capacity_episodes: int | None,
                  seg_lengths: Mapping[str, int]) -> Record:
    chosen = [ep for ep in episodes if ep.episode_no in set(selected_nos)]
    held: set[str] = set()
    used_bytes = 0
    for episode in chosen:
        for digest in episode.digests:
            if digest not in held:
                held.add(digest)
                used_bytes += int(seg_lengths.get(digest, 0))
    newest = max(chosen, key=lambda ep: (ep.date_ordinal, ep.episode_no),
                 default=None)
    ordered = sorted(chosen, key=lambda ep: (ep.date_ordinal, ep.episode_no),
                     reverse=True)
    return Record({
        "policy": policy,
        "strategy": policy,
        "capacity_bytes": capacity_bytes,
        "capacity_episodes": capacity_episodes,
        "episode_nos": sorted(int(no) for no in selected_nos),
        "episode_count": len(selected_nos),
        "used_bytes": used_bytes,
        "free_bytes": (None if capacity_bytes is None
                       else max(0, capacity_bytes - used_bytes)),
        "unique_segment_count": len(held),
        "newest_episode_no": newest.episode_no if newest else None,
        "newest_replay_date": newest.replay_date if newest else None,
        "newest_date_ordinal": newest.date_ordinal if newest else None,
        "fingerprint": manifest_fingerprint(
            [{"episode_no": ep.episode_no, "fingerprint": ep.fingerprint}
             for ep in sorted(chosen, key=lambda ep: ep.episode_no)]),
        "episodes": [Record({
            "episode_no": ep.episode_no,
            "replay_date": ep.replay_date,
            "date_ordinal": ep.date_ordinal,
            "title": ep.title,
            "fingerprint": ep.fingerprint,
            "segment_count": len(ep.segments),
            "bytes": ep.total_bytes,
        }) for ep in ordered],
    })


def _plan_newest(episodes: Sequence[Episode], capacity_bytes: int | None,
                 capacity_episodes: int | None,
                 seg_lengths: Mapping[str, int]) -> list[int]:
    """Recency-first greedy: keep the newest feasible episode first."""
    ordered = sorted(episodes, key=lambda ep: (ep.date_ordinal, ep.episode_no),
                     reverse=True)
    held: set[str] = set()
    used = 0
    chosen: list[int] = []
    for episode in ordered:
        incremental = incremental_cost(episode, held, seg_lengths)
        if capacity_bytes is not None and used + incremental > capacity_bytes:
            continue
        if capacity_episodes is not None and len(chosen) >= capacity_episodes:
            break
        chosen.append(episode.episode_no)
        held.update(episode.digests)
        used += incremental
    return chosen


def _greedy_select(ordered: Sequence[Episode], capacity_bytes: int | None,
                   capacity_episodes: int | None,
                   seg_lengths: Mapping[str, int],
                   *, by_incremental: bool = False) -> list[int]:
    held: set[str] = set()
    used = 0
    chosen: list[int] = []
    pending = list(ordered)
    if not by_incremental:
        for episode in pending:
            incremental = incremental_cost(episode, held, seg_lengths)
            if capacity_bytes is None or used + incremental <= capacity_bytes:
                if capacity_episodes is None or len(chosen) < capacity_episodes:
                    chosen.append(episode.episode_no)
                    held.update(episode.digests)
                    used += incremental
        return chosen
    # Best-fit greedy: repeatedly take the feasible episode with the
    # smallest incremental shared-segment cost.
    while pending:
        if capacity_episodes is not None and len(chosen) >= capacity_episodes:
            break
        feasible = []
        for episode in pending:
            incremental = incremental_cost(episode, held, seg_lengths)
            if capacity_bytes is None or used + incremental <= capacity_bytes:
                feasible.append((incremental, episode.episode_no, episode))
        if not feasible:
            break
        feasible.sort(key=lambda item: (item[0], item[1]))
        incremental, _no, episode = feasible[0]
        chosen.append(episode.episode_no)
        held.update(episode.digests)
        used += incremental
        pending.remove(episode)
    return chosen


def _plan_count(episodes: Sequence[Episode], capacity_bytes: int | None,
                capacity_episodes: int | None,
                seg_lengths: Mapping[str, int]) -> list[int]:
    """Maximum-cardinality retention under shared-segment byte cost.

    Exact branch-and-bound search over episode inclusion, seeded by several
    greedy orderings.  Operational fixtures are small; a node budget keeps
    pathological catalogs bounded and falls back to the best greedy set.
    """
    n = len(episodes)
    if n == 0:
        return []
    standalone = [sum(seg.length for seg in ep.segments) for ep in episodes]
    order = sorted(range(n), key=lambda i: (standalone[i], episodes[i].episode_no))
    ordered = [episodes[i] for i in order]
    by_no = {ep.episode_no: ep for ep in episodes}

    def cost_of(nos: Sequence[int]) -> int:
        held: set[str] = set()
        total = 0
        for no in nos:
            for digest in by_no[int(no)].digests:
                if digest not in held:
                    held.add(digest)
                    total += int(seg_lengths[digest])
        return total

    seeds = [
        _greedy_select(ordered, capacity_bytes, capacity_episodes, seg_lengths),
        _greedy_select(sorted(episodes, key=lambda ep: ep.episode_no),
                       capacity_bytes, capacity_episodes, seg_lengths),
        _greedy_select(sorted(episodes,
                              key=lambda ep: (ep.date_ordinal, ep.episode_no),
                              reverse=True),
                       capacity_bytes, capacity_episodes, seg_lengths),
        _greedy_select(ordered, capacity_bytes, capacity_episodes,
                       seg_lengths, by_incremental=True),
    ]
    best = max(seeds, key=lambda nos: (len(nos), -cost_of(nos)))
    best_nos = list(best)
    best_count = len(best_nos)
    best_cost = cost_of(best_nos)
    if capacity_episodes is not None and best_count >= capacity_episodes:
        return best_nos
    if best_count >= n:
        return best_nos

    node_budget = 200_000
    nodes = 0
    stopped = False

    def dfs(i: int, held: frozenset[str], used: int,
            chosen: tuple[int, ...]) -> None:
        nonlocal best_nos, best_count, best_cost, nodes, stopped
        nodes += 1
        if nodes > node_budget:
            stopped = True
            return
        chosen_nos = [ordered[j].episode_no for j in chosen]
        if (len(chosen) > best_count
                or (len(chosen) == best_count and used < best_cost)):
            best_count = len(chosen)
            best_cost = used
            best_nos = chosen_nos
        if i == n or stopped:
            return
        if capacity_episodes is not None and len(chosen) >= capacity_episodes:
            return
        if len(chosen) + (n - i) <= best_count:
            return
        ep = ordered[i]
        incremental = incremental_cost(ep, held, seg_lengths)
        if capacity_bytes is None or used + incremental <= capacity_bytes:
            dfs(i + 1, held | frozenset(ep.digests), used + incremental,
                chosen + (i,))
            if stopped:
                return
        dfs(i + 1, held, used, chosen)

    dfs(0, frozenset(), 0, ())
    return best_nos


def plan_retention(catalog: Sequence[Episode | Mapping[str, Any]],
                  capacity_bytes: int | None = None, *,
                  policy: str = "count",
                  capacity_episodes: int | None = None) -> Record:
    """Choose the episodes a library should retain under its capacity."""
    episodes = [item if isinstance(item, Episode) else coerce_episode(item)
                for item in catalog]
    policy_name = normalize_policy(policy)
    seg_lengths = _segment_lengths(episodes)
    if policy_name == "newest":
        selected = _plan_newest(episodes, capacity_bytes, capacity_episodes,
                                 seg_lengths)
    else:
        selected = _plan_count(episodes, capacity_bytes, capacity_episodes,
                               seg_lengths)
    return _plan_summary(policy_name, episodes, selected, capacity_bytes,
                          capacity_episodes, seg_lengths)


def compare_plans(catalog: Sequence[Episode | Mapping[str, Any]],
                  capacity_bytes: int | None = None, *,
                  capacity_episodes: int | None = None) -> Record:
    """Compute both storage methods and the explicit count/date trade-off."""
    episodes = [item if isinstance(item, Episode) else coerce_episode(item)
                for item in catalog]
    count_plan = plan_retention(episodes, capacity_bytes, policy="count",
                                capacity_episodes=capacity_episodes)
    newest_plan = plan_retention(episodes, capacity_bytes, policy="newest",
                                 capacity_episodes=capacity_episodes)
    count_nos = set(count_plan["episode_nos"])
    newest_nos = set(newest_plan["episode_nos"])
    count_date = count_plan["newest_date_ordinal"]
    newest_date = newest_plan["newest_date_ordinal"]
    date_gain = (None if count_date is None or newest_date is None
                 else int(newest_date) - int(count_date))
    episode_gain = int(count_plan["episode_count"]) - int(newest_plan["episode_count"])
    if episode_gain > 0 and (date_gain or 0) > 0:
        verdict = "count_method_keeps_more_episodes_but_older_replay_date"
    elif episode_gain < 0 and (date_gain or 0) < 0:
        verdict = "newest_method_keeps_newer_date_but_fewer_episodes"
    elif episode_gain > 0:
        verdict = "count_method_keeps_more_episodes"
    elif (date_gain or 0) > 0:
        verdict = "newest_method_keeps_newer_replay_date"
    else:
        verdict = "plans_are_equivalent"
    return Record({
        "capacity_bytes": capacity_bytes,
        "capacity_episodes": capacity_episodes,
        "count": count_plan,
        "newest": newest_plan,
        "tradeoff": Record({
            "count_episode_count": count_plan["episode_count"],
            "newest_episode_count": newest_plan["episode_count"],
            "episode_gain_count_minus_newest": episode_gain,
            "count_newest_replay_date": count_plan["newest_replay_date"],
            "newest_newest_replay_date": newest_plan["newest_replay_date"],
            "replay_date_gain_newest_minus_count_days": date_gain,
            "count_retains_extra": sorted(count_nos - newest_nos),
            "newest_retains_extra": sorted(newest_nos - count_nos),
            "verdict": verdict,
            # Human-readable statement of the bargain required by the brief.
            "statement": (
                "换存法若能多留一期，就得牺牲复播日期，反过来也一样"
                if episode_gain != 0 or (date_gain or 0) != 0
                else "两种存法结果一致"),
        }),
    })


# ---------------------------------------------------------------------------
# Dual library
# ---------------------------------------------------------------------------

LIBRARY_ID_ALIASES = {
    "a": "a", "library_a": "a", "lib_a": "a", "primary": "a",
    "first": "a", "left": "a", "one": "a", "1": "a", "甲": "a",
    "b": "b", "library_b": "b", "lib_b": "b", "secondary": "b",
    "second": "b", "right": "b", "two": "b", "2": "b", "乙": "b",
    "all": "all", "both": "all", "dual": "all", "*": "all",
}


def normalize_library_id(library_id: str | None) -> str:
    if library_id is None:
        return "all"
    key = str(library_id).strip().lower()
    if key in LIBRARY_ID_ALIASES:
        return LIBRARY_ID_ALIASES[key]
    if key in ("a", "b"):
        return key
    raise ArchiveError("unknown library id: %r" % library_id,
                        code="unknown_library")


def load_archive_config(path: str | Path) -> Record:
    config_path = Path(path)
    with config_path.open("r", encoding="utf-8") as stream:
        config = json.load(stream)
    if not isinstance(config, dict):
        raise ValueError("archive config must be a JSON object")
    return Record(config)


class DualArchive:
    """Two independent :class:`ArchiveLibrary` instances with failover views."""

    def __init__(self, libraries: Any = None, *extra: Any,
                 root_a: str | Path | None = None,
                 root_b: str | Path | None = None,
                 capacity_a: int | None = None,
                 capacity_b: int | None = None,
                 capacity_bytes_a: int | None = None,
                 capacity_bytes_b: int | None = None,
                 roots: Sequence[Any] | None = None,
                 capacities: Sequence[int | None] | None = None,
                 ids: Sequence[str] | None = None,
                 offline_a: bool = False, offline_b: bool = False,
                 name: str = "dual-library-archive"):
        self.name = name
        if capacity_a is None:
            capacity_a = capacity_bytes_a
        if capacity_b is None:
            capacity_b = capacity_bytes_b
        specs: list[tuple[str | None, Any, int | None, bool]] = []
        if isinstance(libraries, Mapping):
            for key, value in libraries.items():
                cap = None
                offline = False
                if isinstance(value, Mapping) and not isinstance(value, ArchiveLibrary):
                    cap = value.get("capacity_bytes",
                                     value.get("capacity", value.get("max_bytes")))
                    offline = bool(value.get("offline", False))
                    specs.append((str(key), value.get("root", value.get("path")),
                                  cap, offline))
                else:
                    specs.append((str(key), value, None, False))
        elif isinstance(libraries, (list, tuple)) or libraries is not None \
                and not isinstance(libraries, ArchiveLibrary) and not (
                    isinstance(libraries, (str, Path))):
            seq = list(libraries) + list(extra)
            for position, value in enumerate(seq):
                specs.append((None, value,
                              capacities[position] if capacities and position < len(capacities) else None,
                              False))
        elif isinstance(libraries, ArchiveLibrary):
            specs.append((None, libraries, None, False))
            for value in extra:
                specs.append((None, value, None, False))
        elif root_a is not None or root_b is not None:
            specs = [("a", root_a, capacity_a, offline_a),
                     ("b", root_b, capacity_b, offline_b)]
        elif roots is not None:
            for position, root in enumerate(roots):
                cap = capacities[position] if capacities and position < len(capacities) else None
                specs.append((None, root, cap, False))
        elif libraries is not None:
            # A single path-like first positional argument.
            specs = [(None, libraries,
                      capacities[0] if capacities else None, False)]
            specs.extend((None, value,
                          capacities[i + 1] if capacities and i + 1 < len(capacities) else None,
                          False) for i, value in enumerate(extra))
        else:
            raise ArchiveError("DualArchive requires two libraries or roots",
                                code="archive_config_required", status=400)

        if ids is not None:
            if len(ids) != len(specs):
                raise ValueError("ids length must match library count")
            assigned_ids = [str(value) for value in ids]
        else:
            defaults = ["a", "b", "c", "d"]
            assigned_ids = [
                spec_id if spec_id is not None
                else (defaults[position] if position < len(defaults)
                      else "lib%d" % (position + 1))
                for position, (spec_id, _spec, _cap, _off) in enumerate(specs)
            ]
        self.libraries: dict[str, ArchiveLibrary] = {}
        self.ids: list[str] = []
        for position, (lid, spec, cap, offline) in enumerate(specs):
            lib_id = assigned_ids[position]
            if isinstance(spec, ArchiveLibrary):
                library = spec
            elif isinstance(spec, Mapping):
                library = ArchiveLibrary(
                    spec.get("root", spec.get("path")),
                    capacity_bytes=cap or spec.get("capacity_bytes",
                                                   spec.get("capacity")),
                    capacity_episodes=spec.get("capacity_episodes",
                                               spec.get("max_episodes")),
                    name=spec.get("name", lib_id),
                    offline=offline or bool(spec.get("offline", False)))
            else:
                library = ArchiveLibrary(
                    spec, capacity_bytes=cap, name=lib_id, offline=offline)
            self.libraries[lib_id] = library
            self.ids.append(lib_id)

    @classmethod
    def from_config(cls, config: str | Path | Mapping[str, Any]) -> "DualArchive":
        if isinstance(config, (str, Path)):
            config = load_archive_config(config)
        config = dict(config)
        libraries_cfg = config.get("libraries")
        if isinstance(libraries_cfg, Mapping) and libraries_cfg:
            return cls(dict(libraries_cfg), name=config.get("name",
                       "dual-library-archive"))
        return cls(root_a=config.get("root_a") or config.get("library_a_root")
                   or config.get("a_root"),
                   root_b=config.get("root_b") or config.get("library_b_root")
                   or config.get("b_root"),
                   capacity_a=config.get("capacity_a",
                                         config.get("capacity_a_bytes")),
                   capacity_b=config.get("capacity_b",
                                         config.get("capacity_b_bytes")),
                   name=config.get("name", "dual-library-archive"))

    # -- convenient aliases -------------------------------------------------

    @property
    def a(self) -> ArchiveLibrary:
        return self.libraries["a"]

    @property
    def b(self) -> ArchiveLibrary:
        return self.libraries["b"]

    @property
    def primary(self) -> ArchiveLibrary:
        return self.libraries.get("a", self.libraries[self.ids[0]])

    @property
    def secondary(self) -> ArchiveLibrary:
        return self.libraries.get("b", self.libraries[self.ids[-1]])

    def __getitem__(self, library_id: str) -> ArchiveLibrary:
        return self.libraries[normalize_library_id(library_id)]

    def library(self, library_id: str | None = None) -> ArchiveLibrary:
        normalized = normalize_library_id(library_id)
        if normalized == "all":
            raise ArchiveError("a specific library id is required",
                                code="library_id_required", status=400)
        if normalized not in self.libraries:
            raise ArchiveError("unknown library id: %r" % library_id,
                                code="unknown_library")
        return self.libraries[normalized]

    def target_ids(self, libraries: Any = None) -> list[str]:
        normalized = normalize_library_id(libraries)
        if normalized == "all":
            return list(self.ids)
        return [normalized]

    def available_libraries(self) -> list[tuple[str, ArchiveLibrary]]:
        return [(lid, lib) for lid, lib in
                ((lid, self.libraries[lid]) for lid in self.ids)
                if lib.is_available()]

    # -- manifest query (the hot path) --------------------------------------

    def manifest(self, library_id: str | None = None,
                 *, available_only: bool = True) -> Record:
        """Return the dual retention manifest; dead libraries are reported."""
        if library_id is not None and normalize_library_id(library_id) != "all":
            lib = self.library(library_id)
            if available_only and not lib.is_available():
                raise LibraryUnavailable("library %r is offline" % library_id)
            return lib.manifest()
        entries: list[Record] = []
        survivors: list[str] = []
        offline: list[str] = []
        for lid in self.ids:
            lib = self.libraries[lid]
            try:
                entry = lib.manifest()
                entry["library_id"] = lid
                if entry.get("available", lib.is_available()):
                    survivors.append(lid)
                else:
                    offline.append(lid)
                entries.append(entry)
            except (OSError, sqlite3.Error, ArchiveError) as exc:
                offline.append(lid)
                entries.append(Record({
                    "type": "library-manifest",
                    "library": lib.name,
                    "library_id": lid,
                    "root": str(lib.root),
                    "available": False,
                    "capacity_bytes": lib.capacity_bytes,
                    "capacity_episodes": lib.capacity_episodes,
                    "used_bytes": None,
                    "free_bytes": None,
                    "episode_count": 0,
                    "segment_count": 0,
                    "fingerprint": None,
                    "backup_fingerprint": None,
                    "episodes": [],
                    "error_code": getattr(exc, "code", "library_unreadable"),
                    "error": str(exc),
                }))
        fingerprint = sha256_hex(canonical_bytes(
            [{"library_id": entry.get("library_id"),
              "fingerprint": entry.get("fingerprint")} for entry in entries]))
        return Record({
            "type": "dual-library-manifest",
            "name": self.name,
            "version": MANIFEST_VERSION,
            "libraries": entries,
            "survivors": survivors,
            "offline": offline,
            "library_count": len(entries),
            "survivor_count": len(survivors),
            "fingerprint": fingerprint,
            "backup_fingerprint": fingerprint,
        })

    # Name aliases used by callers describing the operator workflow.
    query_manifest = manifest
    get_manifest = manifest
    list_manifest = manifest
    retention_list = manifest

    # -- ingestion ----------------------------------------------------------

    def add_episode(self, library_id: str | None,
                    episode: Episode | Mapping[str, Any]) -> Record:
        return self.library(library_id).add_episode(episode)

    def archive_episode(self, episode: Episode | Mapping[str, Any], *,
                        libraries: Any = "all",
                        raise_on_error: bool = True) -> Record:
        """Replicate one episode into the requested libraries."""
        results = Record()
        for lid in self.target_ids(libraries):
            try:
                results[lid] = self.libraries[lid].add_episode(episode)
            except ArchiveError as exc:
                if raise_on_error:
                    raise
                results[lid] = Record({"ok": False, "library_id": lid,
                                        "error_code": exc.code,
                                        "error": str(exc)})
            else:
                results[lid]["ok"] = True
        return results

    replicate = archive_episode

    # -- explicit outage simulation ----------------------------------------

    def set_library_offline(self, library_id: str, offline: bool = True) -> None:
        """Mark one library offline/online (simulates a network outage)."""
        self.library(library_id).mark_offline(offline)

    def mark_library_offline(self, library_id: str = "a",
                              offline: bool = True) -> None:
        self.set_library_offline(library_id, offline)

    # -- two operator seats over survivors ----------------------------------

    def newest_episode(self, library_id: str | None = None,
                       *, complete: bool = True) -> Record | None:
        """Replay desk view: newest restorable episode across survivors."""
        if library_id is not None and normalize_library_id(library_id) != "all":
            episode = self.library(library_id).newest_episode(complete=complete)
            if episode is not None:
                episode["library_id"] = normalize_library_id(library_id)
            return episode
        best: Record | None = None
        best_key: tuple[int, int] | None = None
        best_lib: str | None = None
        for lid, lib in self.available_libraries():
            episode = lib.newest_episode(complete=complete)
            if episode is None:
                continue
            key = (int(episode["date_ordinal"]), int(episode["episode_no"]))
            if best_key is None or key > best_key:
                best, best_key, best_lib = episode, key, lid
        if best is not None:
            best["library_id"] = best_lib
        return best

    def restore_newest(self, *, verify: bool = True,
                       library_id: str | None = None) -> Record:
        """Replay the newest episode from the best surviving library."""
        episode = self.newest_episode(library_id=library_id)
        if episode is None:
            raise ArchiveError(
                "no complete episode is available in any surviving library",
                code="no_restorable_episode", status=409)
        lid = episode.get("library_id") or normalize_library_id(library_id)
        result = self.libraries[lid].restore(int(episode["episode_no"]),
                                              verify=verify)
        result["library_id"] = lid
        result["seat"] = "replay"
        return result

    def restore_episode(self, episode_no: int, *, verify: bool = True,
                        library_id: str | None = None) -> Record:
        """Duty-officer replay by issue number from the surviving library."""
        if library_id is not None and normalize_library_id(library_id) != "all":
            lid = normalize_library_id(library_id)
            result = self.libraries[lid].restore(int(episode_no), verify=verify)
            result["library_id"] = lid
            return result
        errors: list[str] = []
        for lid in self.ids:
            lib = self.libraries[lid]
            if not lib.is_available() or not lib.has_episode(episode_no):
                continue
            try:
                result = lib.restore(int(episode_no), verify=verify)
            except (SegmentMissing, SegmentCorrupt) as exc:
                errors.append("%s: %s" % (lid, exc))
                continue
            result["library_id"] = lid
            result["seat"] = "replay"
            return result
        if errors:
            raise SegmentCorrupt(
                "episode %s could not be restored from any survivor: %s"
                % (episode_no, "; ".join(errors)))
        raise ArchiveError(
            "episode %s is not held by any surviving library" % episode_no,
            code="episode_not_in_survivors", status=404)

    def archive_desk_list(self, *, library_id: str | None = None) -> Record:
        """Archive desk view: the survivor holding the most complete originals."""
        if library_id is not None and normalize_library_id(library_id) != "all":
            lid = normalize_library_id(library_id)
            lib = self.library(lid)
            episodes = lib.list_episodes()
            return Record({
                "seat": "archive",
                "library_id": lid,
                "available": lib.is_available(),
                "episode_count": len(episodes),
                "complete_count": len(lib.complete_episodes()),
                "episodes": episodes,
            })
        survivor_counts = {lid: len(lib.complete_episodes())
                           for lid, lib in self.available_libraries()}
        if not survivor_counts:
            return Record({"seat": "archive", "library_id": None,
                           "available": False, "episode_count": 0,
                           "complete_count": 0, "episodes": [],
                           "survivor_counts": {}})
        winner = max(survivor_counts, key=lambda lid: (survivor_counts[lid], lid))
        lib = self.libraries[winner]
        episodes = lib.list_episodes()
        return Record({
            "seat": "archive",
            "library_id": winner,
            "available": True,
            "episode_count": len(episodes),
            "complete_count": survivor_counts[winner],
            "episodes": episodes,
            "survivor_counts": survivor_counts,
        })

    # -- strategy application -----------------------------------------------

    def plan_for_library(self, library_id: str, catalog: Sequence[Any],
                         policy: str = "count") -> Record:
        lib = self.library(library_id)
        return plan_retention(catalog, lib.capacity_bytes, policy=policy,
                              capacity_episodes=lib.capacity_episodes)

    def apply_strategy(self, library_id: str,
                        catalog: Sequence[Episode | Mapping[str, Any]],
                        policy: str = "count", *, evict: bool = True) -> Record:
        """Plan a storage method against one library cap and make it so."""
        lib = self.library(library_id)
        episodes = [item if isinstance(item, Episode) else coerce_episode(item)
                    for item in catalog]
        plan = plan_retention(episodes, lib.capacity_bytes, policy=policy,
                               capacity_episodes=lib.capacity_episodes)
        by_no = {ep.episode_no: ep for ep in episodes}
        for no in plan["episode_nos"]:
            lib.add_episode(by_no[no])
        removed: list[int] = []
        if evict:
            keep = set(plan["episode_nos"])
            for record in lib.list_episodes():
                if record["episode_no"] not in keep:
                    if lib.delete_episode(record["episode_no"]):
                        removed.append(record["episode_no"])
        plan["applied"] = True
        plan["library_id"] = normalize_library_id(library_id)
        plan["removed_episodes"] = sorted(removed)
        plan["manifest"] = lib.manifest()
        return plan


# Module-level convenience ---------------------------------------------------

def open_dual_archive(*args: Any, **kwargs: Any) -> DualArchive:
    return DualArchive(*args, **kwargs)


def archive_episode_to_library(root: str | Path, episode: Any,
                               capacity_bytes: int | None = None,
                               *, name: str | None = None) -> Record:
    """One-shot helper for callers that only need a single library."""
    return ArchiveLibrary(root, capacity_bytes=capacity_bytes, name=name).add_episode(episode)


# Common alternative class names (same implementation).
Library = ArchiveLibrary
DualLibraryArchive = DualArchive
DualRepository = DualArchive
DualBackup = DualArchive
ArchivePair = DualArchive
TwoLibraryArchive = DualArchive
Archive = DualArchive


