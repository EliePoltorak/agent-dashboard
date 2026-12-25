"""Synthetic filesystem-only checks. Do not import or start the application."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # same import under python -I
import rotator_test_storage as storage


class DisposableStoreTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="store-boundary-")
        self.addCleanup(holder.cleanup)
        self.work = Path(holder.name)
        self.normal = self.work / "ordinary-fixture"
        self.normal.mkdir()
        self.record = self.normal / "inert-record.txt"
        self.record.write_bytes(b"synthetic - do not change\n")
        self.tmp = self.work / "temporary-fixtures"
        self.tmp.mkdir()
        self.initial = self.snapshot()

    def snapshot(self):
        # No credential material or discovery; only files our test just made.
        return tuple(sorted((p.relative_to(self.normal).as_posix(),
                             p.read_bytes(), p.stat().st_mtime_ns)
                            for p in self.normal.rglob("*") if p.is_file()))

    def tearDown(self):
        self.assertEqual(self.initial, self.snapshot())

    def make(self, ordinary=None):
        p, tag = storage.new_test_store(self.normal if ordinary is None else ordinary, parent=self.tmp)
        return Path(p), tag

    def refuse(self, path, tag, ordinary=None):
        with self.assertRaises(storage.UnsafeTestStore) as caught:
            storage.verified_test_store(path, self.normal if ordinary is None else ordinary, tag)
        self.assertNotIn(str(self.work), str(caught.exception))

    def test_fresh_stores_are_distinct_and_bound_to_their_own_run(self):
        a, id_a = self.make()
        b, id_b = self.make()
        self.assertNotEqual(a, b)
        self.assertNotEqual(id_a, id_b)
        self.assertEqual(a.parent, self.tmp.resolve())
        self.assertEqual(storage.verified_test_store(a, self.normal, id_a), str(a.resolve()))
        (a / "inert-record.txt").write_bytes(b"synthetic seat\n")
        self.assertEqual(storage.verified_test_store(a, self.normal, id_a), str(a.resolve()))
        self.refuse(a, id_b)
        self.refuse(b, id_a)

    def test_ordinary_store_need_not_exist(self):
        absent = self.work / "not-installed"
        p, tag = self.make(absent)
        self.assertEqual(storage.verified_test_store(p, absent, tag), str(p.resolve()))
        self.assertFalse(absent.exists())

    def test_refuse_equal_or_nested_before_opening_either_store(self):
        p, tag = self.make()
        child = self.normal / "nested"
        child.mkdir()
        with mock.patch.object(Path, "open", side_effect=AssertionError("must not open a marker")):
            self.refuse(self.normal, tag)
            self.refuse(child, tag)
            self.refuse(p, tag, ordinary=p / "not-installed")

    def test_disallowed_temp_parent_does_not_create_any_directory(self):
        nested = self.normal / "subdir"
        nested.mkdir()
        for parent in (self.normal, nested):
            before = sorted(parent.iterdir())
            with self.subTest(parent=parent), self.assertRaises(storage.UnsafeTestStore):
                storage.new_test_store(self.normal, parent=parent)
            self.assertEqual(before, sorted(parent.iterdir()))
        with mock.patch.dict(os.environ, {"TMPDIR": str(nested)}):
            with self.assertRaises(storage.UnsafeTestStore):
                storage.new_test_store(self.normal)
        self.assertEqual([], list(nested.iterdir()))

    def test_direct_and_aliased_regular_store_are_both_refused(self):
        alias = self.tmp / "ordinary-alias"
        try:
            alias.symlink_to(self.normal, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("directory links unavailable here: " + type(exc).__name__)
        _, tag = self.make()
        with mock.patch.object(Path, "open", side_effect=AssertionError("must not open a marker")):
            self.refuse(alias, tag)
            self.refuse(self.normal, tag, ordinary=alias)
        with self.assertRaises(storage.UnsafeTestStore):
            storage.new_test_store(self.normal, parent=alias)

    def test_absent_or_incomplete_setup_is_rejected(self):
        p, tag = self.make()
        unrelated = self.tmp / "unregistered"
        unrelated.mkdir()
        f = self.work / "inert-file"
        f.write_bytes(b"fixture")
        for item in (None, "", "relative-fixture", self.work / "absent", f, unrelated):
            with self.subTest(item=item):
                self.refuse(item, tag)
        for no_id in (None, "", "not-a-run-id"):
            self.refuse(p, no_id)

    def test_copy_of_registered_fixture_is_not_the_original_directory(self):
        p, tag = self.make()
        copy = self.tmp / "copied-fixture"
        shutil.copytree(p, copy)
        self.refuse(copy, tag)

    def test_file_identity_unknown_fails_closed(self):
        p, tag = self.make()
        with mock.patch.object(Path, "resolve", side_effect=PermissionError("synthetic denied stat")):
            self.refuse(p, tag)
            with self.assertRaises(storage.UnsafeTestStore):
                storage.new_test_store(self.normal, parent=self.tmp)

    def test_unrelated_marker_link_not_read(self):
        p, tag = self.make()
        marker = p / ".rotator-test-store"
        linked = self.tmp / "linked-inert-mark"
        try:
            os.link(marker, linked)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("hard links unavailable here: " + type(exc).__name__)
        with mock.patch.object(Path, "open", side_effect=AssertionError("must not open linked data")):
            self.refuse(p, tag)


if __name__ == "__main__":
    unittest.main()
