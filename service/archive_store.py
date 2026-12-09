"""Alternative import path for the content-addressed archive store.

The canonical implementation is :mod:`service.archive`; this module exists so
tooling written against the ``archive_store`` naming can import the same
classes and functions.
"""
from .archive import (
    ArchiveError,
    ArchiveConflict,
    CapacityExceeded,
    SegmentMissing,
    SegmentCorrupt,
    LibraryUnavailable,
    Segment,
    Episode,
    Record,
    ArchiveLibrary,
    DualArchive,
    compare_plans,
    plan_retention,
    coerce_episode,
    read_catalog,
    segment_digest,
    sha256_hex,
)

ArchiveStore = ArchiveLibrary
ContentAddressedStore = ArchiveLibrary
BackupStore = ArchiveLibrary
DualStore = DualArchive

__all__ = [
    "ArchiveError", "ArchiveConflict", "CapacityExceeded",
    "SegmentMissing", "SegmentCorrupt", "LibraryUnavailable",
    "Segment", "Episode", "Record", "ArchiveLibrary",
    "ArchiveStore", "ContentAddressedStore", "BackupStore",
    "DualArchive", "DualStore",
    "compare_plans", "plan_retention", "coerce_episode", "read_catalog",
    "segment_digest", "sha256_hex",
]
