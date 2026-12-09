"""Alternative import path for the dual-library archive (see service.archive)."""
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
    load_archive_config,
    manifest_fingerprint,
    open_dual_archive,
)

DualLibrary = DualArchive
TwoLibraryArchive = DualArchive
Library = ArchiveLibrary

__all__ = [
    "ArchiveError", "ArchiveConflict", "CapacityExceeded",
    "SegmentMissing", "SegmentCorrupt", "LibraryUnavailable",
    "Segment", "Episode", "Record", "ArchiveLibrary", "Library",
    "DualArchive", "DualLibrary", "TwoLibraryArchive",
    "compare_plans", "plan_retention", "coerce_episode", "read_catalog",
    "load_archive_config", "manifest_fingerprint", "open_dual_archive",
]
