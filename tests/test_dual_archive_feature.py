"""End-to-end regression tests for the dual-library retention archive.

These tests pin every clause of the 双库留档 brief:

* stable content fingerprints even after repeated queries/archives;
* one episode counted once per library and shared content-addressed segments;
* independent per-library capacity caps;
* failover to the surviving library for the replay seat (newest episode)
  and the archive seat (most complete originals);
* the count-vs-recency storage trade-off;
* segment-by-segment verified restore by issue number;
* four concurrent manifest readers at the 120 ms p95 target;
* CLI and HTTP entry points.
"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from service import archive
from service.archive import (
    ArchiveConflict,
    CapacityExceeded,
    DualArchive,
    SegmentCorrupt,
    compare_plans,
    plan_retention,
)
from service.application import Application
from service.archive_http import ArchiveServer
from service.http_api import ApiServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def tradeoff_catalog():
    """Small instance where count keeps one more episode but older date.

    Payload lengths are ASCII byte lengths so the 100-byte cap yields the
    intended knapsack trade-off exactly (the shared 40-byte bridge plus
    30/30/50-byte tails).
    """
    return [
        {"episode_no": 1, "replay_date": "2026-01-01",
         "segments": ["x" * 40, "1" * 30]},
        {"episode_no": 2, "replay_date": "2026-02-01",
         "segments": ["x" * 40, "2" * 30]},
        {"episode_no": 3, "replay_date": "2026-03-01",
         "segments": ["x" * 40, "n" * 50]},
    ]


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def dual(self, cap_a=10_000_000, cap_b=10_000_000, **kwargs):
        return DualArchive(root_a=self.root / "lib-a",
                            root_b=self.root / "lib-b",
                            capacity_a=cap_a, capacity_b=cap_b, **kwargs)


class FingerprintAndDedupTests(ArchiveTestCase):
    def test_same_episode_keeps_fingerprint_through_repeated_queries(self):
        dual = self.dual()
        episode = {"episode_no": 12, "replay_date": "2026-12-09",
                   "title": "港湾之声",
                   "segments": ["开场：海岸社区电台", "普通话片段", "Spanish segment"]}
        first = dual.add_episode("a", episode)
        fp_episode = first["fingerprint"]
        self.assertTrue(len(fp_episode) == 64)

        # A few lookups ("只查几次") must not move the backup fingerprint.
        for _ in range(10):
            dual.manifest()
            dual.a.get_episode(12)
            dual.a.verify_episode(12)
        second = dual.add_episode("a", episode)
        self.assertTrue(second.get("unchanged"))
        self.assertEqual(second["fingerprint"], fp_episode)
        manifest = dual.a.manifest(refresh=True)
        self.assertEqual(manifest["episode_count"], 1)
        self.assertEqual(manifest["fingerprint"], dual.a.manifest()["fingerprint"])
        # The fingerprint is purely content-derived: same bytes, new store.
        other = archive.ArchiveLibrary(self.root / "copy", capacity_bytes=10**9)
        self.assertEqual(other.add_episode(episode)["fingerprint"], fp_episode)

    def test_episode_counted_once_and_segments_shared(self):
        lib = archive.ArchiveLibrary(self.root / "lib", capacity_bytes=10**9)
        shared = "共用桥接片段" * 4
        lib.add_episode({"episode_no": 1, "replay_date": "2026-01-01",
                         "segments": [shared, "第一期独有"]})
        lib.add_episode({"episode_no": 2, "replay_date": "2026-02-01",
                         "segments": [shared, "第二期独有"]})
        self.assertEqual(lib.episode_count(), 2)
        # Unique physical segments: shared bridge + two tails.
        self.assertEqual(lib.manifest()["segment_count"], 3)
        expected_used = len(shared.encode()) + len("第一期独有".encode()) + len("第二期独有".encode())
        self.assertEqual(lib.used_bytes(), expected_used)
        files = list((self.root / "lib" / "segments").iterdir())
        self.assertEqual(len(files), 3)

    def test_repeated_segment_position_is_stored_once_but_restores_positional(self):
        lib = archive.ArchiveLibrary(self.root / "lib", capacity_bytes=10**9)
        lib.add_episode({"episode_no": 1, "replay_date": "2026-01-01",
                         "segments": ["JINGLE", "正文", "JINGLE"]})
        self.assertEqual(lib.manifest()["segment_count"], 2)
        restored = lib.restore(1)
        self.assertTrue(restored["verified"])
        self.assertEqual(restored["manuscript"], "JINGLE正文JINGLE")
        self.assertEqual(
            restored["segments"][0]["digest"], restored["segments"][2]["digest"])

    def test_each_library_has_independent_capacity(self):
        dual = self.dual(cap_a=60, cap_b=10_000_000)
        episode = {"episode_no": 1, "replay_date": "2026-01-01",
                   "segments": ["x" * 100]}
        with self.assertRaises(CapacityExceeded):
            dual.add_episode("a", episode)
        receipt = dual.add_episode("b", episode)
        self.assertFalse(receipt.get("unchanged"))
        self.assertEqual(dual.a.manifest()["episode_count"], 0)
        self.assertEqual(dual.b.manifest()["episode_count"], 1)
        # Sharing makes a second small episode fit when tails are small.
        dual.a.add_episode({"episode_no": 2, "replay_date": "2026-02-01",
                            "segments": ["y" * 10]})
        self.assertEqual(dual.a.manifest()["used_bytes"], 10)

    def test_same_issue_with_different_content_is_conflict(self):
        lib = archive.ArchiveLibrary(self.root / "lib", capacity_bytes=10**9)
        lib.add_episode({"episode_no": 5, "replay_date": "2026-01-01",
                         "segments": ["原稿版本一"]})
        with self.assertRaises(ArchiveConflict):
            lib.add_episode({"episode_no": 5, "replay_date": "2026-01-01",
                             "segments": ["原稿版本二"]})
        self.assertEqual(lib.episode_count(), 1)

    def test_episode_slot_capacity(self):
        lib = archive.ArchiveLibrary(self.root / "lib", capacity_episodes=2)
        for no in (1, 2):
            lib.add_episode({"episode_no": no, "replay_date": f"2026-0{no}-01",
                             "segments": [f"seg{no}"]})
        with self.assertRaises(CapacityExceeded):
            lib.add_episode({"episode_no": 3, "replay_date": "2026-03-01",
                             "segments": ["seg3"]})


class TradeoffPlannerTests(ArchiveTestCase):
    def test_count_vs_newest_tradeoff_is_real_and_reported(self):
        catalog = tradeoff_catalog()
        report = compare_plans(catalog, 100)
        count_plan, newest_plan = report["count"], report["newest"]
        self.assertEqual(count_plan["episode_nos"], [1, 2])
        self.assertEqual(count_plan["episode_count"], 2)
        self.assertEqual(count_plan["newest_replay_date"], "2026-02-01")
        self.assertEqual(newest_plan["episode_nos"], [3])
        self.assertEqual(newest_plan["episode_count"], 1)
        self.assertEqual(newest_plan["newest_replay_date"], "2026-03-01")
        trade = report["tradeoff"]
        self.assertEqual(trade["episode_gain_count_minus_newest"], 1)
        self.assertEqual(trade["replay_date_gain_newest_minus_count_days"], 28)
        self.assertIn("多留一期", trade["statement"])
        # Every planned set respects the byte cap.
        self.assertLessEqual(count_plan["used_bytes"], 100)
        self.assertLessEqual(newest_plan["used_bytes"], 100)

    def test_policy_aliases_and_determinism(self):
        catalog = tradeoff_catalog()
        self.assertEqual(
            plan_retention(catalog, 100, policy="max-count")["episode_nos"], [1, 2])
        self.assertEqual(
            plan_retention(catalog, 100, policy="recency")["episode_nos"], [3])
        first = plan_retention(catalog, 100, policy="count")
        second = plan_retention(catalog, 100, policy="count")
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_planner_is_optimal_against_brute_force(self):
        import itertools
        import random
        rng = random.Random(20261209)

        def brute(catalog, cap):
            eps = archive.read_catalog(catalog)
            lengths = archive._segment_lengths(eps)
            best = []
            for r in range(len(eps) + 1):
                for combo in itertools.combinations(range(len(eps)), r):
                    held, used = set(), 0
                    for i in combo:
                        for digest in set(eps[i].digests):
                            if digest not in held:
                                held.add(digest)
                                used += lengths[digest]
                    if used <= cap and r > len(best):
                        best = [eps[i].episode_no for i in combo]
            return sorted(best)

        for _ in range(40):
            n = rng.randint(1, 8)
            pool = [f"chunk-{k}-" + "q" * rng.randint(1, 6)
                    for k in range(rng.randint(1, 6))]
            catalog = [
                {"episode_no": i + 1,
                 "replay_date": f"2026-0{(i % 9) + 1}-{10 + i}",
                 "segments": [rng.choice(pool) for _ in range(rng.randint(1, 5))]}
                for i in range(n)]
            cap = rng.choice([20, 40, 60, 100])
            got = plan_retention(catalog, cap, policy="count")["episode_count"]
            expected = len(brute(catalog, cap))
            self.assertEqual(got, expected, (catalog, cap, got, expected))


class FailoverAndReplayTests(ArchiveTestCase):
    def _build_tradeoff_dual(self):
        dual = self.dual(cap_a=100, cap_b=100)
        catalog = tradeoff_catalog()
        dual.apply_strategy("a", catalog, "count")   # keeps episodes 1,2
        dual.apply_strategy("b", catalog, "newest")  # keeps episode 3
        return dual, catalog

    def test_either_library_offline_each_seat_gets_its_best(self):
        dual, _ = self._build_tradeoff_dual()

        # Library a (count-oriented) goes down: only b survives.
        dual.a.mark_offline(True)
        manifest = dual.manifest()
        self.assertEqual(manifest["survivors"], ["b"])
        self.assertEqual(manifest["offline"], ["a"])

        replay = dual.restore_newest()
        self.assertEqual(replay["library_id"], "b")
        self.assertEqual(replay["episode_no"], 3)
        self.assertTrue(replay["verified"])

        desk = dual.archive_desk_list()
        self.assertEqual(desk["library_id"], "b")
        self.assertEqual(desk["complete_count"], 1)
        self.assertEqual([e["episode_no"] for e in desk["episodes"]], [3])

        # Library b goes down instead: only a survives.
        dual.a.mark_online()
        dual.b.mark_offline(True)
        replay = dual.restore_newest()
        self.assertEqual(replay["library_id"], "a")
        self.assertEqual(replay["episode_no"], 2)  # newest of the count set
        desk = dual.archive_desk_list()
        self.assertEqual(desk["library_id"], "a")
        self.assertEqual(desk["complete_count"], 2)
        self.assertEqual([e["episode_no"] for e in desk["episodes"]], [1, 2])

    def test_missing_library_directory_is_treated_as_offline(self):
        dual, _ = self._build_tradeoff_dual()
        shutil.rmtree(self.root / "lib-a")
        self.assertFalse(dual.a.is_available())
        manifest = dual.manifest()
        self.assertEqual(manifest["survivors"], ["b"])
        self.assertEqual(manifest["libraries"][0]["available"], False)
        # Replay still works from the surviving library.
        replay = dual.restore_newest()
        self.assertEqual(replay["episode_no"], 3)

    def test_duty_officer_restores_by_issue_number_from_survivor(self):
        dual, catalog = self._build_tradeoff_dual()
        dual.b.mark_offline(True)  # a survives with episodes 1,2
        restored = dual.restore_episode(2)
        self.assertEqual(restored["library_id"], "a")
        self.assertTrue(restored["verified"])
        expected = "".join(
            seg if isinstance(seg, str) else seg
            for seg in catalog[1]["segments"])
        self.assertEqual(restored["manuscript"], expected)
        self.assertTrue(all(check["ok"] for check in restored["segments"]))

        with self.assertRaises(archive.ArchiveError) as ctx:
            dual.restore_episode(3)  # episode 3 only lived in b
        self.assertEqual(ctx.exception.code, "episode_not_in_survivors")

    def test_segment_tampering_is_detected_segment_by_segment(self):
        dual, _ = self._build_tradeoff_dual()
        target = dual.a.object_path(dual.a.get_episode(2)["segments"][0]["digest"])
        target.write_bytes(b"tampered payload")
        verification = dual.a.verify_episode(2)
        self.assertFalse(verification["verified"])
        self.assertFalse(verification["segments"][0]["ok"])
        with self.assertRaises(SegmentCorrupt):
            dual.a.restore(2)

    def test_both_libraries_replicate_episode_and_serve_without_flags(self):
        dual = self.dual()
        episode = {"episode_no": 100, "replay_date": "2026-12-09",
                   "segments": ["同期双库", "seg-B"]}
        results = dual.archive_episode(episode)
        self.assertEqual(set(results), {"a", "b"})
        self.assertEqual(dual.a.get_episode(100)["fingerprint"],
                         dual.b.get_episode(100)["fingerprint"])
        # No outage: newest across both is the same episode.
        latest = dual.restore_newest()
        self.assertEqual(latest["episode_no"], 100)
        self.assertTrue(latest["verified"])


class ManifestPerformanceTests(ArchiveTestCase):
    def test_four_concurrent_readers_p95_under_120ms(self):
        dual = self.dual(cap_a=100_000_000, cap_b=100_000_000)
        catalog = [
            {"episode_no": i,
             "replay_date": f"2026-{(i % 12) + 1:02d}-{(i % 27) + 1:02d}",
             "segments": [f"ep{i}-seg{j}-" + "片段内容" * 6 for j in range(6)]}
            for i in range(80)]
        dual.archive_episode(catalog[0])  # warm both indexes
        for episode in catalog:
            dual.archive_episode(episode)
        dual.manifest()  # warm caches

        latencies: list[float] = []
        lock = threading.Lock()

        def worker(_):
            samples = []
            for _ in range(25):
                started = time.perf_counter()
                manifest = dual.manifest()
                self.assertEqual(manifest["type"], "dual-library-manifest")
                samples.append((time.perf_counter() - started) * 1000.0)
            with lock:
                latencies.extend(samples)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(4)))
        self.assertEqual(len(latencies), 100)
        ordered = sorted(latencies)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 120.0, f"p95 manifest latency {p95:.2f}ms")


class FacadeTests(unittest.TestCase):
    def test_dual_archive_module_reexports_api(self):
        from service import dual_archive as facade
        self.assertIs(facade.DualArchive, DualArchive)
        self.assertIs(facade.ArchiveLibrary, archive.ArchiveLibrary)
        self.assertTrue(hasattr(facade, "DualRepository"))
        self.assertTrue(hasattr(facade, "DualBackup"))
        self.assertIs(facade.compare_plans, compare_plans)


class ArchiveCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"episodes": tradeoff_catalog()},
                                           ensure_ascii=False), encoding="utf-8")
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "name": "cli-dual",
            "libraries": {
                "a": {"root": str(self.root / "lib-a"), "capacity_bytes": 100},
                "b": {"root": str(self.root / "lib-b"), "capacity_bytes": 100},
            }}, ensure_ascii=False), encoding="utf-8")
        self.env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}

    def cli(self, *args, check=True):
        result = subprocess.run(
            [sys.executable, "-m", "service", *args],
            cwd=str(REPO_ROOT), env=self.env,
            capture_output=True, text=True, timeout=30)
        if check and result.returncode != 0:
            self.fail(f"CLI failed: {' '.join(args)}\nstdout={result.stdout}\n"
                      f"stderr={result.stderr}")
        return result

    def test_compare_plan_apply_manifest_restore_flat_aliases(self):
        result = self.cli("archive", "compare", "--input", str(self.catalog),
                          "--capacity-bytes", "100")
        report = json.loads(result.stdout)
        self.assertEqual(report["tradeoff"]["episode_gain_count_minus_newest"], 1)

        self.cli("archive", "apply", "--config", str(self.config),
                 "--lib", "a", "--input", str(self.catalog), "--policy", "count")
        self.cli("archive", "apply", "--config", str(self.config),
                 "--lib", "b", "--input", str(self.catalog), "--policy", "newest")

        result = self.cli("archive", "manifest", "--config", str(self.config))
        manifest = json.loads(result.stdout)
        self.assertEqual(manifest["survivors"], ["a", "b"])
        by_id = {lib["library_id"]: lib for lib in manifest["libraries"]}
        self.assertEqual([e["episode_no"] for e in by_id["a"]["episodes"]], [1, 2])
        self.assertEqual([e["episode_no"] for e in by_id["b"]["episodes"]], [3])

        result = self.cli("archive", "restore", "--config", str(self.config),
                          "--lib", "a", "--episode", "2")
        restored = json.loads(result.stdout)
        self.assertTrue(restored["verified"])
        self.assertEqual(restored["episode_no"], 2)
        self.assertTrue(all(seg["ok"] for seg in restored["segments"]))

        # Flat alias command with the same payload.
        result = self.cli("archive-manifest", "--config", str(self.config),
                          "--lib", "b")
        self.assertEqual([e["episode_no"] for e in json.loads(result.stdout)["episodes"]],
                         [3])

        # Structured error for an episode absent from the named library.
        failed = self.cli("archive", "restore", "--config", str(self.config),
                           "--lib", "a", "--episode", "999", check=False)
        self.assertEqual(failed.returncode, 2)
        error = json.loads(failed.stderr)["error"]
        self.assertEqual(error["code"], "episode_not_found")

    def test_single_root_add_and_manifest(self):
        episode_file = self.root / "episode.json"
        episode_file.write_text(json.dumps(
            {"episode_no": 1, "replay_date": "2026-01-01",
             "segments": ["单库片段一", "单库片段二"]}, ensure_ascii=False),
            encoding="utf-8")
        result = self.cli("archive", "add", "--root", str(self.root / "solo"),
                          "--capacity-bytes", "100000", "--input",
                          str(episode_file))
        self.assertEqual(json.loads(result.stdout)["episode_no"], 1)
        result = self.cli("archive-manifest", "--root", str(self.root / "solo"))
        manifest = json.loads(result.stdout)
        self.assertEqual(manifest["episode_count"], 1)


class ArchiveHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dual = DualArchive(root_a=self.root / "a", root_b=self.root / "b",
                                 capacity_a=10**9, capacity_b=10**9)
        self.dual.archive_episode(
            {"episode_no": 1, "replay_date": "2026-01-01",
             "segments": ["HTTP 片段一", "HTTP segment two"]})
        self.server = ArchiveServer(("127.0.0.1", 0), self.dual)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
            daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 2)
        self.port = self.server.server_address[1]

    def request(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_manifest_latest_restore_and_plan_over_http(self):
        status, manifest = self.request("GET", "/v1/archive/manifest")
        self.assertEqual(status, 200)
        self.assertEqual(manifest["type"], "dual-library-manifest")
        self.assertEqual(manifest["survivors"], ["a", "b"])

        status, restored = self.request("GET", "/v1/archive/episodes/1")
        self.assertEqual(status, 200)
        self.assertTrue(restored["verified"])
        self.assertEqual(restored["manuscript"], "HTTP 片段一HTTP segment two")

        status, latest = self.request("GET", "/v1/archive/latest?restore=1")
        self.assertEqual(status, 200)
        self.assertEqual(latest["episode_no"], 1)
        self.assertTrue(latest["verified"])

        catalog = json.dumps({"episodes": tradeoff_catalog(),
                              "capacity_bytes": 100, "policy": "count"})
        status, plan = self.request("POST", "/v1/archive/plan", catalog)
        self.assertEqual(status, 200)
        self.assertEqual(plan["episode_nos"], [1, 2])

    def test_archive_routes_mounted_on_main_api(self):
        api_dir = Path(self.tmp.name) / "api"
        app = Application(api_dir / "app.sqlite3", lambda db: None,
                          {"ping": lambda db, data: {"pong": True}})
        app.archive = self.dual
        api = ApiServer(("127.0.0.1", 0), app)
        self.addCleanup(api.server_close)
        worker = threading.Thread(target=api.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(api.shutdown)
        self.addCleanup(worker.join, 2)
        conn = HTTPConnection("127.0.0.1", api.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/archive/manifest")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertEqual(payload["type"], "dual-library-manifest")
        # Existing health route still works alongside the archive mount.
        conn.request("GET", "/health")
        health = json.loads(conn.getresponse().read())
        self.assertEqual(health["status"], "ok")


if __name__ == "__main__":
    unittest.main()
