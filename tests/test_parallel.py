"""Scheduler tests: the container call is replaced by a fake that records concurrency."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench import runner  # noqa: E402
from bench.util import unit_id  # noqa: E402
from test_pipeline import make_repo  # noqa: E402


class FakeDocker:
    def __init__(self, delay=0.3, fail=(), boom=(), cancel_on=None, interrupt_on=None):
        self.delay, self.fail, self.boom, self.cancel_on, self.interrupt_on = delay, set(fail), set(boom), cancel_on, interrupt_on
        self.lock = threading.Lock()
        self.active = {"install": 0, "measure": 0}
        self.peak = {"install": 0, "measure": 0}
        self.events = []  # (time, phase, 'start'|'end', uid)

    def __call__(self, cmd, name, timeout, log_path=None):
        phase = cmd[cmd.index("bench.container_measure") + 1]
        res = Path(next(c for c in cmd if c.endswith(":/results")).rsplit(":/results", 1)[0])
        uid = res.name
        with self.lock:
            self.active[phase] += 1
            self.peak[phase] = max(self.peak[phase], self.active[phase])
            self.events.append((time.time(), phase, "start", uid))
        try:
            time.sleep(self.delay)
            if phase == "install":
                (res / "install.json").write_text('{"status": "ok"}')
                return 0, False
            if uid == self.interrupt_on:
                raise KeyboardInterrupt
            if uid in self.boom:
                raise RuntimeError("docker exploded")
            if uid in self.fail:
                return 137, False
            if uid == self.cancel_on:
                runner.CANCEL.set()
                return 137, False
            (res / "result.json").write_text(json.dumps(
                {"schema": 1, "tsc": {"errors": 1}, "eslint": {"total": 2}, "coverage": {"statements_pct": 55.0, "branches_pct": 40.0, "functions_pct": 61.5}}))
            return 0, False
        finally:
            with self.lock:
                self.active[phase] -= 1
                self.events.append((time.time(), phase, "end", uid))

    def starts(self, phase):
        return [e for e in self.events if e[1] == phase and e[2] == "start"]


class Scheduler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.work, self.results = t / "work", t / "results"
        self.rows = []
        for i in range(6):
            up = make_repo(t, f"up{i}", "2019-06-01T12:00:00+00:00", ["init"])
            self.rows.append({"repo": f"o/r{i}", "group": "human", "url": str(up)})
        self.uids = [unit_id(r) for r in self.rows]
        self.opts = runner.RunOptions(cpus=2, memory="2g", jobs=2)

    def tearDown(self):
        runner.CANCEL.clear()
        self.tmp.cleanup()

    def go(self, fake, jobs=2, install_jobs=3, rows=None):
        out = io.StringIO()
        with mock.patch.object(runner, "_run_container", fake), contextlib.redirect_stdout(out):
            try:
                counts = runner.run_all(rows or self.rows, self.work, self.results, self.opts, jobs=jobs, install_jobs=install_jobs)
            finally:
                self.out = out.getvalue()
        return counts

    def test_concurrency_limits_and_pipelining(self):
        fake = FakeDocker()
        counts = self.go(fake)
        self.assertEqual(counts["done"], 6)
        self.assertEqual(fake.peak["measure"], 2)       # exactly --jobs measuring at once, never more
        self.assertEqual(fake.peak["install"], 3)       # exactly --install-jobs installing at once
        first_measure = min(e[0] for e in fake.starts("measure"))
        last_install_end = max(e[0] for e in fake.events if e[1] == "install" and e[2] == "end")
        self.assertLess(first_measure, last_install_end)  # measuring starts while later installs are still running
        self.assertIn("[6/6]", self.out)
        self.assertIn("tsc errors=1  eslint=2  coverage: stmts 55% branches 40% funcs 61.5%", self.out)
        for uid in self.uids:
            self.assertTrue(runner.is_complete(self.results / uid))
            self.assertEqual(json.loads((self.results / uid / "state.json").read_text())["phase"], "done")
            meta = json.loads((self.results / uid / "meta.json").read_text())
            self.assertEqual(meta["options"]["jobs"], 2)

    def test_jobs_one_is_strictly_serial_for_measuring(self):
        fake = FakeDocker(delay=0.1)
        self.go(fake, jobs=1, install_jobs=4)
        self.assertEqual(fake.peak["measure"], 1)

    def test_progress_is_printed_in_completion_order(self):
        # unit 0 measures slowly, the others fast: with ex.map the fast ones would be reported only after unit 0
        class Slow(FakeDocker):
            def __call__(s, cmd, name, timeout, log_path=None):
                if cmd[cmd.index("bench.container_measure") + 1] == "measure" and "o__r0" in " ".join(cmd):
                    time.sleep(1.0)
                return super().__call__(cmd, name, timeout, log_path)
        self.go(Slow(delay=0.05), jobs=3, install_jobs=3)
        lines = [l for l in self.out.splitlines() if "tsc errors" in l]
        self.assertIn("o__r0", lines[-1])               # the slow unit is reported last

    def test_failure_is_isolated_explained_and_retried(self):
        bad = self.uids[2]
        counts = self.go(FakeDocker(delay=0.05, fail=[bad]))
        self.assertEqual((counts["done"], counts["failed"]), (5, 1))
        self.assertIn("out of memory", self.out)
        stub = json.loads((self.results / bad / "result.json").read_text())
        self.assertEqual(stub["status"], "container_failed")
        self.assertFalse(runner.is_complete(self.results / bad))        # a crash stub is not "done"
        self.assertEqual(runner.unit_status(self.results, bad, [])[0], "failed")

        fake2 = FakeDocker(delay=0.05)                                    # second run: only the failed unit is redone
        counts2 = self.go(fake2)
        self.assertEqual((counts2["skipped"], counts2["done"]), (5, 1))
        self.assertEqual(len(fake2.starts("measure")), 1)
        self.assertTrue(runner.is_complete(self.results / bad))
        self.assertNotIn("container_failed", (self.results / bad / "result.json").read_text())

    def test_exception_in_one_unit_does_not_stop_the_batch(self):
        counts = self.go(FakeDocker(delay=0.05, boom=[self.uids[1]]))
        self.assertEqual((counts["done"], counts["error"]), (5, 1))
        self.assertIn("docker exploded", self.out)

    def test_unfetchable_repo_is_skipped_not_fatal(self):
        rows = self.rows + [{"repo": "o/missing", "group": "human", "url": str(Path(self.tmp.name) / "nope")}]
        counts = self.go(FakeDocker(delay=0.05), rows=rows)
        self.assertEqual((counts["done"], counts["skipped"]), (6, 1))
        self.assertIn("cannot fetch", self.out)

    def test_cancel_flag_leaves_interrupted_unit_resumable(self):
        victim = self.uids[0]
        fake = FakeDocker(delay=0.1, cancel_on=victim)
        self.go(fake, jobs=1, install_jobs=1)
        self.assertFalse((self.results / victim / "result.json").exists())     # no stub => next run resumes it
        self.assertEqual(runner.unit_status(self.results, victim, [])[0], "interrupted")
        self.assertEqual(len(fake.starts("measure")), 1)                       # nothing new started after cancel
        fake2 = FakeDocker(delay=0.05)
        counts = self.go(fake2)
        self.assertEqual(counts["done"], 6)

    def test_keyboard_interrupt_kills_containers_and_propagates(self):
        fake = FakeDocker(delay=0.1, interrupt_on=self.uids[0])
        with mock.patch.object(runner, "kill_running", return_value=1) as killer:
            with self.assertRaises(KeyboardInterrupt):
                self.go(fake, jobs=1, install_jobs=2)
        killer.assert_called()
        self.assertTrue(runner.CANCEL.is_set())
        self.assertIn("interrupted", self.out)


class Resources(unittest.TestCase):
    def test_plan_splits_machine_between_jobs(self):
        self.assertEqual(runner.plan_resources(2, 8, 16 * 2**30), (4, "6g", []))
        self.assertEqual(runner.plan_resources(1, 8, 16 * 2**30), (8, "13g", []))
        self.assertEqual(runner.plan_resources(4, 2, None)[0], 1)              # never below 1 CPU
        self.assertEqual(runner.plan_resources(3, 8, 8 * 2**30, memory=None)[1], "2g")  # floor of 2g

    def test_oversubscription_warns(self):
        _, _, warns = runner.plan_resources(3, 8, 16 * 2**30, cpus=4, memory="8g")
        self.assertEqual(len(warns), 2)
        self.assertIn("oversubscribed", warns[0])
        self.assertIn("OOM", warns[1])

    def test_parse_mem_and_docker_info(self):
        self.assertEqual(runner.parse_mem("6g"), 6 * 2**30)
        self.assertEqual(runner.parse_mem("512m"), 512 * 2**20)
        with self.assertRaises(ValueError):
            runner.parse_mem("lots")
        fake = subprocess.CompletedProcess([], 0, stdout="8 16777216000\n")
        with mock.patch.object(runner.subprocess, "run", return_value=fake):
            self.assertEqual(runner.docker_resources(), (8, 16777216000))
        with mock.patch.object(runner.subprocess, "run", side_effect=FileNotFoundError):
            n, m = runner.docker_resources()
            self.assertIsNone(m)
            self.assertGreaterEqual(n, 1)

    def test_docker_cmd_flags_for_clean_shutdown(self):
        cmd = runner.docker_cmd("img", Path("/r"), Path("/o"), "measure", subdir="", name="n", memory="2g", cpus=2,
                                network=False, extra=[])
        self.assertIn("--init", cmd)
        self.assertIn("ts-bench=1", cmd)
        self.assertEqual(cmd[cmd.index("--cpus") + 1], "2")


class Status(unittest.TestCase):
    def test_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            self.assertEqual(runner.unit_status(r, "a", [])[0], "pending")
            (r / "b").mkdir()
            runner.set_state(r / "b", "measuring")
            self.assertEqual(runner.unit_status(r, "b", ["tsbench-b-measure-1a2b3c"])[0], "measuring")
            self.assertEqual(runner.unit_status(r, "b", [])[0], "interrupted")      # state says running, no container
            (r / "c").mkdir()
            (r / "c" / "result.json").write_text('{"schema": 1}')
            self.assertEqual(runner.unit_status(r, "c", [])[0], "done")
            (r / "d").mkdir()
            (r / "d" / "result.json").write_text('{"status": "container_failed"}')
            runner.set_state(r / "d", "failed", reason="exit 1")
            self.assertEqual(runner.unit_status(r, "d", []), ("failed", "exit 1"))


if __name__ == "__main__":
    unittest.main()
