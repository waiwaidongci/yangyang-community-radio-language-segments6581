"""Threaded JSON HTTP front end for the dual-library archive.

The dispatch function is transport-independent so the same routes can be
mounted on the main operator API (``service.http_api``) when an archive is
attached to the application.
"""
from __future__ import annotations

import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .archive import ArchiveError, DualArchive, compare_plans, plan_retention
from .codec import decode, encode
from .errors import ServiceError

LOGGER = logging.getLogger(__name__)

EPISODE_PATH = re.compile(r"^/v1/archive/episodes/(\d+)$")
MAX_ARCHIVE_BODY = 64 * 1024 * 1024


def _query_one(query: dict[str, list[str]], name: str, default: str | None = None) -> str | None:
    values = query.get(name)
    return values[0] if values else default


def _truthy(value: str | None) -> bool:
    return str(value or "").lower() in ("1", "true", "yes", "on")


def dispatch(archive: DualArchive, method: str, path: str,
             query: dict[str, list[str]] | None = None,
             raw: bytes = b"") -> tuple[int, dict]:
    """Route one archive request; return ``(status, jsonable payload)``."""
    query = query or {}
    try:
        if path == "/health" or path == "/v1/archive/health":
            return 200, {"status": "ok", "archive": "dual-library"}

        if path == "/v1/archive/manifest" and method == "GET":
            library_id = _query_one(query, "library")
            return 200, archive.manifest(library_id=library_id)

        if path == "/v1/archive/latest" and method == "GET":
            library_id = _query_one(query, "library")
            if _truthy(_query_one(query, "restore", "0")):
                return 200, archive.restore_newest(library_id=library_id)
            return 200, {"latest": archive.newest_episode(library_id=library_id)}

        if path == "/v1/archive/desk" and method == "GET":
            return 200, archive.archive_desk_list(
                library_id=_query_one(query, "library"))

        if path == "/v1/archive/episodes" and method == "GET":
            library_id = _query_one(query, "library")
            if library_id:
                library = archive.library(library_id)
                return 200, {"library_id": library_id,
                              "available": library.is_available(),
                              "episode_count": len(library.list_episodes()),
                              "episodes": library.list_episodes()}
            return 200, archive.archive_desk_list()

        if path == "/v1/archive/episodes" and method == "POST":
            data = decode(raw) if raw else {}
            if not isinstance(data, dict):
                raise ServiceError(400, "invalid_episode", "Episode must be an object")
            library_id = _query_one(query, "library", data.get("library"))
            episode = data.get("episode", data)
            if library_id:
                result = archive.add_episode(library_id, episode)
            else:
                result = archive.archive_episode(episode)
            return 201, result

        match = EPISODE_PATH.match(path)
        if match and method == "GET":
            episode_no = int(match.group(1))
            library_id = _query_one(query, "library")
            verify = str(_query_one(query, "verify", "1")).lower() not in (
                "0", "false", "no", "off")
            if library_id:
                result = archive.library(library_id).restore(
                    episode_no, verify=verify)
                result["library_id"] = library_id
                return 200, result
            return 200, archive.restore_episode(episode_no, verify=verify)

        if path in ("/v1/archive/plan", "/v1/archive/compare") and method == "POST":
            data = decode(raw) if raw else {}
            if not isinstance(data, dict):
                raise ServiceError(400, "invalid_catalog", "Catalog must be an object")
            catalog = data.get("episodes", data.get("catalog", data.get("items", [])))
            capacity = data.get("capacity_bytes", data.get("capacity"))
            capacity_episodes = data.get("capacity_episodes")
            if path.endswith("/compare"):
                return 200, compare_plans(
                    catalog, None if capacity is None else int(capacity),
                    capacity_episodes=capacity_episodes)
            return 200, plan_retention(
                catalog, None if capacity is None else int(capacity),
                policy=data.get("policy", "count"),
                capacity_episodes=capacity_episodes)

        return 404, {"error": {"code": "not_found",
                                "message": "Unknown archive endpoint: %s" % path}}
    except ServiceError as exc:
        return exc.status, exc.response()
    except ArchiveError as exc:
        return exc.status, {"error": {"code": exc.code, "message": str(exc)}}
    except (ValueError, TypeError, KeyError) as exc:
        return 400, {"error": {"code": "invalid_archive_input", "message": str(exc)}}


class ArchiveServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, archive: DualArchive):
        self.archive = archive
        super().__init__(address, ArchiveHandler)


class ArchiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, message, *args):
        LOGGER.info(message, *args)

    def write_json(self, code: int, value: dict) -> None:
        raw = encode(value).encode("utf-8")
        self.send_response(code, HTTPStatus(code).phrase)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return b""
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise ServiceError(400, "invalid_length", "Supply one Content-Length")
        length = int(lengths[0])
        if length > MAX_ARCHIVE_BODY:
            raise ServiceError(413, "payload_too_large", "Archive body too large")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ServiceError(400, "incomplete_body", "Body did not match Content-Length")
        return raw

    def handle_route(self, method: str) -> None:
        target = urlsplit(self.path)
        query = parse_qs(target.query, max_num_fields=8, keep_blank_values=True)
        raw = b""
        try:
            if method == "POST":
                if self.headers.get_content_type() != "application/json":
                    raise ServiceError(415, "unsupported_media_type",
                                       "Use application/json")
                raw = self._read_body()
            status, result = dispatch(self.server.archive, method, target.path,
                                       query, raw)
        except ServiceError as exc:
            status, result = exc.status, exc.response()
        except Exception:
            LOGGER.exception("Unhandled archive request")
            status, result = 500, {"error": {"code": "internal_error",
                                              "message": "Unexpected archive failure"}}
        try:
            self.write_json(status, result)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.handle_route("GET")

    def do_POST(self):
        self.handle_route("POST")


def serve_archive(archive: DualArchive, host: str = "127.0.0.1",
                  port: int = 19920) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with ArchiveServer((host, port), archive) as server:
        LOGGER.info("Archive API listening on %s:%s", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOGGER.info("Archive server stopped")
