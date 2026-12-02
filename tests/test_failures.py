import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench import analyze, container_measure as cm, runner  # noqa: E402
from bench.util import unit_id  # noqa: E402
from test_pipeline import make_repo  # noqa: E402


class Checkpointing(unittest.TestCase):
    def test_progress_is_saved_and_steps_are_named_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, res = Path(tmp) / "repo", Path(tmp) / "res"
            repo.mkdir(); res.mkdir()
            seen = {}

            def peek(name):
                def fake(*a, **k):
                    snap = json.loads((res / "result.partial.json").read_text())
                    seen[name] = (snap.get("_running"), sorted(k for k in snap if k in ("loc", "tsc", "eslint")))
                    if name == "eslint":
                        raise RuntimeError("eslint exploded")
                    return {"errors": 3} if name == "tsc" else {}
                return fake

            patches = [mock.patch.object(cm, "REPO_ROOT", repo), mock.patch.object(cm, "RESULTS", res),
                       mock.patch.object(cm, "run", return_value={"stdout": "v20", "stderr": "", "returncode": 0, "timed_out": False, "seconds": 0}),
                       *[mock.patch.object(cm, f"measure_{n}", peek(n)) for n in ("loc", "tsc", "eslint", "duplication")],
                       mock.patch.object(cm, "measure_tests", return_value={"status": "pass", "runner": "jest"}),
                       mock.patch.object(cm, "measure_coverage", return_value={"status": "skipped"})]
            with contextlib.ExitStack() as st, contextlib.redirect_stdout(io.StringIO()):
                for p in patches:
                    st.enter_context(p)
                cm.main(["measure", "--skip-tests", "--cpus", "2"])
            self.assertEqual(seen["tsc"], ("tsc", ["loc"]))                 # loc already saved when tsc starts
            self.assertEqual(seen["eslint"], ("eslint", ["loc", "tsc"]))     # and tsc when eslint starts
            final = json.loads((res / "result.json").read_text())
            self.assertEqual(final["eslint"]["status"], "error")             # one crashing tool does not stop the rest
            self.assertEqual(final["tsc"]["errors"], 3)
            self.assertNotIn("_running", final)
            self.assertFalse((res / "result.partial.json").exists())         # cleaned up after a normal finish


class FailureStub(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        up = make_repo(t, "up", "2019-06-01T12:00:00+00:00", ["init"])
        self.row = {"repo": "o/r", "group": "human", "url": str(up)}
        self.uid = unit_id(self.row)
        self.work, self.results = t / "work", t / "results"
        self.opts = runner.RunOptions(cpus=2, memory="2g")

    def tearDown(self):
        runner.CANCEL.clear()
        self.tmp.cleanup()

    def run_with(self, measure_behaviour):
        def fake(cmd, name, timeout, log_path=None):
            res = Path(next(c for c in cmd if c.endswith(":/results")).rsplit(":/results", 1)[0])
            if cmd[cmd.index("bench.container_measure") + 1] == "install":
                (res / "install.json").write_text('{"status": "ok"}')
                return 0, False
            return measure_behaviour(res)
        out = io.StringIO()
        with mock.patch.object(runner, "_run_container", fake), contextlib.redirect_stdout(out):
            counts = runner.run_all([self.row], self.work, self.results, self.opts)
        return counts, out.getvalue(), self.results / self.uid

    def test_oom_mid_run_keeps_finished_steps_and_names_the_culprit(self):
        def behaviour(res):
            (res / "result.partial.json").write_text(json.dumps({
                "schema": 1, "install": {"status": "ok"}, "loc": {"ts_code_total": 4000, "src_code": 3000, "test_code": 1000},
                "tsc": {"errors": 7, "env_suspect_errors": 0}, "_running": "tests"}))
            (res / "measure.container.json").write_text(json.dumps({"oom_killed": True, "exit_code": 137}))
            return 137, False
        counts, out, d = self.run_with(behaviour)
        self.assertEqual(counts["failed"], 1)
        self.assertIn("OUT OF MEMORY while running `tests`", out)
        self.assertIn("kept: loc, tsc", out)
        stub = json.loads((d / "result.json").read_text())
        self.assertEqual((stub["status"], stub["died_during"], stub["oom_killed"], stub["partial"]),
                         ("container_failed", "tests", True, True))
        self.assertEqual(stub["tsc"]["errors"], 7)                          # the finished work survived
        self.assertFalse(runner.is_complete(d))                             # still retried next run
        row = analyze.flatten(stub, {"slug": self.uid, "group": "human"})
        self.assertEqual((row["run_status"], row["died_during"], row["tsc_errors"]), ("container_failed", "tests", 7))
        self.assertEqual(row["tsc_errors_per_kloc"], 1.75)

    def test_death_before_any_step_finished(self):
        counts, out, d = self.run_with(lambda res: (1, False))
        stub = json.loads((d / "result.json").read_text())
        self.assertEqual((counts["failed"], stub["partial"]), (1, False))
        self.assertNotIn("kept:", out)

    def test_partial_file_does_not_leak_into_a_successful_rerun(self):
        def behaviour(res):
            (res / "result.json").write_text(json.dumps({"schema": 1, "tsc": {"errors": 0}}))
            return 0, False
        counts, _, d = self.run_with(behaviour)
        self.assertEqual(counts["done"], 1)
        self.assertNotIn("status", json.loads((d / "result.json").read_text()))


class Explain(unittest.TestCase):
    def test_messages(self):
        e = lambda *a, **k: runner.explain_failure(*a, Path("/nonexistent.log"), 3600, **k)  # noqa: E731
        self.assertIn("timed out after 60 min while running `coverage`", e(None, True, died_during="coverage"))
        self.assertIn("confirmed by Docker", e(137, False, info={"oom_killed": True}))
        msg = e(137, False)
        self.assertIn("probably out of memory", msg)
        self.assertIn("Docker did not confirm", msg)
        self.assertEqual(e(1, False), "exit 1")
        self.assertIn("exit 125 while running `loc`", e(125, False, died_during="loc"))


class WorkerCap(unittest.TestCase):
    def test_only_plain_jest_scripts_get_a_worker_cap(self):
        t = lambda script, cpus=2: cm.test_command({"scripts": {"test": script}}, cpus)  # noqa: E731
        self.assertEqual(t("jest"), ["npm", "test", "--silent", "--", "--maxWorkers=2"])
        self.assertEqual(t("tsc && jest --coverage", 3.9), ["npm", "test", "--silent", "--", "--maxWorkers=3"])
        self.assertEqual(t("jest", 0.5), ["npm", "test", "--silent", "--", "--maxWorkers=1"])
        for plain in ("vitest run", "jest && eslint .", "jest --runInBand", "jest --maxWorkers=50%", "jest | tee out",
                      "jest -i", "react-scripts test", "mocha"):
            self.assertEqual(t(plain), ["npm", "test", "--silent"], plain)
        self.assertEqual(t("jest", 0), ["npm", "test", "--silent"])         # no budget given: leave alone


class Reaping(unittest.TestCase):
    def test_inspect_then_remove(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd[:3])
            if cmd[1] == "inspect":
                return subprocess.CompletedProcess(cmd, 0, stdout="true|137|\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
            info = runner._reap("tsbench-x", Path(tmp) / "m.container.json")
            self.assertEqual(info, {"oom_killed": True, "exit_code": 137, "error": ""})
            self.assertEqual(json.loads((Path(tmp) / "m.container.json").read_text())["oom_killed"], True)
        self.assertEqual([c[1] for c in calls], ["inspect", "rm"])

    def test_docker_run_no_longer_uses_rm_and_stop_removes_exited(self):
        cmd = runner.docker_cmd("img", Path("/r"), Path("/o"), "measure", subdir="", name="n", memory="2g", cpus=2,
                                network=False, extra=[])
        self.assertNotIn("--rm", cmd)
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="tsbench-a\ntsbench-b\n")
        with mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
            self.assertEqual(runner.stop_containers(), 2)
        self.assertIn("-a", seen[0])
        self.assertEqual([c[:3] for c in seen[1:]], [["docker", "rm", "-f"]] * 2)


if __name__ == "__main__":
    unittest.main()
