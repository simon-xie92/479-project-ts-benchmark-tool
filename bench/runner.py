"""Host-side orchestration: clone repos, then run the two container phases per repo.

Phase 1 (install)  runs with network access so dependencies can be fetched.
Phase 2 (measure)  runs with --network none, so test suites cannot depend on the
internet (reproducibility) and untrusted repo code cannot phone home.

Parallelism is a two-stage pipeline: installs (network-bound, `install_jobs` at a time) feed measurements
(CPU-bound, `jobs` at a time) as soon as each install finishes.  CPU/memory are split between the
measuring containers so that timing-sensitive tools (StrykerJS timeouts) are not distorted by contention.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import provenance
from .util import docker_name, unit_id


@dataclass
class RunOptions:
    image: str = "ts-bench:latest"
    memory: str = "8g"
    cpus: float = 4.0
    install_timeout: int = 1800          # per install attempt, seconds
    measure_timeout: int = 9000          # whole measure container, seconds (worst case of all steps is ~1.9 h)
    skip_tests: bool = False
    force: bool = False
    jobs: int = 1                        # recorded in meta.json for provenance of the measurements


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def _default_ref(tree: Path) -> str:
    r = subprocess.run(["git", "-C", str(tree), "rev-parse", "--verify", "-q", "origin/HEAD"],
                       capture_output=True, text=True)
    return "origin/HEAD" if r.returncode == 0 else "HEAD"


def resolve_commit(tree: Path, row: dict[str, str]) -> str:
    """Which commit to measure.  Priority: `commit` column > `snapshot_before` date > default branch tip."""
    ref = (row.get("commit") or "").strip()
    if ref:
        for cand in (ref, f"origin/{ref}"):  # SHA / tag, or a branch name (clones only keep origin/<branch>)
            r = subprocess.run(["git", "-C", str(tree), "rev-parse", "--verify", "-q", f"{cand}^{{commit}}"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return r.stdout.strip()
        raise RuntimeError(f"cannot resolve ref {ref!r} (is it a commit, tag or branch of this repo?)")
    snap = (row.get("snapshot_before") or "").strip()
    if snap:
        sha = _git(tree, "rev-list", "-1", f"--before={snap}", _default_ref(tree))
        if not sha:
            raise RuntimeError(f"no commit before {snap}")
        return sha
    return _git(tree, "rev-parse", _default_ref(tree))


def prepare_tree(row: dict[str, str], work_dir: Path) -> tuple[Path, str]:
    """Make work/trees/<unit> a real git clone checked out at the unit's pinned commit; return (path, sha).

    Every unit gets its OWN partial clone (full history, file contents fetched only for the checked-out
    commit), so two versions of one project can be measured side by side.  A real `.git` directory matters:
    install scripts such as `husky install` call git inside the container, and a git *worktree* would
    point at a host path that does not exist there.
    """
    tree = work_dir / "trees" / unit_id(row)
    fresh = not tree.exists()
    if fresh:
        url = row.get("url") or f"https://github.com/{row['repo']}.git"
        tree.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", url, str(tree)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"clone failed: {r.stderr.strip()[:300]}")
    sha = resolve_commit(tree, row)
    if fresh or not (tree / ".git" / "index").exists():
        _git(tree, "checkout", "--detach", "--force", sha)
    elif _git(tree, "rev-parse", "HEAD") != sha:
        _git(tree, "checkout", "--detach", "--force", sha)
        _git(tree, "clean", "-fdxq")
    return tree, sha


def docker_cmd(image: str, repo_dir: Path, results_dir: Path, phase: str, *, subdir: str, name: str,
               memory: str, cpus: float, network: bool, extra: list[str]) -> list[str]:
    cmd = ["docker", "run", "--init", "--label", "ts-bench=1", "--name", name,
           "--memory", memory, "--cpus", str(cpus),
           "--pids-limit", "4096", "--security-opt", "no-new-privileges",
           "-v", f"{repo_dir.resolve()}:/work/repo", "-v", f"{results_dir.resolve()}:/results",
           "-w", "/work/repo", "-e", "HOME=/tmp", "-e", "CI=true",
           "-e", "HUSKY=0",  # skip git-hook installers; harmless if absent
           "-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory", "-e", "GIT_CONFIG_VALUE_0=*"]
    # --init: PID 1 in a container ignores SIGINT/SIGTERM unless it installs handlers; tini makes `docker kill` /
    # Ctrl-C actually stop the work instead of leaving orphaned containers behind.
    if hasattr(os, "getuid"):  # keep bind-mounted files owned by the host user
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    if not network:
        cmd += ["--network", "none"]
    cmd += [image, "python3", "-m", "bench.container_measure", phase, "--subdir", subdir, *extra]
    return cmd


# --------------------------------------------------------------------------- #
# resources
# --------------------------------------------------------------------------- #

def docker_resources() -> tuple[int, int | None]:
    """(CPUs, memory bytes) available to containers. For Docker Desktop this is the VM, not the host."""
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"],
                           capture_output=True, text=True, timeout=30)
        ncpu, mem = r.stdout.split()
        return int(ncpu), int(mem)
    except Exception:  # noqa: BLE001
        return os.cpu_count() or 1, None


def parse_mem(text: str) -> int:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgKMG]?)[bB]?", text.strip())
    if not m:
        raise ValueError(f"cannot parse memory size {text!r} (examples: 6g, 512m)")
    return int(float(m.group(1)) * {"": 1, "k": 2**10, "m": 2**20, "g": 2**30}[m.group(2).lower()])


def plan_resources(jobs: int, ncpu: int, mem: int | None, cpus: float | None = None,
                   memory: str | None = None) -> tuple[float, str, list[str]]:
    """Split the machine between `jobs` measuring containers. Returns (cpus, memory, warnings)."""
    c = cpus if cpus else max(1, ncpu // jobs)
    m = memory or (f"{max(2, int(mem * 0.85 / 2**30 / jobs))}g" if mem else "8g")
    warns = []
    if jobs * c > ncpu:
        warns.append(f"{jobs} jobs x {c:g} CPUs = {jobs * c:g} > {ncpu} available: CPU is oversubscribed, so runs are "
                     f"slower and time-outs more likely; lower --jobs or --cpus.")
    if mem and jobs * parse_mem(m) > mem:
        warns.append(f"{jobs} jobs x {m} > {mem / 2**30:.1f} GiB available to Docker: containers may be OOM-killed.")
    return c, m, warns


# --------------------------------------------------------------------------- #
# container execution, cancellation, state
# --------------------------------------------------------------------------- #

CANCEL = threading.Event()
_RUNNING: set[str] = set()
_RUN_LOCK = threading.Lock()
_PRINT_LOCK = threading.Lock()


def say(msg: str) -> None:
    with _PRINT_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def kill_running() -> int:
    with _RUN_LOCK:
        names = list(_RUNNING)
    for n in names:
        subprocess.run(["docker", "kill", n], capture_output=True)
    return len(names)


def _reap(name: str, info_path: Path | None) -> dict[str, Any]:
    """Ask Docker how the container ended (was it OOM-killed?), save that next to the log, then remove it.

    `--rm` is not used precisely so that this is possible: an auto-removed container takes the answer with it.
    """
    info: dict[str, Any] = {}
    r = subprocess.run(["docker", "inspect", "--format", "{{.State.OOMKilled}}|{{.State.ExitCode}}|{{.State.Error}}", name],
                       capture_output=True, text=True)
    if r.returncode == 0:
        oom, code, err = (r.stdout.strip().split("|", 2) + ["", "", ""])[:3]
        info = {"oom_killed": oom == "true", "exit_code": int(code) if code.lstrip("-").isdigit() else None, "error": err}
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if info and info_path:
        info_path.write_text(json.dumps(info))
    return info


def _run_container(cmd: list[str], name: str, timeout: int, log_path: Path | None = None) -> tuple[int | None, bool]:
    """Run one container; its output goes to `log_path` (tail -f it to watch progress)."""
    with _RUN_LOCK:
        _RUNNING.add(name)
    try:
        with open(log_path or os.devnull, "wb") as log:
            try:
                p = subprocess.run(cmd, timeout=timeout, stdout=log, stderr=subprocess.STDOUT)
                return p.returncode, False
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "kill", name], capture_output=True)
                return None, True
    finally:
        _reap(name, log_path.with_suffix(".container.json") if log_path else None)
        with _RUN_LOCK:
            _RUNNING.discard(name)


def set_state(res_dir: Path, phase: str, **extra: Any) -> None:
    (res_dir / "state.json").write_text(json.dumps(
        {"phase": phase, "updated": time.strftime("%Y-%m-%dT%H:%M:%S"), **extra}))


def is_complete(res_dir: Path) -> bool:
    """A real result (not a crash stub, which carries a top-level `status`)."""
    try:
        return "status" not in json.loads((res_dir / "result.json").read_text())
    except (OSError, ValueError):
        return False


def _log_tail(path: Path, n: int = 3) -> str:
    try:
        lines = [l for l in path.read_text(errors="replace").splitlines() if l.strip()]
        return " | ".join(lines[-n:])[:300]
    except OSError:
        return ""


def explain_failure(rc: int | None, timed_out: bool, log: Path, limit_s: int,
                    info: dict[str, Any] | None = None, died_during: str | None = None) -> str:
    where = f" while running `{died_during}`" if died_during else ""
    if timed_out:
        return f"timed out after {limit_s // 60} min{where}"
    if info and info.get("oom_killed"):
        return f"OUT OF MEMORY{where} (confirmed by Docker). Raise --memory or lower --jobs"
    if rc == 137:
        return f"killed (exit 137){where}: probably out of memory (Docker did not confirm). Raise --memory or lower --jobs"
    tail = _log_tail(log)
    return f"exit {rc}{where}" + (f": {tail}" if tail else "")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


@dataclass
class Unit:
    row: dict[str, str]
    uid: str
    tree: Path
    res_dir: Path
    subdir: str


def prepare_unit(row: dict[str, str], work_dir: Path, results_dir: Path, opts: RunOptions) -> tuple[Unit | None, str | None]:
    """Fetch the unit's tree and write meta.json. Returns (unit, None) or (None, reason-to-skip)."""
    uid = unit_id(row)
    try:
        tree, sha = prepare_tree(row, work_dir)
    except Exception as exc:  # noqa: BLE001
        return None, f"{uid}: SKIPPED, cannot fetch ({exc})"
    res_dir = results_dir / uid
    if is_complete(res_dir) and not opts.force:
        return None, f"{uid}: already done (use --force to redo)"
    res_dir.mkdir(parents=True, exist_ok=True)
    for stale in ("result.json", "install.json", "result.partial.json"):  # never mix old and new data
        (res_dir / stale).unlink(missing_ok=True)
    subdir = (row.get("subdir") or "").strip().strip("/")
    (res_dir / "meta.json").write_text(json.dumps({
        "repo": row["repo"], "slug": uid, "unit": uid, "group": row.get("group"),
        "cohort": row.get("cohort") or row.get("group"), "version": row.get("version", ""),
        "basis": row.get("basis"), "subdir": subdir, "notes": row.get("notes", ""),
        "commit": sha, "commit_date": _git(tree, "log", "-1", "--format=%cI"),
        "provenance": provenance.scan_repo(tree, subdir),
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "options": opts.__dict__,
    }, indent=2))
    return Unit(row, uid, tree, res_dir, subdir), None


def run_install(u: Unit, opts: RunOptions) -> str:
    set_state(u.res_dir, "installing")
    name = docker_name(f"tsbench-{u.uid}-install-{uuid.uuid4().hex[:6]}")[:120]
    cmd = docker_cmd(opts.image, u.tree, u.res_dir, "install", subdir=u.subdir, name=name, memory=opts.memory,
                     cpus=opts.cpus, network=True, extra=["--install-timeout", str(opts.install_timeout)])
    rc, timed_out = _run_container(cmd, name, opts.install_timeout * 4 + 300, u.res_dir / "install.log")
    if not (u.res_dir / "install.json").exists():
        (u.res_dir / "install.json").write_text(json.dumps({"status": "timeout" if timed_out else "crashed", "returncode": rc}))
    try:
        status = json.loads((u.res_dir / "install.json").read_text()).get("status", "unknown")
    except ValueError:
        status = "unknown"
    set_state(u.res_dir, "interrupted" if CANCEL.is_set() else "installed", install=status)
    return status


def run_measure(u: Unit, opts: RunOptions) -> tuple[str, str]:
    """Returns (outcome 'done'|'failed'|'interrupted', message)."""
    set_state(u.res_dir, "measuring")
    name = docker_name(f"tsbench-{u.uid}-measure-{uuid.uuid4().hex[:6]}")[:120]
    extra = ["--cpus", str(opts.cpus)]
    if opts.skip_tests:
        extra.append("--skip-tests")
    cmd = docker_cmd(opts.image, u.tree, u.res_dir, "measure", subdir=u.subdir, name=name, memory=opts.memory,
                     cpus=opts.cpus, network=False, extra=extra)
    rc, timed_out = _run_container(cmd, name, opts.measure_timeout, u.res_dir / "measure.log")
    if CANCEL.is_set():
        set_state(u.res_dir, "interrupted")   # no stub result: the next run resumes this unit
        return "interrupted", "interrupted"
    if not (u.res_dir / "result.json").exists():
        partial = _read_json(u.res_dir / "result.partial.json")
        died = partial.pop("_running", None)
        info = _read_json(u.res_dir / "measure.container.json")
        why = explain_failure(rc, timed_out, u.res_dir / "measure.log", opts.measure_timeout, info, died)
        # keep everything measured before the container died: the stub is a failure marker AND a partial result
        stub = {**partial, "schema": 1, "status": "container_timeout" if timed_out else "container_failed",
                "reason": why, "died_during": died, "oom_killed": info.get("oom_killed"), "partial": bool(partial)}
        (u.res_dir / "result.json").write_text(json.dumps(stub))
        set_state(u.res_dir, "failed", reason=why)
        kept = [k for k in ("loc", "tsc", "eslint", "duplication", "tests", "coverage") if k in partial]
        return "failed", f"FAILED: {why}" + (f"  (kept: {', '.join(kept)})" if kept else "")
    set_state(u.res_dir, "done")
    return "done", _summary(u.res_dir)


def _dig(d: Any, *keys: str) -> Any:
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def _summary(res_dir: Path) -> str:
    try:
        r = json.loads((res_dir / "result.json").read_text())
    except (OSError, ValueError):
        return "done"
    pct = lambda k: (f"{_dig(r, 'coverage', k):g}%" if _dig(r, "coverage", k) is not None else "n/a")  # noqa: E731
    if _dig(r, "coverage", "statements_pct") is None:
        cov = f"n/a ({_dig(r, 'coverage', 'reason') or _dig(r, 'coverage', 'status')})"
    else:
        cov = f"stmts {pct('statements_pct')} branches {pct('branches_pct')} funcs {pct('functions_pct')}"
    return f"tsc errors={_dig(r, 'tsc', 'errors')}  eslint={_dig(r, 'eslint', 'total')}  coverage: {cov}"


# --------------------------------------------------------------------------- #
# the scheduler
# --------------------------------------------------------------------------- #

def run_all(rows: list[dict[str, str]], work_dir: Path, results_dir: Path, opts: RunOptions, *,
            jobs: int = 1, install_jobs: int = 4) -> Counter:
    """Two-stage pipeline: install (up to `install_jobs` at once) -> measure (up to `jobs` at once).

    * a unit enters the measure queue the moment its install finishes
    * every message is printed when it happens, with a [done/total] counter
    * one unit failing (or raising) never affects the others
    * Ctrl-C kills the running containers and leaves interrupted units resumable
    """
    CANCEL.clear()
    total, counts, lock = len(rows), Counter(), threading.Lock()

    def finish(kind: str, uid: str, msg: str) -> None:
        with lock:
            counts[kind] += 1
            n = sum(counts.values())
        say(f"[{n}/{total}] {uid}: {msg}")

    def install_stage(row: dict[str, str]) -> Unit | None:
        uid = unit_id(row)
        if CANCEL.is_set():
            return None
        try:
            u, skip = prepare_unit(row, work_dir, results_dir, opts)
            if skip:
                finish("skipped", uid, skip.split(": ", 1)[-1])
                return None
            say(f"> install  {uid}")
            status = run_install(u, opts)
            say(f"  installed {uid}: {status}  (logs: {u.res_dir / 'install.log'})")
            return None if CANCEL.is_set() else u
        except Exception as exc:  # noqa: BLE001
            finish("error", uid, f"ERROR during setup/install: {type(exc).__name__}: {exc}")
            return None

    def measure_stage(u: Unit) -> None:
        if CANCEL.is_set():
            return
        try:
            say(f"> measure  {u.uid}  ({opts.cpus:g} CPUs, {opts.memory})")
            outcome, msg = run_measure(u, opts)
            finish(outcome, u.uid, msg)
        except Exception as exc:  # noqa: BLE001
            set_state(u.res_dir, "failed", reason=str(exc))
            finish("error", u.uid, f"ERROR while measuring: {type(exc).__name__}: {exc}")

    ipool = ThreadPoolExecutor(max_workers=max(1, install_jobs), thread_name_prefix="install")
    mpool = ThreadPoolExecutor(max_workers=max(1, jobs), thread_name_prefix="measure")
    try:
        ifutures = [ipool.submit(install_stage, r) for r in rows]
        mfutures = []
        for f in as_completed(ifutures):          # feed the measure queue as installs finish
            unit = f.result()
            if unit is not None:
                mfutures.append(mpool.submit(measure_stage, unit))
        for f in as_completed(mfutures):
            f.result()
    except KeyboardInterrupt:
        CANCEL.set()
        say("interrupted: stopping running containers (finished units are kept; re-run to resume)")
        kill_running()
        ipool.shutdown(wait=False, cancel_futures=True)
        mpool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        ipool.shutdown(wait=True)
        mpool.shutdown(wait=True)
    return counts


def run_repo(row: dict[str, str], trees_dir: Path, results_dir: Path, opts: RunOptions) -> str:
    """Sequential convenience wrapper (one unit, install then measure)."""
    c = run_all([row], trees_dir.parent, results_dir, opts, jobs=1, install_jobs=1)
    return ", ".join(f"{k}={v}" for k, v in sorted(c.items()))


# --------------------------------------------------------------------------- #
# status / cleanup
# --------------------------------------------------------------------------- #

def running_containers() -> list[str]:
    r = subprocess.run(["docker", "ps", "--filter", "label=ts-bench=1", "--format", "{{.Names}}"],
                       capture_output=True, text=True)
    return [n for n in r.stdout.split() if n]


def stop_containers() -> int:
    """Kill running ts-bench containers and remove any exited ones left behind."""
    r = subprocess.run(["docker", "ps", "-a", "--filter", "label=ts-bench=1", "--format", "{{.Names}}"],
                       capture_output=True, text=True)
    names = [n for n in r.stdout.split() if n]
    for n in names:
        subprocess.run(["docker", "rm", "-f", n], capture_output=True)   # rm -f kills first if it is running
    return len(names)


def unit_status(results_dir: Path, uid: str, running: list[str]) -> tuple[str, str]:
    """(state, detail) for one unit: pending | installing | measuring | done | failed | interrupted | stale."""
    res = results_dir / uid
    if is_complete(res):
        return "done", ""
    try:
        st = json.loads((res / "state.json").read_text())
    except (OSError, ValueError):
        return "pending", ""
    phase = st.get("phase", "?")
    if phase in ("installing", "measuring", "installed"):
        alive = any(docker_name(uid) in n for n in running)
        return (phase, st.get("updated", "")) if alive or phase == "installed" else ("interrupted", f"was {phase}")
    return phase, st.get("reason", "") or st.get("updated", "")


def build_image(root: Path, image: str) -> None:
    subprocess.run(["docker", "build", "-f", "docker/Dockerfile", "-t", image, "."], cwd=root, check=True)
