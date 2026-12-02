"""Runs INSIDE the Docker container.

    python3 -m bench.container_measure install  [--subdir X]   (network on)
    python3 -m bench.container_measure measure  [--subdir X]   (network off)

Every measurement step is isolated: a crash or timeout in one tool is recorded
in the result JSON and never prevents the other tools from running.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import parsers

TOOLS = Path(os.environ.get("BENCH_TOOLS", "/opt/bench"))
NODE_BIN = TOOLS / "node_modules" / ".bin"
REPO_ROOT = Path(os.environ.get("BENCH_REPO", "/work/repo"))
RESULTS = Path(os.environ.get("BENCH_RESULTS", "/results"))

LOG_TAIL = 3000
EXCLUDE_DIRS = "node_modules,dist,build,coverage,.git,out,.next,reports"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def run(cmd: list, cwd: Path, timeout: int, env: dict | None = None) -> dict[str, Any]:
    """Run a command in its own process group; kill the whole group on timeout."""
    t0 = time.time()
    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd], cwd=str(cwd), env={**os.environ, **(env or {})},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return {"returncode": 127, "stdout": "", "stderr": str(exc), "timed_out": False, "seconds": 0.0}
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
    return {"returncode": proc.returncode, "stdout": out or "", "stderr": err or "",
            "timed_out": timed_out, "seconds": round(time.time() - t0, 1)}


def tail(text: str, n: int = LOG_TAIL) -> str:
    return text[-n:] if len(text) > n else text


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def step(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    t0 = time.time()
    try:
        res = fn()
    except Exception as exc:  # noqa: BLE001 - we want to survive anything
        res = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    res.setdefault("status", "ok")
    res["seconds"] = round(time.time() - t0, 1)
    return res


def find_local_bin(name: str, work: Path) -> Path | None:
    """Look for node_modules/.bin/<name> in the work dir and its parents (monorepos)."""
    d = work
    while True:
        cand = d / "node_modules" / ".bin" / name
        if cand.exists():
            return cand
        if d == REPO_ROOT or d == d.parent:
            return None
        d = d.parent


# --------------------------------------------------------------------------- #
# phase 1: install
# --------------------------------------------------------------------------- #

def detect_package_manager(d: Path, pkg: dict) -> dict[str, Any]:
    """Which package manager the project uses, and whether corepack is needed to get the right version.

    The image ships npm 10, pnpm 9 and Yarn 1.  Yarn Berry (2+) and pinned pnpm/yarn versions (the
    `packageManager` field) are obtained through corepack, which needs network: install phase only.
    """
    name, _, ver = str(pkg.get("packageManager") or "").partition("@")
    ver = ver.split("+")[0]
    if (d / "pnpm-lock.yaml").exists():
        pm = "pnpm"
    elif (d / "yarn.lock").exists():
        pm = "yarn"
    elif name in ("pnpm", "yarn"):
        pm = name
    else:
        pm = "npm"
    berry = False
    if pm == "yarn":
        lock = d / "yarn.lock"
        head = lock.read_text(errors="replace")[:2000] if lock.exists() else ""
        major = ver.split(".")[0]
        berry = (d / ".yarnrc.yml").exists() or "__metadata:" in head or (name == "yarn" and major.isdigit() and int(major) >= 2)
    corepack = name == pm and pm in ("pnpm", "yarn") and not (pm == "yarn" and not berry)
    return {"pm": pm, "berry": berry, "corepack": corepack, "pm_version": ver}


def _attempt(cmd: list[str], env: dict[str, str] | None = None, no_scripts: bool = False) -> dict[str, Any]:
    return {"cmd": cmd, "env": env or {}, "no_scripts": no_scripts}


def install_attempts(d: Path, info: dict[str, Any]) -> list[dict[str, Any]]:
    """Ordered install strategies, strictest first. The last one skips lifecycle scripts.

    Skipping scripts matters because a failing `prepare`/`postinstall` (native build, `npm run build` of a
    project that does not compile, husky...) would otherwise turn "does not build" into "cannot be measured at all".
    tsc, ESLint and the duplication/complexity metrics do not need scripts to have run.
    """
    npm_flags = ["--no-audit", "--no-fund", "--loglevel=error"]
    has_lock = any((d / f).exists() for f in ("package-lock.json", "npm-shrinkwrap.json"))
    npm_tail = [_attempt(["npm", "install", "--legacy-peer-deps", *npm_flags]),
                _attempt(["npm", "install", "--legacy-peer-deps", "--ignore-scripts", *npm_flags], no_scripts=True)]
    pm = info["pm"]
    if pm == "pnpm":
        native = [_attempt(["pnpm", "install", "--frozen-lockfile"]),
                  _attempt(["pnpm", "install", "--no-frozen-lockfile"]),
                  _attempt(["pnpm", "install", "--no-frozen-lockfile", "--ignore-scripts"], no_scripts=True)]
    elif pm == "yarn" and info["berry"]:
        mutable = {"YARN_ENABLE_IMMUTABLE_INSTALLS": "false"}  # Berry is immutable by default when CI=true
        native = [_attempt(["yarn", "install", "--immutable"]),
                  _attempt(["yarn", "install"], mutable),
                  _attempt(["yarn", "install", "--mode=skip-build"], mutable, no_scripts=True)]
    elif pm == "yarn":
        eng = ["--non-interactive", "--ignore-engines"]  # Yarn 1 enforces `engines`; npm only warns
        native = [_attempt(["yarn", "install", "--frozen-lockfile", *eng]),
                  _attempt(["yarn", "install", *eng]),
                  _attempt(["yarn", "install", *eng, "--ignore-scripts"], no_scripts=True)]
    else:
        return [_attempt(["npm", "ci" if has_lock else "install", *npm_flags]), *npm_tail]
    return native + npm_tail


def pm_env(install: dict[str, Any]) -> dict[str, str]:
    """Environment that makes the corepack-managed package manager (and Berry's linker) usable again later,
    e.g. in the offline measure phase where a test script may call `yarn`."""
    env: dict[str, str] = {}
    shim = RESULTS / ".pm-bin"
    if install.get("corepack") and shim.exists():
        env.update({"PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}", "COREPACK_HOME": str(RESULTS / ".corepack"),
                    "COREPACK_ENABLE_NETWORK": "0", "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"})
    if install.get("berry"):
        env.update({"YARN_NODE_LINKER": "node-modules", "YARN_ENABLE_TELEMETRY": "0"})  # Plug'n'Play has no node_modules for our tools
    return env


def provider_add_command(info: dict[str, Any], d: Path, spec: str) -> list[str]:
    """Add one dev dependency with the project's own package manager."""
    pm, workspaces = info["pm"], bool((read_json(d / "package.json", {}) or {}).get("workspaces"))
    if pm == "pnpm":
        return ["pnpm", "add", "-D", "--ignore-scripts", *(["-w"] if (d / "pnpm-workspace.yaml").exists() else []), spec]
    if pm == "yarn" and info["berry"]:
        return ["yarn", "add", "--dev", spec]
    if pm == "yarn":
        return ["yarn", "add", "--dev", "--ignore-scripts", "--ignore-engines", "--non-interactive", *(["-W"] if workspaces else []), spec]
    return ["npm", "install", "--no-save", "--no-audit", "--no-fund", "--loglevel=error", "--legacy-peer-deps", spec]


def ensure_vitest_coverage(install_dir: Path, work: Path, info: dict[str, Any], env: dict[str, str], timeout: int) -> dict[str, Any]:
    """Vitest cannot collect coverage without @vitest/coverage-v8 (same version as vitest), and the measure phase is
    offline, so fetch it now.  Best effort: failure never changes the install status."""
    pkgs = [read_json(d / "package.json", {}) or {} for d in (install_dir, work)]
    if not any(parsers.detect_test_runner(p) == "vitest" for p in pkgs):
        return {"status": "n/a"}
    if find_module_dir("@vitest/coverage-v8", work):
        return {"status": "present"}
    vdir = find_module_dir("vitest", work)
    ver = (read_json(vdir / "package.json", {}) or {}).get("version") if vdir else None
    if not ver:
        return {"status": "skipped", "reason": "vitest not found in node_modules"}
    cmd = provider_add_command(info, install_dir, f"@vitest/coverage-v8@{ver}")
    r = run(cmd, install_dir, timeout, env={**env, **({"YARN_ENABLE_IMMUTABLE_INSTALLS": "false"} if info["berry"] else {})})
    ok = r["returncode"] == 0
    return {"status": "installed" if ok else "failed", "version": ver, "cmd": " ".join(cmd), "error": "" if ok else tail(r["stderr"], 400)}


def do_install(subdir: str, timeout: int) -> dict[str, Any]:
    work = REPO_ROOT / subdir
    install_dir = REPO_ROOT if (REPO_ROOT / "package.json").exists() else work
    if not (install_dir / "package.json").exists():
        return {"status": "no_package_json"}

    pkg = read_json(install_dir / "package.json", {}) or {}
    info = detect_package_manager(install_dir, pkg)
    base_env: dict[str, str] = {"YARN_ENABLE_TELEMETRY": "0"}
    corepack_error = ""
    if info["corepack"]:
        shim = RESULTS / ".pm-bin"
        shim.mkdir(parents=True, exist_ok=True)
        r = run(["corepack", "enable", "--install-directory", shim, info["pm"]], install_dir, 120,
                env={"COREPACK_HOME": str(RESULTS / ".corepack")})
        if r["returncode"] == 0:
            base_env.update({"PATH": f"{shim}{os.pathsep}{os.environ.get('PATH', '')}",
                             "COREPACK_HOME": str(RESULTS / ".corepack"), "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0"})
        else:
            info["corepack"] = False
            corepack_error = tail(r["stderr"], 300)
    if info["berry"]:
        base_env["YARN_NODE_LINKER"] = "node-modules"

    log: list[dict] = []
    t0 = time.time()
    status = "failed"
    for att in install_attempts(install_dir, info):
        r = run(att["cmd"], install_dir, timeout, env={**base_env, **att["env"]})
        log.append({"cmd": " ".join(att["cmd"]), "returncode": r["returncode"], "timed_out": r["timed_out"],
                    "seconds": r["seconds"], "stderr_tail": tail(r["stderr"], 1500)})
        if r["returncode"] == 0:
            status = "ok_no_scripts" if att["no_scripts"] else "ok"
            break
        if r["timed_out"]:
            status = "timeout"
            break
    coverage_provider = (ensure_vitest_coverage(install_dir, work, info, base_env, timeout)
                         if status in ("ok", "ok_no_scripts") else {"status": "skipped"})
    return {"status": status, "package_manager": info["pm"], "berry": info["berry"], "corepack": info["corepack"],
            "coverage_provider": coverage_provider,
            "pm_version": info["pm_version"], "corepack_error": corepack_error, "scripts_skipped": status == "ok_no_scripts",
            "install_dir": str(install_dir), "attempts": log, "total_seconds": round(time.time() - t0, 1)}


# --------------------------------------------------------------------------- #
# phase 2: measurements
# --------------------------------------------------------------------------- #

def measure_loc(work: Path) -> dict[str, Any]:
    r = run(["cloc", "--json", "--by-file", "--quiet", f"--exclude-dir={EXCLUDE_DIRS}", "."], work, 600)
    if not r["stdout"].strip():
        return {"status": "error", "error": tail(r["stderr"], 500)}
    return parsers.parse_cloc(json.loads(r["stdout"]))


def _write_fallback_tsconfig(work: Path) -> Path:
    cfg = {
        "compilerOptions": {
            "noEmit": True, "skipLibCheck": True, "target": "ES2020", "module": "commonjs",
            "moduleResolution": "node", "esModuleInterop": True, "resolveJsonModule": True, "jsx": "react-jsx",
        },
        "include": ["**/*.ts", "**/*.tsx"],
        "exclude": ["node_modules", "dist", "build", "coverage", "out"],
    }
    path = work / "tsconfig.bench.generated.json"
    path.write_text(json.dumps(cfg, indent=2))
    return path


def measure_tsc(work: Path) -> dict[str, Any]:
    local = find_local_bin("tsc", work)
    tsc = local or (NODE_BIN / "tsc")
    version = run([tsc, "--version"], work, 60)["stdout"].strip()

    tsconfig = work / "tsconfig.json"
    used_fallback = not tsconfig.exists()
    cfg_file = _write_fallback_tsconfig(work) if used_fallback else tsconfig

    sc = run([tsc, "--showConfig", "-p", cfg_file.name], work, 120)
    try:
        cfg = json.loads(sc["stdout"])
    except ValueError:
        cfg = {}
    opts = cfg.get("compilerOptions", {}) or {}
    solution_style = bool(cfg.get("references")) and not cfg.get("files")

    if solution_style:
        cmd = [tsc, "-b", cfg_file.name, "--pretty", "false"]
    else:
        cmd = [tsc, "-p", cfg_file.name, "--noEmit", "--pretty", "false"]
    r = run(cmd, work, 1800, env={"NODE_OPTIONS": "--max-old-space-size=4096"})
    combined = r["stdout"] + "\n" + r["stderr"]
    (RESULTS / "tsc_output.txt").write_text(combined, encoding="utf-8", errors="replace")

    base = {
        "version": version, "source": "project" if local else "bundled",
        "used_fallback_config": used_fallback, "project_mode": "solution" if solution_style else "project",
        "strict": opts.get("strict"), "no_implicit_any": opts.get("noImplicitAny"),
    }
    if r["timed_out"]:
        return {**base, "status": "timeout"}
    if r["returncode"] == 127:
        return {**base, "status": "error", "error": tail(r["stderr"], 500)}
    parsed = parsers.parse_tsc_output(combined)
    return {**base, **parsed, "clean": parsed["errors"] == 0}


def measure_eslint(work: Path) -> dict[str, Any]:
    out = RESULTS / "eslint_raw.json"
    out.unlink(missing_ok=True)
    cmd = [NODE_BIN / "eslint", "-c", TOOLS / "eslint.config.mjs", "-f", "json", "-o", out,
           "--no-warn-ignored", "--no-inline-config", "."]
    r = run(cmd, work, 1800, env={"NODE_OPTIONS": "--max-old-space-size=4096"})
    if r["timed_out"]:
        return {"status": "timeout"}
    data = read_json(out)
    if data is None:
        return {"status": "error", "returncode": r["returncode"], "error": tail(r["stderr"] or r["stdout"], 800)}
    return parsers.parse_eslint_json(data, root=str(work))


def measure_duplication(work: Path) -> dict[str, Any]:
    out_dir = RESULTS / "jscpd"
    shutil.rmtree(out_dir, ignore_errors=True)
    ignore = ",".join([
        "**/node_modules/**", "**/dist/**", "**/build/**", "**/coverage/**",
        "**/*.d.ts", "**/*.test.*", "**/*.spec.*", "**/__tests__/**", "**/__mocks__/**", "**/test/**", "**/tests/**",
    ])
    cmd = [NODE_BIN / "jscpd", "--silent", "--reporters", "json", "--output", out_dir,
           "--format", "typescript,tsx", "--min-tokens", "50", "--min-lines", "5",
           "--ignore", ignore, "--gitignore", "."]
    r = run(cmd, work, 900)
    if r["timed_out"]:
        return {"status": "timeout"}
    report = read_json(out_dir / "jscpd-report.json")
    if report is None:
        return {"status": "no_data", "error": tail(r["stderr"] or r["stdout"], 500)}
    return parsers.parse_jscpd(report)


def test_command(pkg: dict[str, Any], cpus: float = 0) -> list[str]:
    """Plain `npm test`, capping Jest's worker count at the container's CPU budget.

    A container limited with --cpus still *sees* every host core, so Jest starts (cores - 1) workers of a few
    hundred MB each and can exhaust the memory limit.  The flag is only appended when the script's last command is
    plainly jest, because npm appends extra arguments to whatever command comes last.
    """
    cmd = ["npm", "test", "--silent"]
    script = str((pkg.get("scripts") or {}).get("test", ""))
    last = re.split(r"&&|\|\||;", script)[-1]
    if cpus and re.search(r"\bjest\b", last) and "|" not in last and not re.search(r"maxWorkers|runInBand|\s-i\b|\s-w\b", script):
        cmd += ["--", f"--maxWorkers={max(1, int(cpus))}"]
    return cmd


# --------------------------------------------------------------------------- #
# coverage: statements / branches / functions, collected during the one test run
# --------------------------------------------------------------------------- #

TS_EXT = "{ts,tsx,mts,cts}"
COVERAGE_EXCLUDES = ["**/*.d.ts", "**/*.{test,spec}.{ts,tsx,mts,cts,js,jsx}", "**/__tests__/**", "**/__mocks__/**",
                     "**/node_modules/**", "**/dist/**", "**/build/**", "**/coverage/**"]


def source_roots(work: Path) -> list[str]:
    roots = [r for r in ("src", "lib", "app") if (work / r).is_dir()]
    roots += [pat for pat in ("packages/*/src", "apps/*/src") if any(p.is_dir() for p in work.glob(pat))]
    return roots


def find_module_dir(name: str, work: Path) -> Path | None:
    d = work
    while True:
        cand = d / "node_modules" / name
        if cand.is_dir():
            return cand
        if d == REPO_ROOT or d == d.parent:
            return None
        d = d.parent


def _last_command_is(script: str, word: str) -> bool:
    last = re.split(r"&&|\|\||;", script)[-1]
    return bool(re.search(rf"\b{word}\b", last)) and "|" not in last


def coverage_plan(work: Path, pkg: dict[str, Any], runner: str | None, cpus: float, cov_dir: Path, v8_dir: Path) -> dict[str, Any]:
    """How to run the test suite so that it also writes an istanbul `coverage-summary.json`.

    Three engines, because "plain c8 around the test command" only works for code that runs in the main
    Node context. Jest and Vitest execute test code inside a sandbox where c8 sees nothing, so they use
    their own integrations:
      jest    built-in Istanbul instrumentation (works for every Jest version and any TS transformer)
      vitest  built-in V8 coverage (@vitest/coverage-v8, fetched during the install phase)
      other   c8 (V8 coverage) wrapped around `npm test`: mocha, jasmine, node:test, ava, tap, unknown...
    Returns {cmd, engine, mode, env, reason}; `cmd` is None when no coverage run is possible.
    """
    script = str((pkg.get("scripts") or {}).get("test", ""))
    n = max(1, int(cpus)) if cpus else 0
    roots = source_roots(work)
    include = [f"{r}/**/*.{TS_EXT}" for r in roots] or [f"**/*.{TS_EXT}"]
    plan: dict[str, Any] = {"cmd": None, "engine": None, "mode": None, "env": {}, "reason": ""}

    if runner == "jest":
        flags = ["--coverage", "--coverageReporters=json-summary", f"--coverageDirectory={cov_dir}",
                 "--coverageThreshold={}",   # a project's own threshold must not turn passing tests into a failure
                 *[f"--collectCoverageFrom={g}" for g in include], *[f"--collectCoverageFrom=!{g}" for g in COVERAGE_EXCLUDES]]
        if n and not re.search(r"maxWorkers|runInBand|\s-i\b|\s-w\b", script):
            flags.append(f"--maxWorkers={n}")
        if _last_command_is(script, "jest"):
            return {**plan, "engine": "istanbul", "mode": "script", "cmd": ["npm", "test", "--silent", "--", *flags]}
        binary = find_local_bin("jest", work)
        if binary:
            return {**plan, "engine": "istanbul", "mode": "direct", "cmd": [str(binary), *flags]}
        return {**plan, "reason": "jest: cannot append coverage flags to the test script and no local jest binary found"}

    if runner == "vitest":
        if not find_module_dir("@vitest/coverage-v8", work):
            return {**plan, "reason": "vitest: @vitest/coverage-v8 is not installed (install phase could not add it)"}
        flags = ["--coverage.enabled=true", "--coverage.provider=v8", "--coverage.reporter=json-summary",
                 f"--coverage.reportsDirectory={cov_dir}", "--coverage.reportOnFailure=true",
                 *[f"--coverage.include={g}" for g in include], *[f"--coverage.exclude={g}" for g in COVERAGE_EXCLUDES],
                 *[f"--coverage.thresholds.{m}=0" for m in ("lines", "statements", "functions", "branches")]]
        env = {"VITEST_MAX_THREADS": str(n), "VITEST_MAX_FORKS": str(n)} if n else {}
        if _last_command_is(script, "vitest"):
            return {**plan, "engine": "v8", "mode": "script", "env": env, "cmd": ["npm", "test", "--silent", "--", *flags]}
        binary = find_local_bin("vitest", work)
        if binary:
            return {**plan, "engine": "v8", "mode": "direct", "env": env, "cmd": [str(binary), "run", *flags]}
        return {**plan, "reason": "vitest: cannot append coverage flags to the test script and no local vitest binary found"}

    c8 = NODE_BIN / "c8"
    cmd = [str(c8), "--reporter=json-summary", f"--reports-dir={cov_dir}", f"--temp-directory={v8_dir}", "--clean", "--all",
           "--exclude-after-remap", *[f"--extension=.{e}" for e in ("ts", "tsx", "mts", "cts")],
           *[f"--include={r}/**" for r in roots], *[f"--exclude={g}" for g in COVERAGE_EXCLUDES], "--", *test_command(pkg, cpus)]
    return {**plan, "engine": "c8", "mode": "wrapper", "cmd": cmd}


def measure_tests(work: Path, install: dict[str, Any] | None = None, cpus: float = 0, skip: bool = False) -> dict[str, Any]:
    """Run the project's tests ONCE, with coverage collection switched on. Writes coverage/coverage-summary.json."""
    if skip:
        return {"status": "skipped", "reason": "disabled (--skip-tests)"}
    pkg = read_json(work / "package.json", {}) or {}
    script = (pkg.get("scripts") or {}).get("test", "")
    runner = parsers.detect_test_runner(pkg, [p.name for p in work.iterdir()] if work.is_dir() else [])
    if not script or "no test specified" in script:
        return {"status": "no_test_script", "runner": runner}
    cov_dir, v8_dir = RESULTS / "coverage", RESULTS / "v8-tmp"
    shutil.rmtree(cov_dir, ignore_errors=True)
    shutil.rmtree(v8_dir, ignore_errors=True)
    plan = coverage_plan(work, pkg, runner, cpus, cov_dir, v8_dir)
    cmd = plan["cmd"] or test_command(pkg, cpus)   # no coverage possible: still record whether the tests pass
    r = run(cmd, work, 1800, env={"CI": "true", **pm_env(install or {}), **plan["env"]})
    output = r["stdout"] + "\n" + r["stderr"]
    status = "timeout" if r["timed_out"] else ("pass" if r["returncode"] == 0 else "fail")
    shutil.rmtree(v8_dir, ignore_errors=True)
    return {"status": status, "runner": runner, "returncode": r["returncode"], "command": " ".join(cmd)[:400],
            "engine": plan["engine"], "mode": plan["mode"], "coverage_reason": plan["reason"],
            "threshold_message": bool(re.search(r"coverage threshold|does not meet .*threshold", output, re.I)),
            "log_tail": tail(output, 1500)}


def measure_coverage(work: Path, tests: dict[str, Any]) -> dict[str, Any]:
    """Parse the summary written by the test run into statement / branch / function / line coverage."""
    base = {"engine": tests.get("engine"), "mode": tests.get("mode")}
    if tests.get("status") in ("skipped", "no_test_script"):
        return {**base, "status": "skipped", "reason": tests.get("reason") or tests.get("status")}
    summary = read_json(RESULTS / "coverage" / "coverage-summary.json")
    if summary is None:
        why = tests.get("coverage_reason") or f"no coverage-summary.json was produced (tests: {tests.get('status')})"
        return {**base, "status": "no_data", "reason": why}
    parsed = parsers.parse_coverage_summary(summary, str(work))
    if parsed["files_reported"] == 0:
        return {**base, **parsed, "status": "no_ts_files",
                "reason": "coverage report contains no production TypeScript files (tests probably run compiled JS without source maps)"}
    return {**base, **parsed}


# --------------------------------------------------------------------------- #

def checkpoint(result: dict[str, Any]) -> None:
    """Atomically save progress so a kill (OOM, timeout) never loses the steps that already finished."""
    tmp = RESULTS / "result.partial.json.tmp"
    tmp.write_text(json.dumps(result))
    tmp.replace(RESULTS / "result.partial.json")


def do_measure(args: argparse.Namespace) -> dict[str, Any]:
    work = REPO_ROOT / args.subdir
    result: dict[str, Any] = {
        "schema": 1,
        "subdir": args.subdir,
        "install": read_json(RESULTS / "install.json", {"status": "missing"}),
        "node": run(["node", "--version"], work, 30)["stdout"].strip(),
    }

    def do(name: str, fn: Callable[[], dict[str, Any]]) -> None:
        result["_running"] = name       # if the container dies now, the host can say WHICH step killed it
        checkpoint(result)
        result[name] = step(fn)
        result.pop("_running", None)
        checkpoint(result)

    do("loc", lambda: measure_loc(work))
    do("tsc", lambda: measure_tsc(work))
    do("eslint", lambda: measure_eslint(work))
    do("duplication", lambda: measure_duplication(work))
    do("tests", lambda: measure_tests(work, result["install"], args.cpus, args.skip_tests))
    do("coverage", lambda: measure_coverage(work, result["tests"]))
    return result


# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["install", "measure"])
    ap.add_argument("--subdir", default="")
    ap.add_argument("--install-timeout", type=int, default=1800)
    ap.add_argument("--cpus", type=float, default=0, help="CPU budget of this container (caps test workers)")
    ap.add_argument("--skip-tests", action="store_true", help="do not run the tests (no coverage)")
    args = ap.parse_args(argv)

    RESULTS.mkdir(parents=True, exist_ok=True)
    if args.phase == "install":
        res = step(lambda: do_install(args.subdir, args.install_timeout))
        (RESULTS / "install.json").write_text(json.dumps(res, indent=2))
    else:
        res = do_measure(args)
        (RESULTS / "result.json").write_text(json.dumps(res, indent=2))
        (RESULTS / "result.partial.json").unlink(missing_ok=True)
    print(json.dumps({k: (v.get("status") if isinstance(v, dict) else v) for k, v in res.items()
                      if k in ("status", "install", "loc", "tsc", "eslint", "duplication", "tests", "coverage")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
