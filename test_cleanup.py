"""Unit tests for Orchid-1 safe file-only cleanup."""

import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unittest

from cleanup import cleanup_files, register_file


class TestCleanup(unittest.TestCase):
    def test_disposable_deletion(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "disposable.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("disposable content")
            receipt = register_file(td, "run-1", "disposable.txt", retention="disposable")
            self.assertEqual(receipt["retention"], "disposable")
            self.assertTrue(os.path.exists(fpath))

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [receipt["path"]])
            self.assertEqual(res["planned"], [])
            self.assertEqual(res["retained"], [])
            self.assertEqual(res["removed_bytes"], receipt["size"])
            self.assertEqual(res["recoverable_bytes"], receipt["size"])
            self.assertFalse(os.path.exists(fpath))

    def test_preservation_of_unrelated_file(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            f_disp = os.path.join(td, "disp.txt")
            f_keep = os.path.join(td, "unrelated.txt")
            with open(f_disp, "w", encoding="utf-8") as f:
                f.write("disp data")
            with open(f_keep, "w", encoding="utf-8") as f:
                f.write("keep this data")

            receipt = register_file(td, "run-1", "disp.txt", retention="disposable")
            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [receipt["path"]])
            self.assertFalse(os.path.exists(f_disp))
            self.assertTrue(os.path.exists(f_keep))
            with open(f_keep, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "keep this data")

    def test_retained_final_and_evidence_files(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            f_final = os.path.join(td, "artifact.final")
            f_evid = os.path.join(td, "log.evidence")
            with open(f_final, "w", encoding="utf-8") as f:
                f.write("final artifact")
            with open(f_evid, "w", encoding="utf-8") as f:
                f.write("evidence log")

            r_final = register_file(td, "run-1", "artifact.final", retention="final")
            r_evid = register_file(td, "run-1", "log.evidence", retention="evidence")

            res = cleanup_files(td, "run-1", [r_final, r_evid], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["planned"], [])
            self.assertEqual(res["removed_bytes"], 0)
            self.assertEqual(res["recoverable_bytes"], 0)
            self.assertEqual(len(res["retained"]), 2)
            self.assertTrue(all(r["reason"] == "retention_policy" for r in res["retained"]))
            self.assertTrue(os.path.exists(f_final))
            self.assertTrue(os.path.exists(f_evid))

    def test_changed_file(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "change_me.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("original")
            receipt = register_file(td, "run-1", "change_me.txt", retention="disposable")

            # Mutate file content and size
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("modified content longer")

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["retained"], [{"path": receipt["path"], "reason": "content_changed"}])
            self.assertTrue(os.path.exists(fpath))

    def test_same_content_replaced_inode(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "inode_test.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("same content")
            receipt = register_file(td, "run-1", "inode_test.txt", retention="disposable")

            # Unlink and recreate with exact same content -> new inode
            os.unlink(fpath)
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("same content")

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["retained"], [{"path": receipt["path"], "reason": "inode_changed"}])
            self.assertTrue(os.path.exists(fpath))

    def test_path_traversal(self):
        with tempfile.TemporaryDirectory() as raw_td, tempfile.TemporaryDirectory() as raw_outside:
            td = str(Path(raw_td).resolve())
            outside = str(Path(raw_outside).resolve())
            f_outside = os.path.join(outside, "secret.txt")
            with open(f_outside, "w", encoding="utf-8") as f:
                f.write("secret")

            # register_file rejection of path traversal
            with self.assertRaises(ValueError):
                register_file(td, "run-1", "../secret.txt")

            with self.assertRaises(ValueError):
                register_file(td, "run-1", f_outside)

            # cleanup_files rejection of escape receipt
            fake_receipt = {
                "run_id": "run-1",
                "run_root": td,
                "path": f_outside,
                "root_inode": os.stat(td).st_ino,
                "root_device": os.stat(td).st_dev,
                "retention": "disposable",
                "size": 10,
            }
            res = cleanup_files(td, "run-1", [fake_receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["retained"], [{"path": fake_receipt["path"], "reason": "invalid_or_escape_path"}])

    def test_root_symlink_refused(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            parent = os.path.dirname(td)
            sym_root = os.path.join(parent, f"symroot_{os.path.basename(td)}")
            try:
                os.symlink(td, sym_root)
            except OSError:
                sym_root = None

            if sym_root:
                try:
                    target = os.path.join(td, "inside.txt")
                    with open(target, "w", encoding="utf-8") as f:
                        f.write("inside")
                    with self.assertRaises(ValueError):
                        register_file(sym_root, "run-1", "inside.txt")
                    with self.assertRaises(ValueError):
                        cleanup_files(sym_root, "run-1", [])
                finally:
                    if os.path.islink(sym_root):
                        os.unlink(sym_root)

            # Refuse filesystem root and home directory
            with self.assertRaises(ValueError):
                register_file("/", "run-1", "foo.txt")
            with self.assertRaises(ValueError):
                register_file(str(Path.home()), "run-1", "foo.txt")
            with self.assertRaises(ValueError):
                cleanup_files("/", "run-1", [])
            with self.assertRaises(ValueError):
                cleanup_files(str(Path.home()), "run-1", [])

            # Refuse relative path
            with self.assertRaises(ValueError):
                register_file("relative/path", "run-1", "foo.txt")
            with self.assertRaises(ValueError):
                cleanup_files("relative/path", "run-1", [])

    def test_nested_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory() as raw_td, tempfile.TemporaryDirectory() as raw_outside:
            td = str(Path(raw_td).resolve())
            outside_td = str(Path(raw_outside).resolve())
            outside_target = os.path.join(outside_td, "victim.txt")
            with open(outside_target, "w", encoding="utf-8") as f:
                f.write("victim data")

            sym_dir = os.path.join(td, "linked_sub")
            os.symlink(outside_td, sym_dir)

            with self.assertRaises(ValueError):
                register_file(td, "run-1", os.path.join("linked_sub", "victim.txt"))

            # Target replaced by symlink before cleanup
            f_norm = os.path.join(td, "normal.txt")
            with open(f_norm, "w", encoding="utf-8") as f:
                f.write("normal data")
            receipt = register_file(td, "run-1", "normal.txt", retention="disposable")

            os.unlink(f_norm)
            os.symlink(outside_target, f_norm)

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["retained"], [{"path": receipt["path"], "reason": "symlink"}])
            self.assertTrue(os.path.exists(outside_target))

    def test_foreign_run_receipt(self):
        with tempfile.TemporaryDirectory() as raw_td1, tempfile.TemporaryDirectory() as raw_td2:
            td1 = str(Path(raw_td1).resolve())
            td2 = str(Path(raw_td2).resolve())
            f1 = os.path.join(td1, "file1.txt")
            with open(f1, "w", encoding="utf-8") as f:
                f.write("run1 data")
            r1 = register_file(td1, "run-1", "file1.txt", retention="disposable")

            # Mismatched run_id
            res1 = cleanup_files(td1, "run-2", [r1], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res1["retained"], [{"path": r1["path"], "reason": "foreign_run"}])
            self.assertTrue(os.path.exists(f1))

            # Mismatched run_root
            res2 = cleanup_files(td2, "run-1", [r1], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res2["retained"], [{"path": r1["path"], "reason": "foreign_run"}])
            self.assertTrue(os.path.exists(f1))

    def test_active_or_unaccepted_run(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "active.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("active run data")
            r = register_file(td, "run-1", "active.txt", retention="disposable")

            for term, acc in [(False, False), (False, True), (True, False)]:
                res = cleanup_files(td, "run-1", [r], terminal=term, accepted=acc, dry_run=False)
                self.assertEqual(res["removed"], [])
                self.assertEqual(res["planned"], [])
                self.assertEqual(res["removed_bytes"], 0)
                self.assertEqual(res["recoverable_bytes"], 0)
                self.assertEqual(res["retained"], [{"path": r["path"], "reason": "unaccepted_or_active"}])
                self.assertTrue(os.path.exists(fpath))

    def test_hardlink_file(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "hardlink_orig.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("hardlink data")
            receipt = register_file(td, "run-1", "hardlink_orig.txt", retention="disposable")

            f_link = os.path.join(td, "hardlink_copy.txt")
            os.link(fpath, f_link)
            self.assertGreater(os.stat(fpath).st_nlink, 1)

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["retained"], [{"path": receipt["path"], "reason": "hardlink"}])
            self.assertTrue(os.path.exists(fpath))
            self.assertTrue(os.path.exists(f_link))

    def test_directory_path_rejected(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            sub = os.path.join(td, "test_dir")
            os.mkdir(sub)

            # register_file rejection
            with self.assertRaises(ValueError):
                register_file(td, "run-1", "test_dir")

            # cleanup_files rejection of directory receipt
            fake_receipt = {
                "run_id": "run-1",
                "run_root": td,
                "path": sub,
                "root_inode": os.stat(td).st_ino,
                "root_device": os.stat(td).st_dev,
                "retention": "disposable",
                "size": 4096,
            }
            res = cleanup_files(td, "run-1", [fake_receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["retained"], [{"path": sub, "reason": "not_regular_file"}])
            self.assertTrue(os.path.isdir(sub))

            # .git rejection
            with self.assertRaises(ValueError):
                register_file(td, "run-1", ".git/config")

    def test_dry_run(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "dry_run.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("dry run content")
            receipt = register_file(td, "run-1", "dry_run.txt", retention="disposable")

            res = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=True)
            self.assertEqual(res["removed"], [])
            self.assertEqual(res["planned"], [receipt["path"]])
            self.assertEqual(res["retained"], [])
            self.assertEqual(res["removed_bytes"], 0)
            self.assertEqual(res["recoverable_bytes"], receipt["size"])
            self.assertTrue(os.path.exists(fpath))

    def test_repeated_cleanup_idempotency(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            fpath = os.path.join(td, "idempotent.txt")
            with open(fpath, "w", encoding="utf-8") as f:
                f.write("idempotent content")
            receipt = register_file(td, "run-1", "idempotent.txt", retention="disposable")

            # First run: unlinks file
            res1 = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res1["removed"], [receipt["path"]])
            self.assertEqual(res1["planned"], [])
            self.assertEqual(res1["retained"], [])
            self.assertFalse(os.path.exists(fpath))

            # Second run: file already missing, retained without crash
            res2 = cleanup_files(td, "run-1", [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(res2["removed"], [])
            self.assertEqual(res2["planned"], [])
            self.assertEqual(res2["retained"], [{"path": receipt["path"], "reason": "missing_file"}])

    def test_delivery_retention_classes_report_preserved_bytes(self):
        with tempfile.TemporaryDirectory() as raw_td:
            td = str(Path(raw_td).resolve())
            source = Path(td) / "source.txt"
            result = Path(td) / "result.txt"
            source.write_text("source", encoding="utf-8")
            result.write_text("result", encoding="utf-8")
            receipts = [register_file(td, "run-1", source, retention="source"),
                        register_file(td, "run-1", result, retention="result")]
            report = cleanup_files(td, "run-1", receipts, terminal=True, accepted=True, dry_run=False)
            self.assertEqual(report["removed"], [])
            self.assertEqual(report["preserved"], [str(source), str(result)])
            self.assertEqual(report["preserved_bytes"], len("source") + len("result"))
            self.assertTrue(source.exists() and result.exists())


if __name__ == "__main__":
    unittest.main()
