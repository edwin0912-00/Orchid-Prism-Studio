"""Candidate update/rollback tests with real filesystem state."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import json
import sys
import tempfile
import unittest

from updater import UpdateError, Updater


def _process_pin(state_dir: str, run_id: str) -> str:
    updater = Updater(state_dir)
    return updater.pin_run(run_id, runtime={"python": f"{sys.version_info.major}.{sys.version_info.minor}"},
                           policy={"version": "p"})["run_id"]


class UpdaterTests(unittest.TestCase):
    def _metadata(self, revision: str, *, runtime=None, product_versions=None, schema=2):
        return {
            "provenance": {"source": "fixture", "revision": revision},
            "runtime": runtime or {"python": f"{sys.version_info.major}.{sys.version_info.minor}"},
            "product_versions": product_versions or {"orchid": "0.0.1", "prism": "0.0.1"},
            "schema_version": schema,
            "checks": {"verified": True},
        }

    def test_side_by_side_promotion_rollback_and_run_pin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            (source / "app.py").write_text("v1\n", encoding="utf-8")
            updater = Updater(root / "state")
            updater.stage_candidate(source, "1", **self._metadata("one"))
            updater.promote("1")
            pinned = updater.pin_run("run-1", runtime={"python": f"{sys.version_info.major}.{sys.version_info.minor}"}, policy={"version": "p1"}, context={"goal": "keep"}, native_ids={"thread": "native-1"})
            self.assertEqual(pinned["source_version"], "1")
            (source / "app.py").write_text("v2\n", encoding="utf-8")
            updater.stage_candidate(source, "2", **self._metadata("two"))
            updater.promote("2")
            result = updater.rollback()
            self.assertEqual(result["state"], "rolled_back")
            self.assertEqual(updater.active()["version"], "1")
            self.assertEqual(updater.resolve_run("run-1")["source_version"], "1")
            self.assertTrue(Path(result["retained_candidate"]).is_dir())

    def test_incompatible_candidate_and_tampered_backup_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            (source / "app.py").write_text("v1\n", encoding="utf-8")
            updater = Updater(root / "state")
            updater.stage_candidate(source, "1", **self._metadata("one"))
            updater.promote("1")
            (source / "app.py").write_text("v2\n", encoding="utf-8")
            updater.stage_candidate(source, "2", **self._metadata("two"))
            with self.assertRaises(UpdateError):
                updater.promote("2", checks={"verified": False})
            self.assertEqual(updater.active()["version"], "1")

            updater.promote("2")
            backup = Path(updater.active()["previous_backup"])
            backup.write_text(backup.read_text(encoding="utf-8").replace('"pointer_hash":', '"pointer_hash": "tampered", "old_pointer_hash":'), encoding="utf-8")
            with self.assertRaises(UpdateError):
                updater.rollback()
            self.assertEqual(updater.active()["version"], "2")

            with self.assertRaises(UpdateError):
                updater.stage_candidate(source, "2", **self._metadata("different"))

    def test_active_run_incompatible_rollback_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            (source / "app.py").write_text("one\n", encoding="utf-8")
            updater = Updater(root / "state")
            updater.stage_candidate(source, "1", **self._metadata("one", runtime={"python": f"{sys.version_info.major}.{sys.version_info.minor}", "runtime_id": "old"}))
            updater.promote("1")
            updater.pin_run("run", runtime={"runtime_id": "new"}, policy={})
            (source / "app.py").write_text("two\n", encoding="utf-8")
            updater.stage_candidate(source, "2", **self._metadata("two", runtime={"python": f"{sys.version_info.major}.{sys.version_info.minor}", "runtime_id": "new"}))
            updater.promote("2")
            with self.assertRaises(UpdateError):
                updater.rollback()
            self.assertEqual(updater.active()["version"], "2")

    def test_concurrent_thread_and_process_pins_are_not_lost(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            (source / "app.py").write_text("v1\n", encoding="utf-8")
            state = root / "state"
            updater = Updater(state)
            updater.stage_candidate(source, "1", **self._metadata("one"))
            updater.promote("1")
            thread_ids = [f"thread-{i}" for i in range(12)]
            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(lambda run_id: updater.pin_run(
                    run_id, runtime={"python": f"{sys.version_info.major}.{sys.version_info.minor}"},
                    policy={"version": "p"}), thread_ids))

            process_ids = [f"process-{i}" for i in range(8)]
            context = multiprocessing.get_context("fork")
            with context.Pool(processes=8) as pool:
                self.assertEqual(sorted(pool.starmap(_process_pin, [(str(state), run_id) for run_id in process_ids])),
                                 sorted(process_ids))

            runs = json.loads((state / "runs.json").read_text(encoding="utf-8"))
            self.assertEqual(set(runs), set(thread_ids + process_ids))

    def test_unpin_and_promote_keep_other_active_pin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "source"
            source.mkdir()
            (source / "app.py").write_text("v1\n", encoding="utf-8")
            updater = Updater(root / "state")
            updater.stage_candidate(source, "1", **self._metadata("one"))
            updater.promote("1")
            updater.pin_run("remove", runtime={}, policy={})
            updater.pin_run("keep", runtime={}, policy={})
            (source / "app.py").write_text("v2\n", encoding="utf-8")
            updater.stage_candidate(source, "2", **self._metadata("two"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                promoted, unpinned = list(pool.map(
                    lambda action: action(),
                    (lambda: updater.promote("2"), lambda: updater.unpin_run("remove")),
                ))
            self.assertIn(promoted["state"], {"promoted", "already_active"})
            self.assertEqual(unpinned["state"], "unpinned")
            self.assertEqual(set(json.loads((updater.runs_pointer).read_text(encoding="utf-8"))), {"keep"})
            self.assertEqual(updater.active()["version"], "2")

    def test_unsafe_lockfile_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state = root / "state"
            state.mkdir(mode=0o700)
            outside = root / "outside"
            outside.write_text("lock target", encoding="utf-8")
            (state / "updater.lock").symlink_to(outside)
            with self.assertRaises(UpdateError):
                Updater(state)


if __name__ == "__main__":
    unittest.main()
