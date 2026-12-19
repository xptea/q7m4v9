import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import runpy
import shutil
import tempfile
import types
import unittest
import zipfile
from unittest.mock import patch

here = Path(__file__).resolve().parent
scatter = types.SimpleNamespace(**runpy.run_path(str(here / "scatter.py")))
fixture = runpy.run_path(str(here / "scatter_fixture.py"))
lookup = types.SimpleNamespace(**runpy.run_path(str(here / "seed_lookup.py")))
uploads = types.SimpleNamespace(**runpy.run_path(str(here / "wait_parts.py")))


class SeedReuse(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, GITHUB_REF="refs/heads/" + lookup.BRANCH,
                         GITHUB_REPOSITORY_ID="123", GITHUB_RUN_ID="88",
                         COUNT="5", PLATFORM="macosarm64", ImageVersion="10")
        env.start()
        self.addCleanup(env.stop)
        self.metadata = {"id": 33, "head_branch": lookup.BRANCH, "head_repository_id": 123,
                         "repository_id": 123, "head_sha": "a" * 40}
        expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        self.item = {"name": "key", "expired": False, "expires_at": expiry.isoformat(),
                     "workflow_run": self.metadata}
        self.run = {**self.metadata, "path": lookup.WORKFLOW, "event": "push",
                    "head_repository": {"id": 123}, "status": "completed"}

    def get(self, path):
        if path.startswith("artifacts?"):
            return {"artifacts": [self.item]}
        self.assertEqual(path, "runs/33")
        return self.run

    def test_identity_changes_with_configuration(self):
        original = lookup.identity()
        for key, value in [("COUNT", "4"), ("ImageVersion", "11"), ("PLATFORM", "windows64")]:
            with patch.dict(os.environ, {key: value}):
                self.assertNotEqual(original, lookup.identity())

    def test_source_validation(self):
        self.assertEqual(lookup.find("key", self.get), (33, "a" * 40))
        self.assertIsNone(lookup.find("other", self.get))
        self.assertIsNone(lookup.find("key", self.get, expected_digest="sha256:" + "c" * 64))
        self.assertEqual(lookup.compatible("key", self.get), ("key", (33, "a" * 40)))
        for data, field, value in [
            (self.item, "expired", True), (self.item, "expires_at", "2020-01-01T00:00:00Z"),
            (self.metadata, "id", 88), (self.metadata, "head_repository_id", 456),
            (self.metadata, "head_branch", "other"), (self.run, "event", "pull_request"),
            (self.run, "path", "other.yml"), (self.run, "head_sha", "b" * 40),
            (self.run, "status", "in_progress"),
        ]:
            with self.subTest(field=field), patch.dict(data, {field: value}):
                self.assertIsNone(lookup.find("key", self.get))

    def test_cache_tracks_build_inputs_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(here, root / "scripts")
            for name in ("CEF_COMMIT", "CEF_VERSION", "platforms.json"):
                shutil.copyfile(here.parent / name, root / name)
            key = lookup.identity(root)
            for edit in ("test_scatter.py", "wait_parts.py", "void-actions.patch", "lib/windows.sh"):
                (root / "scripts" / edit).write_text("updated")
                self.assertEqual(key, lookup.identity(root))
            (root / "scripts/lib/macos.sh").write_text("updated")
            self.assertNotEqual(key, lookup.identity(root))

    def test_same_run_uploads(self):
        def page(path):
            self.assertTrue(path.startswith("runs/88/artifacts?"))
            if path.endswith("page=1"):
                return {"artifacts": [{"name": "unrelated", "expired": False, "size_in_bytes": 1}]*100}
            return {"artifacts": [
                {"name": "objects-cef-windows64-1", "expired": False, "size_in_bytes": 42},
                {"name": "objects-cef-windows64-2", "expired": True, "size_in_bytes": 42},
                {"name": "objects-cef-macosarm64-2", "expired": False, "size_in_bytes": 42},
                {"name": "objects-sample-windows64-2", "expired": False, "size_in_bytes": 42},
            ]}
        self.assertEqual(uploads.outstanding(page, 88, "windows64", "cef", 3), {"objects-cef-windows64-2"})
        uploads.wait(page, 88, "windows64", "cef", 2)

    def test_failed_sibling_stops_wait(self):
        def page(path):
            if "/jobs?" in path:
                return {"jobs": [{"name": "smoke / Compile part 1 on windows64", "conclusion": "failure"}]}
            return {"artifacts": []}
        with self.assertRaisesRegex(RuntimeError, "failed job"):
            uploads.wait(page, 88, "windows64", "sample", 2)

    def test_pinned_recovery_while_other_platform_runs(self):
        subject = "[cef-resume] macosarm64 33 77 " + "a" * 64
        self.item.update(id=77, digest="sha256:" + "a" * 64, name="seed-cef-macosarm64-" + "d" * 64)
        self.run["status"] = "in_progress"
        source = {"artifacts/77": self.item, "runs/33": self.run}
        changes = {"status": "ahead", "files": [{"filename": "scripts/scatter.py", "status": "modified"}]}
        def check():
            return lookup.pinned(subject, source.__getitem__, lambda _: changes)
        with patch.dict(os.environ, GITHUB_SHA="e" * 40):
            self.assertEqual(check(), (self.item["name"], (33, self.run["head_sha"])))
            for data, field, value in [
                (self.item, "expired", True), (self.item, "digest", "sha256:" + "c" * 64),
                (self.item, "name", "seed-cef-windows64-" + "d" * 64),
                (self.run, "event", "pull_request"), (self.run, "path", "other.yml"),
                (self.metadata, "head_repository_id", 321), (self.run, "head_sha", "c"*40),
                (changes, "files", [{"filename": "CEF_COMMIT", "status": "modified"}]),
            ]:
                with self.subTest(field=field), patch.dict(data, {field: value}), self.assertRaises(ValueError):
                    check()

    def test_reuse_requires_correct_plan_identity(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            fixture["create"](Path.cwd(), fake=True)
            with patch.dict(os.environ, GITHUB_RUN_ID="33", GITHUB_SHA="a" * 40, SCATTER_KEY="key"):
                scatter.plan(5, ["check"])
            with patch.dict(os.environ, SEED_RUN_ID="33", SEED_SHA="a" * 40, SCATTER_KEY="key"):
                self.assertEqual(scatter.read_plan()["run"], "33")
                for field in ("SCATTER_KEY", "SEED_RUN_ID", "SEED_SHA", "COUNT"):
                    with patch.dict(os.environ, {field: "12"}), self.assertRaises(ValueError):
                        scatter.read_plan()


class Schedule(unittest.TestCase):
    def test_restored_compiles_are_checked_by_name(self):
        group = ["obj/a.obj", "obj/b.obj"]
        preview = ["[1/4] ACTION //gen", "[2/4] CXX_MODULE obj/lib.pcm",
                   "[3/4] CXX obj\\a.obj", "[4/4] CC obj/b.obj"]
        scatter.verify_schedule(group, preview, restored=True)
        for bad in [preview[:-1], preview + [preview[-1]], preview[:-1] + ["[4/4] CC obj/other.obj"],
                    preview + ["[0/5] Regenerating ninja files"]]:
            with self.assertRaises(ValueError):
                scatter.verify_schedule(group, bad, restored=True)
        with self.assertRaises(ValueError):
            scatter.verify_schedule(group, preview, restored=False)

    def test_restored_generator_never_runs(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            fixture["create"](Path.cwd(), fake=True)
            scatter.plan(2, ["check"])
            root = Path("build.ninja")
            original = root.read_bytes()
            root.write_bytes(b"rule gn\n  command = exit 1\n  description = Regenerating ninja files\n"
                             b"build build.ninja.stamp: gn\n  generator = 1\n  depfile = build.ninja.d\n"
                             b"build build.ninja: phony build.ninja.stamp\n  generator = 1\n" + original)
            scatter.worker(0, Path("parts"))
            self.assertNotIn(b"build build.ninja.stamp:", root.read_bytes())
            self.assertTrue(root.read_bytes().endswith(original))

    def test_replay_without_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            fixture["create"](source, fake=True)
            with contextlib.chdir(source):
                scatter.snapshot(root / "graph.zip")
            with zipfile.ZipFile(root / "graph.zip") as archive:
                self.assertEqual(set(archive.namelist()), {"build.ninja", "obj/objects.ninja"})
                archive.extractall(root / "offline")
            with contextlib.chdir(root / "offline"):
                _, selected = scatter.inspect_graph(["check"])
                self.assertEqual(len(selected), 9)
                self.assertFalse(scatter.GRAPH.exists())

    def test_late_helper_does_not_block_the_workers(self):
        # Seventy objects feed a helper needed by only the last compile.
        # All 99 other compiles can run together after generating one header.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed, results = root / "seed", root / "results"
            fixture["create"](seed, fake=True, parts=99)
            with contextlib.chdir(seed):
                manifest = Path("obj/objects.ninja")
                objects = [s.split()[1].rstrip(":") for s in manifest.read_text().splitlines()
                           if s.startswith("build obj/part")]
                manifest.write_text(manifest.read_text().replace(": cxx main.cpp\n",
                    ": cxx main.cpp || helper.exe\n") +
                    "build helper.exe: link " + " ".join(objects[:70]) + "\n")
                rules, selected = scatter.inspect_graph(["check"])
                self.assertEqual(set(selected), set(objects))
                self.assertFalse(scatter.GRAPH.exists())
                self.assertFalse(Path("generated.h").exists())
                # Compare the original algorithm using a dry run of the same tree.
                all_objects = scatter.select(rules, scatter.inputs("check", manifest="build.ninja"))
                scatter.goal(all_objects)
                scatter.goal((scatter.inputs("scatter_goal") & rules.keys()) - all_objects.keys())
                old = scatter.ninja("scatter_goal", preview=True)
                self.assertEqual(len(old), 72)  # header + 70 compiles + helper
                scatter.plan(5, ["check"])
                self.assertFalse(Path("helper.exe").exists())
                self.assertFalse(any(Path(o).exists() for o in objects))
                self.assertTrue(Path("generated.h").exists())
            for i in range(5):
                with contextlib.chdir(shutil.copytree(seed, root / str(i))):
                    scatter.worker(i, results)
            with contextlib.chdir(seed):
                scatter.link(results)
                self.assertTrue(Path("helper.exe").is_file())
                self.assertTrue(Path("demo.exe").is_file())
                self.assertEqual(len(list(Path("obj").glob("*.o*"))), 100)

    def test_common_tool_stays_in_preparation(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            fixture["create"](Path.cwd(), fake=True)
            path = Path("obj/objects.ninja")
            ext = "obj" if os.name == "nt" else "o"
            path.write_text(path.read_text().replace("|| generated.h", "|| generated.h helper") +
                            f"build helper: link obj/tool.{ext}\n"
                            f"build obj/tool.{ext}: cxx main.cpp\n")
            scatter.plan(2, ["check"])
            self.assertTrue(Path("helper").is_file())
            self.assertEqual(sum(map(len, scatter.read_plan()["groups"])), 9)

    def test_malformed_graph_rejected(self):
        with self.assertRaisesRegex(ValueError, "account for all"):
            scatter.dependency_windows([], {"missing.obj"})
        with self.assertRaisesRegex(ValueError, "Cycle"):
            scatter.dependency_windows(['"1" -> "2"', '"2" -> "1"'], set())


class ProCapacity(unittest.TestCase):
    def test_full_matrices(self):
        for platform, count in (("windows64", 35), ("macosarm64", 5)):
            with self.subTest(platform=platform), patch.dict(os.environ, PLATFORM=platform), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                seed, results = root / "seed", root / "results"
                fixture["create"](seed, fake=True, parts=2 * count)
                with contextlib.chdir(seed):
                    with self.assertRaisesRegex(ValueError, "workers"):
                        scatter.plan(count + 1, ["check"])
                    scatter.plan(count, ["check"])
                    groups = scatter.read_plan()["groups"]
                    self.assertEqual([len(g) for g in groups], [3] + [2] * (count - 1))
                for i in range(count):
                    with contextlib.chdir(shutil.copytree(seed, root / str(i))):
                        scatter.worker(i, results)
                with contextlib.chdir(root / "0"):
                    scatter.link(results, local=0)
                    self.assertTrue(Path("demo.exe").exists())


class Handoff(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.seed = self.root / "seed"
        self.results = self.root / "results"
        fixture["create"](self.seed, fake=True)
        with contextlib.chdir(self.seed):
            scatter.plan(2, ["check"])
            p = scatter.read_plan()
            self.assertEqual([len(g) for g in p["groups"]], [5, 4])
            self.assertTrue(Path("generated.h").exists())
        for i in range(2):
            with contextlib.chdir(shutil.copytree(self.seed, self.root / str(i))):
                scatter.worker(i, self.results)

    def test_link(self):
        with contextlib.chdir(self.seed):
            scatter.link(self.results)
            self.assertTrue(Path("demo.exe").exists())
            self.assertEqual(len(list(Path("obj").glob("*.o*"))), 9)

    def test_link_from_first_worker(self):
        with contextlib.chdir(self.root / "0"):
            scatter.link(self.results, local=0)
            self.assertTrue(Path("demo.exe").exists())

    def test_bad_local_object(self):
        with contextlib.chdir(self.root / "0"):
            Path(scatter.read_plan()["groups"][0][0]).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "Changed local object"):
                scatter.link(self.results, local=0)

    def test_late_patch(self):
        with patch.dict(os.environ, PLATFORM="windows64"):
            # Use a self-contained out/Release layout like the real SDK.
            engine = self.root / "checkout"
            work = engine / "out/Release"
            shutil.copytree(self.seed, work)
            patch_file = engine / "edits.patch"
            edits = ""
            for source, obj in scatter.ACTION_UNITS.items():
                target = engine / source
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"original\n")
                manifest = (work / obj).parent.with_suffix(".ninja")
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text(f"build {obj}: cxx ../../{source} | generated.h\n")
                edits += f"--- a/{source}\n+++ b/{source}\n@@ -1 +1 @@\n-original\n+edited\n"
            with contextlib.chdir(work):
                p = json.loads(scatter.PLAN.read_text())
                p["platform"] = "windows64"
                scatter.PLAN.write_text(json.dumps(p))
                patch_file.write_bytes(edits.replace(".cc", ".h").encode())
                with self.assertRaisesRegex(ValueError, "Unexpected action patch"):
                    scatter.patch_actions(patch_file)
                patch_file.write_bytes(edits.encode())
                Path(obj).parent.mkdir(parents=True, exist_ok=True)
                Path(obj).touch()
                with self.assertRaisesRegex(ValueError, "already compiled"):
                    scatter.patch_actions(patch_file)
                Path(obj).unlink()
                scatter.patch_actions(patch_file)
                self.assertEqual(target.read_bytes(), b"edited\n")
                self.assertEqual(scatter.read_plan()["action_sources"][source], scatter.digest(target))
                with patch.dict(os.environ, SEED_SHA="0c592d3905ad2c67a26298c96b4c63b38db8de2d"):
                    p["revision"] = os.environ["SEED_SHA"]
                    scatter.PLAN.write_text(json.dumps(p))
                    scatter.patch_actions(patch_file)
                    self.assertEqual(target.read_bytes(), b"edited\n")

    def test_missing(self):
        (self.results / 'part-1.zip').unlink()
        with contextlib.chdir(self.seed), self.assertRaisesRegex(ValueError, "Missing"):
            scatter.link(self.results)

    def test_corrupt(self):
        (self.results / 'part-0.zip').write_bytes(b"corrupt")
        with contextlib.chdir(self.seed), self.assertRaisesRegex(ValueError, "SHA-256"):
            scatter.link(self.results)

    def test_wrong_seed(self):
        with contextlib.chdir(self.seed):
            scatter.PLAN.write_bytes(scatter.PLAN.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "different seed"):
                scatter.link(self.results)

    def test_wrong_worker(self):
        for ext in (".zip", ".sha256"):
            shutil.copyfile(self.results / ("part-1" + ext), self.results / ("part-0" + ext))
        with contextlib.chdir(self.seed), self.assertRaisesRegex(ValueError, "duplicate"):
            scatter.link(self.results)

    def test_stale_manifest(self):
        with contextlib.chdir(self.seed):
            Path("obj/objects.ninja").write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "Changed build definition"):
                scatter.link(self.results)


if __name__ == "__main__":
    unittest.main()
