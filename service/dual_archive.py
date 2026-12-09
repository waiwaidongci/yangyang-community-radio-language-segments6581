"""Compatibility facade for the dual-library archive.

The canonical implementation lives in :mod:`service.archive`.  This module
re-exports the public API under the alternative module path and class names
that operator tooling and regression tests may import.
"""
from .archive import (
    MANIFEST_VERSION,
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
    coerce_episode,
    load_archive_config,
    manifest_fingerprint,
    normalize_policy,
    normalize_replay_date,
    open_dual_archive,
    plan_retention,
    read_catalog,
    segment_digest,
    sha256_hex,
    archive_episode_to_library,
)

# Descriptive aliases for the one-library store.
Library = ArchiveLibrary
ArchiveStore = ArchiveLibrary
BackupLibrary = ArchiveLibrary
Repository = ArchiveLibrary
SegmentStore = ArchiveLibrary

# Descriptive aliases for the two-library aggregate.
DualLibraryArchive = DualArchive
DualRepository = DualArchive
DualBackup = DualArchive
DualArchiveStore = DualArchive
ArchivePair = DualArchive
TwoLibraryArchive = DualArchive

# Functional aliases.
create_dual_archive = open_dual_archive
build_dual_archive = open_dual_archive
plan_dual_archive = compare_plans

__all__ = [
    "MANIFEST_VERSION",
    "ArchiveError", "ArchiveConflict", "CapacityExceeded",
    "SegmentMissing", "SegmentCorrupt", "LibraryUnavailable",
    "Segment", "Episode", "Record",
    "ArchiveLibrary", "Library", "ArchiveStore", "BackupLibrary",
    "Repository", "SegmentStore",
    "DualArchive", "DualLibraryArchive", "DualRepository", "DualBackup",
    "DualArchiveStore", "ArchivePair", "TwoLibraryArchive",
    "compare_plans", "plan_retention", "plan_dual_archive",
    "coerce_episode", "read_catalog", "load_archive_config",
    "manifest_fingerprint", "normalize_policy", "normalize_replay_date",
    "open_dual_archive", "create_dual_archive", "build_dual_archive",
    "segment_digest", "sha256_hex", "archive_episode_to_library",
]
