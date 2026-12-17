import contextlib
import os
from pathlib import Path
import runpy
import shutil
import tempfile
import types
import unittest
from unittest.mock import patch

here = Path(__file__).resolve().parent
scatter = types.SimpleNamespace(**runpy.run_path(str(here / "scatter.py")))
fixture = runpy.run_path(str(here / "scatter_fixture.py"))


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
                with contextlib.chdir(seed):
                    scatter.link(results)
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
