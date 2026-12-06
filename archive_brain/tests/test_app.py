import gzip
import io
import os
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from archive_brain import brain, cleanup, scan
from archive_brain.archives import ArchiveResult, inspect_archive


class TempFolder(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class ScanTests(TempFolder):
    def test_finds_duplicates_empty_broken_links_and_junk(self):
        self.write("a/report.txt", b"same content")
        self.write("deep/nested/report copy.txt", b"same content")
        self.write("unique.txt", b"different")
        self.write("empty.txt", b"")
        self.write(".DS_Store", b"x")
        os.symlink(self.root / "missing", self.root / "dangling")

        result = scan.scan(self.root)

        self.assertEqual(len(result.duplicate_groups), 1)
        keeper, copy = result.duplicate_groups[0]
        self.assertEqual(keeper.name, "report.txt")  # shortest path is kept
        self.assertEqual(copy.name, "report copy.txt")
        self.assertEqual(result.duplicate_bytes, len(b"same content"))
        self.assertEqual([p.name for p in result.empty], ["empty.txt"])
        self.assertEqual([p.name for p in result.junk], [".DS_Store"])
        self.assertEqual([p.name for p in result.broken_links], ["dangling"])

    def test_hard_links_are_not_duplicates(self):
        original = self.write("a.txt", b"hello")
        os.link(original, self.root / "b.txt")
        self.assertEqual(scan.scan(self.root).duplicate_groups, [])

    def test_quarantine_folder_is_ignored(self):
        self.write(f"{scan.QUARANTINE_DIRNAME}/old/copy.txt", b"same")
        self.write("copy.txt", b"same")
        self.assertEqual(scan.scan(self.root).duplicate_groups, [])


class CleanupTests(TempFolder):
    def test_plan_does_not_move_and_restore_undoes_apply(self):
        self.write("report.txt", b"same")
        self.write("report copy.txt", b"same")  # longer path, so this is the one that gets removed
        self.write("empty.txt", b"")
        self.write("archive.zip", b"not really a zip")  # archives are never planned for removal

        actions = cleanup.plan_cleanup(scan.scan(self.root))
        self.assertEqual(sorted(a.reason.split(" ")[0] for a in actions), ["duplicate", "empty"])
        self.assertTrue((self.root / "report copy.txt").exists())  # planning moved nothing

        qdir = cleanup.apply_cleanup(self.root, actions)
        self.assertFalse((self.root / "report copy.txt").exists())
        self.assertFalse((self.root / "empty.txt").exists())
        self.assertTrue((self.root / "archive.zip").exists())
        self.assertTrue((self.root / "report.txt").exists())
        self.assertTrue((qdir / "report copy.txt").exists())

        restored, errors = cleanup.restore(qdir)
        self.assertEqual((restored, errors), (2, []))
        self.assertEqual((self.root / "report copy.txt").read_bytes(), b"same")

    def test_restore_never_overwrites(self):
        self.write("report.txt", b"same")
        self.write("report copy.txt", b"same")
        qdir = cleanup.apply_cleanup(self.root, cleanup.plan_cleanup(scan.scan(self.root)))
        self.write("report copy.txt", b"someone created this later")
        restored, errors = cleanup.restore(qdir)
        self.assertEqual(restored, 0)
        self.assertEqual((self.root / "report copy.txt").read_bytes(), b"someone created this later")
        self.assertEqual(len(errors), 1)


def make_zip(path, members, stored=False):
    compression = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(path, "w", compression) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return path


class ArchiveTests(TempFolder):
    def test_valid_zip_yields_text_and_skips_binary(self):
        path = make_zip(self.root / "ok.zip", [("notes.md", "# hi\n"), ("img.png", bytes(range(256)))])
        res = inspect_archive(path)
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.texts, [("notes.md", "# hi\n")])
        self.assertEqual(res.members, 2)

    def test_truncated_zip_is_corrupt(self):
        path = make_zip(self.root / "cut.zip", [("a.txt", "hello " * 100)])
        self.write("cut.zip", path.read_bytes()[:-30])
        self.assertEqual(inspect_archive(path).status, "corrupt")

    def test_crc_damage_inside_member_is_reported(self):
        path = make_zip(self.root / "crc.zip", [("a.txt", "hello world")], stored=True)
        data = path.read_bytes().replace(b"hello world", b"Hello world", 1)
        path.write_bytes(data)
        res = inspect_archive(path)
        self.assertEqual(res.status, "corrupt")
        self.assertTrue(any("a.txt" in p for p in res.problems))

    def test_unsafe_member_path_is_flagged(self):
        path = make_zip(self.root / "evil.zip", [("../escape.txt", "x")])
        res = inspect_archive(path)
        self.assertEqual(res.status, "corrupt")
        self.assertTrue(any("unsafe" in p for p in res.problems))

    def test_tar_gz_and_single_gz(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            body = b"inside tar"
            info = tarfile.TarInfo("dir/inner.txt")
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
        tgz = self.write("bundle.tar.gz", buf.getvalue())
        res = inspect_archive(tgz)
        self.assertEqual((res.status, res.texts), ("ok", [("dir/inner.txt", "inside tar")]))

        gz = self.write("log.txt.gz", gzip.compress(b"plain text"))
        res = inspect_archive(gz)
        self.assertEqual((res.status, res.texts), ("ok", [("log.txt", "plain text")]))

    def test_unsupported_and_oversized_members(self):
        seven = self.write("x.7z", b"7z\xbc\xaf")
        self.assertEqual(inspect_archive(seven).status, "unsupported")

        path = make_zip(self.root / "big.zip", [("big.txt", "a" * 100)])
        res = inspect_archive(path, max_member_bytes=10)
        self.assertEqual(res.texts, [])
        self.assertEqual(res.skipped, [("big.txt", "text over 10 bytes")])


class BrainPlanTests(TempFolder):
    def fake_result(self, texts, name="pack.zip"):
        return ArchiveResult(path=self.root / name, kind="zip", status="ok", members=len(texts), texts=texts)

    def test_secrets_are_never_uploaded(self):
        res = self.fake_result([("creds.txt", "db password = hunter2hunter2"), ("readme.txt", "fine")])
        plan = brain.build_plan(self.root, [res])
        paths = [d.path for d in plan.docs]
        self.assertTrue(any("readme" in p for p in paths))
        self.assertFalse(any("creds" in p for p in paths))
        self.assertTrue(any("creds.txt" in s and "password" in r for s, r in plan.skipped))
        self.assertNotIn("hunter2", "".join(d.content for d in plan.docs))

    def test_find_secrets_patterns(self):
        self.assertIn("AWS access key id", brain.find_secrets("key AKIAABCDEFGHIJKLMNOP"))
        self.assertIn("Anthropic API key", brain.find_secrets("sk-ant-api03-" + "a" * 30))
        self.assertEqual(brain.find_secrets("just ordinary prose about cats"), [])

    def test_split_text_respects_limit_and_roundtrips(self):
        text = ("línea " * 5000 + "\n") * 3 + "x" * 5000
        parts = brain.split_text(text, 1000)
        self.assertTrue(all(len(p.encode("utf-8")) <= 1000 for p in parts))
        self.assertEqual("".join(parts), text)

    def test_large_member_becomes_parts_under_memory_limit(self):
        big = ("row,value\n" * 30000)
        plan = brain.build_plan(self.root, [self.fake_result([("data.csv", big)])])
        member_docs = [d for d in plan.docs if d.path != brain.INDEX_PATH]
        self.assertGreater(len(member_docs), 1)
        for doc in plan.docs:
            self.assertLess(len(doc.content.encode("utf-8")), brain.MEMORY_MAX_BYTES)


class FakeMemories:
    def __init__(self):
        self.rows = {}
        self.counter = 0
        self.calls = []

    def list(self, store_id, path_prefix=None, view=None, **_):
        return [SimpleNamespace(type="memory", id=i, path=r["path"], content=r["content"]) for i, r in self.rows.items()]

    def create(self, store_id, path, content):
        if any(r["path"] == path for r in self.rows.values()):
            raise RuntimeError("409 conflict")
        self.counter += 1
        memory_id = f"mem_{self.counter}"
        self.rows[memory_id] = {"path": path, "content": content}
        self.calls.append(("create", path))
        return SimpleNamespace(id=memory_id)

    def update(self, memory_id, memory_store_id, content=None, path=None):
        if content is not None:
            self.rows[memory_id]["content"] = content
        if path is not None:
            self.rows[memory_id]["path"] = path
        self.calls.append(("update", memory_id))

    def delete(self, memory_id, memory_store_id):
        del self.rows[memory_id]
        self.calls.append(("delete", memory_id))


class FakeStores:
    def __init__(self):
        self.stores = []
        self.memories = FakeMemories()

    def list(self, include_archived=False, **_):
        return list(self.stores)

    def create(self, name, description=None, **_):
        store = SimpleNamespace(id=f"memstore_{len(self.stores) + 1}", name=name)
        self.stores.append(store)
        return store


def fake_client():
    return SimpleNamespace(beta=SimpleNamespace(memory_stores=FakeStores()))


class SyncTests(TempFolder):
    def test_create_then_unchanged_then_update_and_prune(self):
        client = fake_client()
        sync = brain.MemorySync(client, "archive-brain")
        store_id = sync.ensure_store()
        self.assertEqual(sync.ensure_store(), store_id)  # reuses the store by name

        res = ArchiveResult(path=self.root / "pack.zip", kind="zip", status="ok", members=1,
                            texts=[("a.txt", "first version")])
        docs = brain.build_plan(self.root, [res]).docs

        first = sync.sync(store_id, docs)
        self.assertEqual((first.created, first.updated, first.unchanged), (len(docs), 0, 0))

        second = sync.sync(store_id, docs)
        self.assertEqual((second.created, second.updated, second.unchanged), (0, 0, len(docs)))

        res.texts = [("a.txt", "second version")]
        changed = brain.build_plan(self.root, [res]).docs
        third = sync.sync(store_id, changed)
        self.assertGreaterEqual(third.updated, 1)

        client.beta.memory_stores.memories.create(store_id, path="/archives/stale.md", content="old")
        fourth = sync.sync(store_id, changed, prune=True)
        self.assertEqual(fourth.deleted, 1)
        self.assertFalse(any(r["path"] == "/archives/stale.md" for r in client.beta.memory_stores.memories.rows.values()))


class LearningAndAutomationTests(TempFolder):
    def test_restored_file_is_not_suggested_again(self):
        from archive_brain import feedback
        from archive_brain.__main__ import main

        self.write("report.txt", b"same")
        self.write("report copy.txt", b"same")
        self.assertEqual(main(["clean", str(self.root), "--apply", "--yes"]), 0)
        qdir = next(p for p in (self.root / scan.QUARANTINE_DIRNAME).iterdir() if p.is_dir() and p.name != "runs")
        self.assertEqual(main(["restore", str(qdir)]), 0)
        self.assertTrue((self.root / "report copy.txt").exists())

        self.assertEqual(feedback.load_rejected(self.root), {"report copy.txt"})
        actions, skipped = feedback.filter_actions(self.root, cleanup.plan_cleanup(scan.scan(self.root)))
        self.assertEqual(actions, [])
        self.assertEqual(skipped, 1)

    def test_auto_once_writes_a_run_report_and_changes_nothing(self):
        from archive_brain.__main__ import main

        self.write("report.txt", b"same")
        self.write("report copy.txt", b"same")
        self.assertEqual(main(["auto", str(self.root), "--once"]), 0)
        runs = list((self.root / scan.QUARANTINE_DIRNAME / "runs").glob("*.txt"))
        self.assertEqual(len(runs), 1)
        self.assertIn("Duplicate groups: 1", runs[0].read_text(encoding="utf-8"))
        self.assertTrue((self.root / "report copy.txt").exists())  # automation does not clean by default


if __name__ == "__main__":
    unittest.main()
