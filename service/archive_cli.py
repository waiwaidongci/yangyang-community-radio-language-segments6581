"""Command-line adapter for the dual-library archive.

Registered both as the nested ``archive <command>`` tree and as flat
``archive-<command>`` aliases, matching the flat command style of the
existing snapshot tool.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .archive import (
    ArchiveError,
    ArchiveLibrary,
    DualArchive,
    compare_plans,
    plan_retention,
    read_catalog,
)
from .codec import decode
from .errors import ServiceError

HELP = {
    "init": "Create or open one archive library directory",
    "add": "Archive one episode (idempotent by issue number)",
    "manifest": "Print the retention manifest (the 留档清单)",
    "episodes": "List retained episode originals for the archive desk",
    "latest": "Show (or restore) the newest episode from survivors",
    "restore": "Restore one episode by issue number with segment checks",
    "plan": "Plan one storage method: count or newest",
    "compare": "Compare the count and newest storage methods",
    "apply": "Plan a method against a library cap and apply the retention",
    "serve": "Serve the archive JSON API over HTTP",
}

FLAT_COMMANDS = {
    "archive-init": "init",
    "archive-add": "add",
    "archive-manifest": "manifest",
    "archive-episodes": "episodes",
    "archive-latest": "latest",
    "archive-restore": "restore",
    "archive-plan": "plan",
    "archive-compare": "compare",
    "archive-apply": "apply",
    "archive-serve": "serve",
}

INPUT_LIMIT = 64 * 1024 * 1024


def _env_int(name: str, value: int | None) -> int | None:
    if value is not None:
        return int(value)
    raw = os.getenv(name)
    return int(raw) if raw else None


def _add_config_args(parser) -> None:
    parser.add_argument("--config", help="JSON config describing both libraries")
    parser.add_argument("--root-a", dest="root_a", help="First library root")
    parser.add_argument("--root-b", dest="root_b", help="Second library root")
    parser.add_argument("--capacity-a", type=int, dest="capacity_a",
                        help="Byte capacity of library a")
    parser.add_argument("--capacity-b", type=int, dest="capacity_b",
                        help="Byte capacity of library b")


def _add_single_root_args(parser) -> None:
    parser.add_argument("--root", help="Single library root (shortcut)")
    parser.add_argument("--capacity-bytes", type=int, dest="capacity_bytes",
                        help="Byte capacity for --root")
    parser.add_argument("--capacity-episodes", type=int, dest="capacity_episodes",
                        help="Episode slot cap for --root")
    parser.add_argument("--name", help="Library name")


def _add_input_args(parser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--json", help="JSON object on the command line")
    source.add_argument("--input", help="JSON file, or - for standard input")


def _add_args(parser, kind: str) -> None:
    _add_config_args(parser)
    if kind in ("init", "add", "manifest", "episodes", "latest", "restore", "apply"):
        _add_single_root_args(parser)
    if kind == "init":
        parser.add_argument("--lib", default="a", help="Library id (default a)")
    if kind == "add":
        _add_input_args(parser)
        parser.add_argument("--lib", default="a", help="Target library id")
        parser.add_argument("--both", action="store_true",
                            help="Replicate the episode to every configured library")
    if kind in ("manifest", "episodes", "latest", "restore"):
        parser.add_argument("--lib", help="Library id (default: all/survivors)")
    if kind == "manifest":
        parser.add_argument("--refresh", action="store_true",
                            help="Rebuild the single-library cache")
    if kind == "latest":
        parser.add_argument("--restore", action="store_true",
                            help="Restore and verify the newest episode")
    if kind == "restore":
        parser.add_argument("--episode", type=int, required=True,
                            help="Issue number (期号)")
        parser.add_argument("--no-verify", action="store_true",
                            help="Skip per-segment fingerprint verification")
    if kind in ("plan", "compare"):
        parser.add_argument("--input", required=True,
                            help="Catalog JSON file ({\"episodes\":[...]}) or -")
        parser.add_argument("--capacity-bytes", type=int, dest="capacity_bytes",
                            help="Byte capacity")
        parser.add_argument("--capacity", type=int, dest="capacity_alias",
                            help="Alias for --capacity-bytes")
        parser.add_argument("--capacity-episodes", type=int,
                            dest="capacity_episodes", help="Episode slot cap")
    if kind == "plan":
        parser.add_argument("--policy", default="count",
                            help="count (max episodes) or newest (recency first)")
    if kind == "apply":
        parser.add_argument("--input", required=True,
                            help="Catalog JSON file ({\"episodes\":[...]}) or -")
        parser.add_argument("--lib", default="a", help="Target library id")
        parser.add_argument("--policy", default="count")
        parser.add_argument("--no-evict", action="store_true",
                           help="Keep episodes outside the planned set")
    if kind == "serve":
        parser.add_argument("--host", default=os.getenv("ARCHIVE_HOST", "127.0.0.1"))
        parser.add_argument("--port", type=int,
                            default=int(os.getenv("ARCHIVE_PORT", "19920")))


def register(root_subparsers) -> None:
    archive = root_subparsers.add_parser(
        "archive", help="双库留档：双库内容寻址归档、断网幸存查询与按期复播")
    sub = archive.add_subparsers(dest="archive_command", required=True)
    for kind, help_text in HELP.items():
        parser = sub.add_parser(kind, help=help_text)
        _add_args(parser, kind)
    for command, kind in FLAT_COMMANDS.items():
        parser = root_subparsers.add_parser(command, help=HELP[kind])
        _add_args(parser, kind)
        parser.set_defaults(archive_flat_kind=kind)


# ---------------------------------------------------------------------------
# Argument-derived objects
# ---------------------------------------------------------------------------

def _read_json_file(path: str | None) -> Any:
    if path == "-":
        raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    elif path:
        with open(path, "rb") as stream:
            raw = stream.read(INPUT_LIMIT + 1)
    else:
        raw = b"{}"
    if len(raw) > INPUT_LIMIT:
        raise ServiceError(413, "payload_too_large", "Archive JSON input is too large")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ServiceError(400, "invalid_json", str(exc)) from exc


def _read_episode_input(args) -> dict:
    if getattr(args, "input", None) and getattr(args, "json", None) is None:
        payload = _read_json_file(args.input)
    elif getattr(args, "json", None) is not None:
        try:
            payload = json.loads(args.json)
        except json.JSONDecodeError as exc:
            raise ServiceError(400, "invalid_json", str(exc)) from exc
    else:
        payload = decode(sys.stdin.buffer.read(64 * 1024 * 1024))
    if isinstance(payload, dict) and isinstance(payload.get("episode"), dict):
        payload = payload["episode"]
    if not isinstance(payload, dict):
        raise ServiceError(400, "invalid_episode", "Episode input must be a JSON object")
    return payload


def build_dual(args) -> DualArchive:
    config = getattr(args, "config", None) or os.getenv("ARCHIVE_CONFIG")
    if config:
        return DualArchive.from_config(config)
    root_a = getattr(args, "root_a", None) or os.getenv("ARCHIVE_A_ROOT")
    root_b = getattr(args, "root_b", None) or os.getenv("ARCHIVE_B_ROOT")
    cap_a = _env_int("ARCHIVE_A_CAPACITY", getattr(args, "capacity_a", None))
    cap_b = _env_int("ARCHIVE_B_CAPACITY", getattr(args, "capacity_b", None))
    if not root_a and not root_b:
        raise ServiceError(
            400, "archive_config_required",
            "Provide --config or --root-a/--root-b (or ARCHIVE_CONFIG)")
    return DualArchive(root_a=root_a, root_b=root_b,
                        capacity_a=cap_a, capacity_b=cap_b)


def build_single_library(args) -> ArchiveLibrary:
    root = getattr(args, "root", None)
    if not root:
        raise ServiceError(400, "archive_root_required",
                            "Provide --root for a single-library operation")
    capacity = getattr(args, "capacity_bytes", None)
    if capacity is None:
        capacity = getattr(args, "capacity_alias", None)
    return ArchiveLibrary(
        root, capacity_bytes=capacity,
        capacity_episodes=getattr(args, "capacity_episodes", None),
        name=getattr(args, "name", None) or getattr(args, "lib", "a"))


def _catalog_from_args(args) -> list:
    payload = _read_json_file(getattr(args, "input", None))
    if isinstance(payload, dict) and "catalog" in payload and "episodes" not in payload:
        payload = payload["catalog"]
    return read_catalog(payload)


def _capacity_from_args(args) -> int | None:
    capacity = getattr(args, "capacity_bytes", None)
    if capacity is None:
        capacity = getattr(args, "capacity_alias", None)
    return capacity


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def cmd_init(args) -> dict:
    library = build_single_library(args)
    manifest = library.manifest(refresh=True)
    manifest["initialized"] = True
    return manifest


def cmd_add(args) -> dict:
    episode = _read_episode_input(args)
    if getattr(args, "root", None):
        library = build_single_library(args)
        return library.add_episode(episode)
    dual = build_dual(args)
    if getattr(args, "both", False):
        return dual.archive_episode(episode)
    return dual.add_episode(getattr(args, "lib", "a"), episode)


def cmd_manifest(args) -> dict:
    if getattr(args, "root", None):
        return build_single_library(args).manifest(
            refresh=bool(getattr(args, "refresh", False)))
    dual = build_dual(args)
    library_id = getattr(args, "lib", None)
    return dual.manifest(library_id=library_id)


def cmd_episodes(args) -> dict:
    if getattr(args, "root", None):
        library = build_single_library(args)
        return {"library_id": library.name, "episodes": library.list_episodes()}
    dual = build_dual(args)
    library_id = getattr(args, "lib", None)
    if library_id:
        library = dual.library(library_id)
        return {"library_id": library_id,
                "available": library.is_available(),
                "episode_count": len(library.list_episodes()),
                "episodes": library.list_episodes()}
    return dual.archive_desk_list()


def cmd_latest(args) -> dict:
    verify_restore = bool(getattr(args, "restore", False))
    if getattr(args, "root", None):
        library = build_single_library(args)
        newest = library.newest_episode()
        if newest is None:
            return {"latest": None}
        if verify_restore:
            return library.restore(int(newest["episode_no"]))
        return {"latest": newest}
    dual = build_dual(args)
    library_id = getattr(args, "lib", None)
    if verify_restore:
        return dual.restore_newest(library_id=library_id)
    return {"latest": dual.newest_episode(library_id=library_id)}


def cmd_restore(args) -> dict:
    episode_no = int(args.episode)
    verify = not bool(getattr(args, "no_verify", False))
    if getattr(args, "root", None):
        return build_single_library(args).restore(episode_no, verify=verify)
    dual = build_dual(args)
    return dual.restore_episode(episode_no, verify=verify,
                                 library_id=getattr(args, "lib", None))


def cmd_plan(args) -> dict:
    catalog = _catalog_from_args(args)
    return plan_retention(catalog, _capacity_from_args(args),
                          policy=getattr(args, "policy", "count"),
                          capacity_episodes=getattr(args, "capacity_episodes", None))


def cmd_compare(args) -> dict:
    catalog = _catalog_from_args(args)
    return compare_plans(catalog, _capacity_from_args(args),
                         capacity_episodes=getattr(args, "capacity_episodes", None))


def cmd_apply(args) -> dict:
    catalog = _catalog_from_args(args)
    if getattr(args, "root", None):
        library = build_single_library(args)
        plan = plan_retention(catalog, library.capacity_bytes,
                              policy=getattr(args, "policy", "count"),
                              capacity_episodes=library.capacity_episodes)
        by_no = {ep.episode_no: ep for ep in catalog}
        for no in plan["episode_nos"]:
            library.add_episode(by_no[no])
        if not getattr(args, "no_evict", False):
            keep = set(plan["episode_nos"])
            for record in library.list_episodes():
                if record["episode_no"] not in keep:
                    library.delete_episode(record["episode_no"])
        plan["applied"] = True
        plan["manifest"] = library.manifest()
        return plan
    dual = build_dual(args)
    return dual.apply_strategy(getattr(args, "lib", "a"), catalog,
                               policy=getattr(args, "policy", "count"),
                               evict=not getattr(args, "no_evict", False))


HANDLERS = {
    "init": cmd_init,
    "add": cmd_add,
    "manifest": cmd_manifest,
    "episodes": cmd_episodes,
    "latest": cmd_latest,
    "restore": cmd_restore,
    "plan": cmd_plan,
    "compare": cmd_compare,
    "apply": cmd_apply,
}


def execute(args) -> dict:
    if getattr(args, "command", None) == "archive":
        kind = args.archive_command
    else:
        kind = getattr(args, "archive_flat_kind", None) or FLAT_COMMANDS.get(
            getattr(args, "command", ""))
    handler = HANDLERS.get(kind)
    if handler is None:
        raise ServiceError(400, "unknown_archive_command",
                            "Unknown archive command: %r" % kind)
    try:
        return handler(args)
    except ArchiveError as exc:
        raise ServiceError(exc.status, exc.code, str(exc)) from exc


def run_serve(args) -> None:
    from .archive_http import serve_archive
    if getattr(args, "config", None) or os.getenv("ARCHIVE_CONFIG") or \
            getattr(args, "root_a", None) or getattr(args, "root_b", None):
        archive = build_dual(args)
    elif getattr(args, "root", None):
        archive = DualArchive([build_single_library(args)])
    else:
        raise ServiceError(400, "archive_config_required",
                            "Provide --config or library roots for archive serve")
    serve_archive(archive, args.host, args.port)
