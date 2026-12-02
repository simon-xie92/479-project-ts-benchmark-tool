import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench import analyze, container_measure as cm  # noqa: E402
from test_cohorts import write_unit  # noqa: E402


def cov(c, t):
    return {"covered": c, "total": t}


class Env:
    """A fake project + results dir wired into container_measure."""
    def __init__(self, tmp, pkg, files=(), bins=(), modules=()):
        self.root, self.res = Path(tmp) / "repo", Path(tmp) / "res"
        self.root.mkdir()
        self.res.mkdir()
        (self.root / "package.json").write_text(json.dumps(pkg))
        for f in files:
            (self.root / f).parent.mkdir(parents=True, exist_ok=True)
            (self.root / f).write_text("x")
        for b in bins:
            (self.root / "node_modules" / ".bin").mkdir(parents=True, exist_ok=True)
            (self.root / "node_modules" / ".bin" / b).write_text("#!/bin/sh\n")
        for m in modules:
            (self.root / "node_modules" / m).mkdir(parents=True, exist_ok=True)
        self.patches = [mock.patch.object(cm, "REPO_ROOT", self.root), mock.patch.object(cm, "RESULTS", self.res),
                        mock.patch.object(cm, "NODE_BIN", Path(tmp) / "tools-bin")]

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self.patches:
            p.stop()

    def plan(self, runner, cpus=2):
        pkg = json.loads((self.root / "package.json").read_text())
        return cm.coverage_plan(self.root, pkg, runner, cpus, self.res / "coverage", self.res / "v8-tmp")


class Plans(unittest.TestCase):
    def test_jest_uses_its_own_istanbul_integration(self):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "jest"}}, ["src/a.ts"]) as e:
            p = e.plan("jest")
            self.assertEqual((p["engine"], p["mode"]), ("istanbul", "script"))
            cmd = p["cmd"]
            self.assertEqual(cmd[:4], ["npm", "test", "--silent", "--"])
            self.assertIn("--coverage", cmd)
            self.assertIn("--coverageReporters=json-summary", cmd)
            self.assertIn("--coverageThreshold={}", cmd)                         # project thresholds must not fail the run
            self.assertIn(f"--coverageDirectory={e.res / 'coverage'}", cmd)
            self.assertIn("--collectCoverageFrom=src/**/*.{ts,tsx,mts,cts}", cmd)  # untested files are counted too
            self.assertIn("--collectCoverageFrom=!**/*.d.ts", cmd)
            self.assertIn("--maxWorkers=2", cmd)

    def test_jest_script_that_cannot_take_extra_flags(self):
        script = {"scripts": {"test": "jest && eslint ."}}
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, script, bins=["jest"]) as e:
            p = e.plan("jest")
            self.assertEqual(p["mode"], "direct")                                # runs node_modules/.bin/jest itself
            self.assertTrue(p["cmd"][0].endswith("node_modules/.bin/jest"))
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, script) as e:
            p = e.plan("jest")
            self.assertIsNone(p["cmd"])
            self.assertIn("jest", p["reason"])                                    # explained, never silently wrong

    def test_jest_keeps_users_worker_settings(self):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "jest --runInBand"}}) as e:
            self.assertFalse([a for a in e.plan("jest")["cmd"] if a.startswith("--maxWorkers")])

    def test_vitest_needs_its_coverage_provider(self):
        pkg = {"scripts": {"test": "vitest run"}}
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, pkg) as e:
            p = e.plan("vitest")
            self.assertIsNone(p["cmd"])
            self.assertIn("coverage-v8", p["reason"])
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, pkg, modules=["@vitest/coverage-v8"]) as e:
            p = e.plan("vitest", cpus=3)
            self.assertEqual((p["engine"], p["mode"]), ("v8", "script"))
            self.assertIn("--coverage.provider=v8", p["cmd"])
            self.assertIn("--coverage.reportOnFailure=true", p["cmd"])
            self.assertIn("--coverage.thresholds.lines=0", p["cmd"])
            self.assertEqual(p["env"]["VITEST_MAX_FORKS"], "3")

    def test_everything_else_is_wrapped_in_c8(self):
        for runner in ("mocha", "jasmine", "node:test", "ava", None):
            with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "mocha"}}, ["src/a.ts", "packages/x/src/b.ts"]) as e:
                p = e.plan(runner)
                self.assertEqual((p["engine"], p["mode"]), ("c8", "wrapper"), runner)
                cmd = p["cmd"]
                self.assertTrue(cmd[0].endswith("c8"))
                for flag in ("--reporter=json-summary", "--all", "--exclude-after-remap", "--extension=.ts", "--include=src/**",
                             "--include=packages/*/src/**", f"--reports-dir={e.res / 'coverage'}"):
                    self.assertIn(flag, cmd)
                self.assertEqual(cmd[cmd.index("--") + 1:], ["npm", "test", "--silent"])   # c8 wraps the project's own command

    def test_source_roots(self):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {}, ["src/a.ts", "lib/b.ts", "apps/web/src/c.ts", "other/d.ts"]) as e:
            self.assertEqual(cm.source_roots(e.root), ["src", "lib", "apps/*/src"])


class MeasureCoverage(unittest.TestCase):
    """A fake test run that writes coverage-summary.json where the plan told it to."""
    @staticmethod
    def fake_run(summary, rc=0):
        def run(cmd, cwd, timeout, env=None):
            cmd = [str(c) for c in cmd]
            for prefix in ("--coverageDirectory=", "--reports-dir=", "--coverage.reportsDirectory="):
                for arg in cmd:
                    if arg.startswith(prefix) and summary is not None:
                        d = Path(arg[len(prefix):])
                        d.mkdir(parents=True, exist_ok=True)
                        (d / "coverage-summary.json").write_text(json.dumps(summary))
            return {"stdout": "", "stderr": "", "returncode": rc, "timed_out": False, "seconds": 1.0}
        return run

    def measure(self, pkg, summary, rc=0, files=("src/a.ts",), **kw):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, pkg, files, **kw) as e, \
                mock.patch.object(cm, "run", self.fake_run(summary, rc)):
            tests = cm.measure_tests(e.root, {}, 2)
            return tests, cm.measure_coverage(e.root, tests), e

    def good(self, root="/x"):
        return {"total": {}, f"{root}/src/a.ts": {"statements": cov(8, 10), "branches": cov(1, 2), "functions": cov(2, 2), "lines": cov(8, 10)}}

    def test_passing_run_gives_coverage(self):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "jest"}}, ["src/a.ts"]) as e, \
                mock.patch.object(cm, "run", self.fake_run({"total": {}, f"{e.root}/src/a.ts": self.good(e.root)[f"{e.root}/src/a.ts"]})):
            tests = cm.measure_tests(e.root, {}, 2)
            c = cm.measure_coverage(e.root, tests)
        self.assertEqual((tests["status"], tests["engine"], tests["runner"]), ("pass", "istanbul", "jest"))
        self.assertEqual((c["statements_pct"], c["branches_pct"], c["functions_pct"]), (80.0, 50.0, 100.0))
        self.assertNotIn("status", c)                                              # success carries no error status
        row = analyze.flatten({"coverage": {**c, "files_reported": 1}, "loc": {"src_files": 4, "ts_code_total": 1000}}, {"slug": "u"})
        self.assertEqual((row["cov_status"], row["cov_engine"], row["cov_files_fraction"]), ("ok", "istanbul", 0.25))

    def test_failing_tests_still_yield_coverage_and_are_reported_as_failing(self):
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "mocha"}}, ["src/a.ts"]) as e, \
                mock.patch.object(cm, "run", self.fake_run({"total": {}, f"{e.root}/src/a.ts": self.good(e.root)[f"{e.root}/src/a.ts"]}, rc=1)):
            tests = cm.measure_tests(e.root, {}, 2)
            c = cm.measure_coverage(e.root, tests)
        self.assertEqual((tests["status"], tests["engine"]), ("fail", "c8"))
        self.assertEqual(c["statements_pct"], 80.0)                               # no more "baseline must pass" gate

    def test_missing_or_useless_reports_say_why(self):
        tests, c, _ = self.measure({"scripts": {"test": "mocha"}}, None)
        self.assertEqual((c["status"], tests["status"]), ("no_data", "pass"))
        self.assertIn("no coverage-summary.json", c["reason"])
        _, c, _ = self.measure({"scripts": {"test": "vitest run"}}, None)          # provider missing: plain run, explained
        self.assertEqual(c["status"], "no_data")
        self.assertIn("coverage-v8", c["reason"])
        _, c, _ = self.measure({"scripts": {"test": "mocha"}}, {"total": {}, "/x/dist/a.js": {"statements": cov(1, 1)}})
        self.assertEqual(c["status"], "no_ts_files")
        self.assertIn("source maps", c["reason"])

    def test_no_test_script_and_skip(self):
        tests, c, _ = self.measure({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}, None)
        self.assertEqual((tests["status"], c["status"]), ("no_test_script", "skipped"))
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "jest"}}) as e:
            tests = cm.measure_tests(e.root, {}, 2, skip=True)
            self.assertEqual(tests["status"], "skipped")
            self.assertEqual(cm.measure_coverage(e.root, tests)["status"], "skipped")

    def test_threshold_failure_is_noticed_but_not_confused_with_failing_tests(self):
        def run(cmd, cwd, timeout, env=None):
            return {"stdout": "", "stderr": 'Jest: "global" coverage threshold for statements (90%) not met: 80%',
                    "returncode": 1, "timed_out": False, "seconds": 1.0}
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, {"scripts": {"test": "jest"}}) as e, mock.patch.object(cm, "run", run):
            self.assertTrue(cm.measure_tests(e.root, {}, 2)["threshold_message"])


class VitestProvider(unittest.TestCase):
    INFO = {"pm": "npm", "berry": False}

    def run_ensure(self, pkg, modules=(), rc=0, info=None):
        calls = []

        def run(cmd, cwd, timeout, env=None):
            calls.append([str(c) for c in cmd])
            return {"stdout": "", "stderr": "boom" if rc else "", "returncode": rc, "timed_out": False, "seconds": 1.0}
        with tempfile.TemporaryDirectory() as tmp, Env(tmp, pkg, modules=modules) as e:
            vd = e.root / "node_modules" / "vitest"
            if "vitest" in modules:
                (vd / "package.json").write_text(json.dumps({"version": "3.2.4"}))
            with mock.patch.object(cm, "run", run):
                out = cm.ensure_vitest_coverage(e.root, e.root, info or self.INFO, {}, 100)
        return out, calls

    def test_cases(self):
        vitest = {"devDependencies": {"vitest": "^3"}}
        out, calls = self.run_ensure({"devDependencies": {"jest": "29"}})
        self.assertEqual((out["status"], calls), ("n/a", []))                       # other runners: nothing to do
        out, calls = self.run_ensure(vitest, ["vitest", "@vitest/coverage-v8"])
        self.assertEqual((out["status"], calls), ("present", []))
        out, calls = self.run_ensure(vitest, ["vitest"])
        self.assertEqual(out["status"], "installed")
        self.assertIn("@vitest/coverage-v8@3.2.4", calls[0])                          # same version as vitest itself
        self.assertEqual(calls[0][:3], ["npm", "install", "--no-save"])
        out, _ = self.run_ensure(vitest, ["vitest"], rc=1)
        self.assertEqual((out["status"], out["error"]), ("failed", "boom"))
        out, _ = self.run_ensure(vitest, [])
        self.assertEqual(out["status"], "skipped")

    def test_add_command_per_package_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "package.json").write_text(json.dumps({"workspaces": ["packages/*"]}))
            (d / "pnpm-workspace.yaml").write_text("")
            spec = "@vitest/coverage-v8@3.2.4"
            self.assertEqual(cm.provider_add_command({"pm": "pnpm", "berry": False}, d, spec), ["pnpm", "add", "-D", "--ignore-scripts", "-w", spec])
            self.assertIn("-W", cm.provider_add_command({"pm": "yarn", "berry": False}, d, spec))
            self.assertEqual(cm.provider_add_command({"pm": "yarn", "berry": True}, d, spec), ["yarn", "add", "--dev", spec])
            self.assertIn("--no-save", cm.provider_add_command({"pm": "npm", "berry": False}, d, spec))


class EngineNotice(unittest.TestCase):
    def test_mixed_engines_are_called_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            rd = Path(tmp)
            for i in range(4):
                write_unit(rd, f"h{i}", group="human", cohort="human", repo=f"h/{i}", version="", commit_date="2020-01-01T00:00:00+00:00",
                           cyc=2.0 + i, errors=0, coverage=60 + i)
                write_unit(rd, f"l{i}", group="llm", cohort="llm", repo=f"l/{i}", version="", commit_date="2025-01-01T00:00:00+00:00",
                           cyc=3.0 + i, errors=2, coverage=70 + i)
            f = rd / "l0" / "result.json"
            d = json.loads(f.read_text())
            d["coverage"]["engine"] = "v8"
            d["coverage"]["files_reported"] = 1                                       # 1 of 1500-LOC... src_files=1500 -> thin
            d["loc"]["src_files"] = 10
            f.write_text(json.dumps(d))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                analyze.main(str(rd))
            text = out.getvalue()
            self.assertIn("different engines", text)
            self.assertIn("v8", text)
            self.assertIn("covers < 50% of the production files", text)               # inflated-coverage guard


if __name__ == "__main__":
    unittest.main()
