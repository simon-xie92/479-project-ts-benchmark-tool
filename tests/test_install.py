import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import cli, container_measure as cm, installdiag  # noqa: E402


def project(tmp, files=None, pkg=None):
    d = Path(tmp)
    (d / "package.json").write_text(json.dumps(pkg or {"name": "x"}))
    for name, text in (files or {}).items():
        (d / name).write_text(text)
    return d


class Detect(unittest.TestCase):
    def check(self, files, pkg, **want):
        with tempfile.TemporaryDirectory() as tmp:
            d = project(tmp, files, pkg)
            got = cm.detect_package_manager(d, pkg or {})
            for k, v in want.items():
                self.assertEqual(got[k], v, (k, got))

    def test_npm_default(self):
        self.check({"package-lock.json": "{}"}, {}, pm="npm", berry=False, corepack=False)

    def test_pnpm_by_lockfile_and_by_field(self):
        self.check({"pnpm-lock.yaml": ""}, {}, pm="pnpm", corepack=False)
        self.check({"pnpm-lock.yaml": ""}, {"packageManager": "pnpm@8.15.0"}, pm="pnpm", corepack=True, pm_version="8.15.0")
        self.check({}, {"packageManager": "pnpm@9.1.0+sha256.abc"}, pm="pnpm", corepack=True, pm_version="9.1.0")

    def test_yarn_classic_uses_global_yarn(self):
        self.check({"yarn.lock": "# yarn lockfile v1\n"}, {}, pm="yarn", berry=False, corepack=False)
        self.check({"yarn.lock": "# v1\n"}, {"packageManager": "yarn@1.22.19"}, pm="yarn", berry=False, corepack=False)

    def test_yarn_berry_detected_three_ways(self):
        self.check({"yarn.lock": "__metadata:\n  version: 8\n"}, {}, pm="yarn", berry=True)
        self.check({"yarn.lock": "x", ".yarnrc.yml": "nodeLinker: pnp\n"}, {}, pm="yarn", berry=True, corepack=False)
        self.check({"yarn.lock": "x"}, {"packageManager": "yarn@4.1.0+sha224.f"}, pm="yarn", berry=True, corepack=True)


class Attempts(unittest.TestCase):
    def plan(self, files=None, pkg=None):
        with tempfile.TemporaryDirectory() as tmp:
            d = project(tmp, files, pkg)
            return cm.install_attempts(d, cm.detect_package_manager(d, pkg or {}))

    def test_npm_chain_ends_without_scripts(self):
        a = self.plan({"package-lock.json": "{}"})
        self.assertEqual([x["cmd"][:2] for x in a], [["npm", "ci"], ["npm", "install"], ["npm", "install"]])
        self.assertIn("--legacy-peer-deps", a[1]["cmd"])
        self.assertEqual([x["no_scripts"] for x in a], [False, False, True])
        self.assertIn("--ignore-scripts", a[2]["cmd"])
        self.assertEqual(self.plan()[0]["cmd"][:2], ["npm", "install"])      # no lockfile -> install, not ci

    def test_yarn1_ignores_engines_and_has_script_free_fallback(self):
        a = self.plan({"yarn.lock": "# v1"})
        self.assertTrue(all("--ignore-engines" in x["cmd"] for x in a[:3]))
        self.assertTrue(a[2]["no_scripts"] and "--ignore-scripts" in a[2]["cmd"])
        self.assertEqual(a[-1]["cmd"][0], "npm")                               # npm fallbacks last

    def test_berry_chain(self):
        a = self.plan({"yarn.lock": "__metadata:\n"})
        self.assertEqual(a[0]["cmd"], ["yarn", "install", "--immutable"])
        self.assertEqual(a[1]["env"]["YARN_ENABLE_IMMUTABLE_INSTALLS"], "false")
        self.assertIn("--mode=skip-build", a[2]["cmd"])
        self.assertTrue(a[2]["no_scripts"])

    def test_pnpm_chain(self):
        a = self.plan({"pnpm-lock.yaml": ""})
        self.assertEqual([x["cmd"][0] for x in a], ["pnpm", "pnpm", "pnpm", "npm", "npm"])
        self.assertIn("--frozen-lockfile", a[0]["cmd"])
        self.assertIn("--no-frozen-lockfile", a[1]["cmd"])


class FakeRun:
    """Stands in for container_measure.run: scripted results per command, records every call."""
    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, cmd, cwd, timeout, env=None):
        cmd = [str(c) for c in cmd]
        self.calls.append((cmd, dict(env or {})))
        for needle, result in self.script:
            if needle in " ".join(cmd):
                return {"stdout": "", "stderr": result.get("stderr", ""), "returncode": result.get("rc", 0),
                        "timed_out": result.get("timeout", False), "seconds": 1.0}
        return {"stdout": "", "stderr": "", "returncode": 0, "timed_out": False, "seconds": 1.0}


class DoInstall(unittest.TestCase):
    def run_install(self, script, files=None, pkg=None):
        with tempfile.TemporaryDirectory() as tmp:
            repo, res = Path(tmp) / "repo", Path(tmp) / "res"
            repo.mkdir()
            res.mkdir()
            project(repo, files, pkg)
            fake = FakeRun(script)
            with mock.patch.object(cm, "REPO_ROOT", repo), mock.patch.object(cm, "RESULTS", res), mock.patch.object(cm, "run", fake):
                out = cm.do_install("", 100)
            return out, fake

    def test_clean_install(self):
        out, fake = self.run_install([], {"package-lock.json": "{}"})
        self.assertEqual((out["status"], len(out["attempts"]), out["scripts_skipped"]), ("ok", 1, False))

    def test_falls_back_to_legacy_peer_deps(self):
        out, _ = self.run_install([("npm ci", {"rc": 1, "stderr": "npm error code ERESOLVE"})], {"package-lock.json": "{}"})
        self.assertEqual((out["status"], len(out["attempts"])), ("ok", 2))

    def test_script_failure_is_survived_with_scripts_skipped(self):
        script = [("--ignore-scripts", {"rc": 0}), ("npm install", {"rc": 1, "stderr": "gyp ERR! build error"}),
                  ("npm ci", {"rc": 1, "stderr": "gyp ERR! build error"})]
        out, _ = self.run_install(script, {"package-lock.json": "{}"})
        self.assertEqual((out["status"], out["scripts_skipped"]), ("ok_no_scripts", True))
        self.assertEqual(installdiag.classify_install(out)[0], "native_build")   # tells you WHY scripts were skipped

    def test_total_failure_and_timeout(self):
        out, _ = self.run_install([("npm", {"rc": 1, "stderr": "npm error code E404"})], {"package-lock.json": "{}"})
        self.assertEqual((out["status"], len(out["attempts"])), ("failed", 3))
        out, _ = self.run_install([("npm", {"rc": 1, "timeout": True})], {"package-lock.json": "{}"})
        self.assertEqual((out["status"], len(out["attempts"])), ("timeout", 1))      # stops at the first timeout

    def test_berry_uses_corepack_and_node_modules_linker(self):
        out, fake = self.run_install([], {"yarn.lock": "__metadata:\n"}, {"packageManager": "yarn@4.1.0"})
        self.assertEqual(out["status"], "ok")
        first = fake.calls[0][0]
        self.assertEqual(first[:2], ["corepack", "enable"])
        self.assertIn("--install-directory", first)
        cmd, env = fake.calls[1]
        self.assertEqual(cmd, ["yarn", "install", "--immutable"])
        self.assertEqual(env["YARN_NODE_LINKER"], "node-modules")
        self.assertIn(".pm-bin", env["PATH"].split(":")[0])
        self.assertTrue(out["berry"] and out["corepack"])

    def test_corepack_failure_falls_back_to_global_yarn(self):
        out, _ = self.run_install([("corepack", {"rc": 1, "stderr": "no network"})], {"yarn.lock": "__metadata:\n"},
                                  {"packageManager": "yarn@4.1.0"})
        self.assertFalse(out["corepack"])
        self.assertIn("no network", out["corepack_error"])
        self.assertEqual(out["status"], "ok")

    def test_no_package_json(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cm, "REPO_ROOT", Path(tmp)):
            self.assertEqual(cm.do_install("", 10)["status"], "no_package_json")

    def test_pm_env_for_offline_phase(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cm, "RESULTS", Path(tmp)):
            self.assertEqual(cm.pm_env({}), {})
            (Path(tmp) / ".pm-bin").mkdir()
            env = cm.pm_env({"corepack": True, "berry": True})
            self.assertEqual(env["COREPACK_ENABLE_NETWORK"], "0")
            self.assertEqual(env["YARN_NODE_LINKER"], "node-modules")


class Classify(unittest.TestCase):
    def failed(self, stderr, pm="npm", cmd=None):
        return {"status": "failed", "package_manager": pm,
                "attempts": [{"cmd": cmd or f"{pm} install", "returncode": 1, "timed_out": False, "stderr_tail": stderr}]}

    def test_causes(self):
        cases = {
            "native_build": "npm error gyp ERR! stack Error: `make` failed with exit code: 2",
            "git_dependency": "npm error git ls-remote ssh://git@github.com/acme/x.git\nPermission denied (publickey).",
            "private_or_missing_package": "npm error code E404\nnpm error 404 Not Found - GET https://registry.npmjs.org/@acme%2fcore",
            "unsupported_protocol": "npm error code EUNSUPPORTEDPROTOCOL\nnpm error Unsupported URL Type \"workspace:\": workspace:*",
            "engine_or_pm_mismatch": 'error x@1.0.0: The engine "node" is incompatible with this module. Expected version ">=22".',
            "lockfile_out_of_sync": "npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
            "peer_dependency_conflict": "npm error code ERESOLVE\nnpm error Could not resolve dependency:",
            "network": "npm error code ETIMEDOUT",
            "disk_full": "npm error ENOSPC: no space left on device",
            "out_of_memory": "FATAL ERROR: Reached heap limit - JavaScript heap out of memory",
            "install_script_failed": "npm error code ELIFECYCLE\nnpm error command sh -c husky install",
            "unknown": "something entirely different happened",
        }
        for want, text in cases.items():
            self.assertEqual(installdiag.classify_install(self.failed(text))[0], want, want)

    def test_priority_native_over_generic_script_failure(self):
        text = "npm error code ELIFECYCLE\nnpm error gyp ERR! build error"
        self.assertEqual(installdiag.classify_install(self.failed(text))[0], "native_build")

    def test_detail_line_and_statuses(self):
        cause, detail = installdiag.classify_install(self.failed("a\nnpm error code E404\nb"))
        self.assertEqual(cause, "private_or_missing_package")
        self.assertIn("E404", detail)
        self.assertEqual(installdiag.classify_install({"status": "ok"})[0], "ok")
        self.assertEqual(installdiag.classify_install({"status": "timeout"})[0], "timeout")
        self.assertEqual(installdiag.classify_install({})[0], "missing")
        self.assertEqual(installdiag.classify_install({"status": "failed", "attempts": [
            {"cmd": "npm ci", "timed_out": True, "stderr_tail": ""}]})[0], "timeout")

    def test_failed_yarn_is_judged_by_yarn_not_by_the_npm_fallback(self):
        inst = {"status": "failed", "package_manager": "yarn", "attempts": [
            {"cmd": "yarn install --immutable", "stderr_tail": "YN0028: The lockfile would have been modified"},
            {"cmd": "npm install --legacy-peer-deps", "stderr_tail": "npm error code EUNSUPPORTEDPROTOCOL"}]}
        self.assertEqual(installdiag.classify_install(inst)[0], "lockfile_out_of_sync")


class InstallsCommand(unittest.TestCase):
    def test_summary_and_group_rates(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            def unit(uid, group, inst):
                (r / uid).mkdir()
                (r / uid / "install.json").write_text(json.dumps(inst))
                (r / uid / "meta.json").write_text(json.dumps({"group": group}))
            unit("h1", "human", {"status": "ok", "package_manager": "npm"})
            unit("h2", "human", {"status": "failed", "package_manager": "npm", "attempts": [
                {"cmd": "npm install", "stderr_tail": "gyp ERR! build error"}]})
            unit("h3", "human", {"status": "failed", "package_manager": "npm", "attempts": [
                {"cmd": "npm install", "stderr_tail": "gyp ERR! build error"}]})
            unit("l1", "llm", {"status": "ok_no_scripts", "package_manager": "yarn", "attempts": [
                {"cmd": "yarn install", "stderr_tail": "ELIFECYCLE prepare"}]})
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.main(["installs", "--results", str(r)])
            out = buf.getvalue()
            self.assertIn("4 installs: 1 ok, 1 ok without scripts, 2 failed", out)
            self.assertIn("human 1/3", out)
            self.assertIn("llm 1/1", out)
            self.assertIn("2 x native_build", out)
            self.assertLess(out.index("2 x native_build"), out.index("1 x install_script_failed"))


if __name__ == "__main__":
    unittest.main()
