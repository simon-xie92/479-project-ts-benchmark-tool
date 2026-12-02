"""Explain why installs fail: classify the recorded install errors and summarise them across units."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

# (cause, regex over the failing attempt's stderr, advice).  Order = priority: specific before generic.
RULES: list[tuple[str, str, str]] = [
    ("native_build",
     r"gyp ERR|node-gyp|make: \*\*\*|prebuild-install|No prebuilt binaries|node-sass|Failed to build|fatal error: .*\.h",
     "A native module failed to compile on Node 20. Typical for pre-2021 dependency versions (node-sass, old sqlite3/bcrypt/"
     "canvas). Pick a later snapshot or HEAD for this project, or use it for static metrics only."),
    ("git_dependency",
     r"git ls-remote|Permission denied \(publickey\)|Host key verification failed|Could not read from remote repository|ssh://git@",
     "A dependency is fetched over git/SSH, which the container cannot reach. Not fixable from outside: replace the project."),
    ("private_or_missing_package",
     r"E404|404 Not Found|\bE401\b|\bE403\b|Unable to authenticate|ERR_PNPM_FETCH_40|YN0035|Couldn't find package",
     "A package is private, unpublished or deleted from npm. Not fixable from outside: replace the project."),
    ("unsupported_protocol",
     r"EUNSUPPORTEDPROTOCOL|Unsupported URL Type",
     "Uses workspace:/link: dependencies that npm cannot install: a yarn/pnpm monorepo whose own package manager did not "
     "work. Check the `subdir`, the lockfile and results/<unit>/install.json."),
    ("engine_or_pm_mismatch",
     r"engine \"node\" is incompatible|Unsupported engine|ERR_PNPM_UNSUPPORTED_ENGINE|EBADENGINE|defines \"packageManager\"|"
     r"configured to use|[Cc]orepack",
     "Needs a different Node or package-manager version than the image provides (Node 20, npm 10, pnpm 9, Yarn 1; pinned "
     "versions via corepack)."),
    ("lockfile_out_of_sync",
     r"can only install packages when your package\.json and package-lock\.json|Missing: .* from lock file|"
     r"ERR_PNPM_OUTDATED_LOCKFILE|ERR_PNPM_LOCKFILE|YN0028|Your lockfile needs to be updated",
     "The lockfile disagrees with package.json and the non-frozen fallback failed too; see the detail line."),
    ("peer_dependency_conflict",
     r"ERESOLVE|Could not resolve dependency",
     "Conflicting peer dependencies that even --legacy-peer-deps could not resolve."),
    ("network",
     r"ETIMEDOUT|ECONNRESET|EAI_AGAIN|ENOTFOUND|socket hang up|network (request|timeout)",
     "Network trouble (often transient). Re-run `python -m bench run`: failed units are retried."),
    ("disk_full",
     r"ENOSPC|no space left",
     "Docker is out of disk space. Try `docker system prune`."),
    ("out_of_memory",
     r"JavaScript heap out of memory|\bKilled\b",
     "Install ran out of memory. Raise --memory."),
    ("install_script_failed",
     r"ELIFECYCLE|postinstall|preinstall|\bprepare\b",
     "A lifecycle script failed even in the last attempt; see the detail line."),
]
_COMPILED = [(c, re.compile(rx), adv) for c, rx, adv in RULES]
ADVICE = {c: adv for c, _, adv in RULES} | {
    "ok": "", "ok_no_scripts": "Installed only with lifecycle scripts skipped: static metrics are valid, tests may not run.",
    "timeout": "The install exceeded --install-timeout. Raise it, or the project is hanging.",
    "crashed": "The install container died. Read results/<unit>/install.log.",
    "missing": "No install.json: the unit was never installed.", "no_package_json":
    "No package.json at the repo root or subdir: check the `subdir` column.",
    "unknown": "Not recognised. Read results/<unit>/install.json (attempts[].stderr_tail).",
}


def _last_lines(text: str) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return lines[-1][:140] if lines else ""


def classify_install(inst: dict[str, Any]) -> tuple[str, str]:
    """(cause, detail line). `ok` for a clean install."""
    status = inst.get("status", "missing")
    if status == "ok":
        return "ok", ""
    if status in ("no_package_json", "timeout", "crashed", "missing"):
        return status, ""
    attempts = inst.get("attempts") or []
    if status == "ok_no_scripts":      # the first attempt shows why the scripts had to be skipped
        ctx = attempts[:1]
    else:                              # failed: judge by the project's own package manager, not the npm fallbacks
        pm = inst.get("package_manager", "npm")
        native = [a for a in attempts if str(a.get("cmd", "")).split(" ")[0] == pm]
        ctx = (native or attempts)[-1:]
    if not ctx:
        return "unknown", ""
    if ctx[0].get("timed_out"):
        return "timeout", ""
    text = ctx[0].get("stderr_tail", "")
    for cause, rx, _ in _COMPILED:
        m = rx.search(text)
        if m:
            line = next((l.strip() for l in text.splitlines() if m.group(0) in l), m.group(0))
            return cause, line[:140]
    return "unknown", _last_lines(text)


def collect(results_dir: Path) -> list[dict[str, Any]]:
    rows = []
    for d in sorted(p for p in results_dir.iterdir() if p.is_dir()):
        f = d / "install.json"
        if not f.exists():
            continue
        try:
            inst = json.loads(f.read_text())
        except ValueError:
            inst = {"status": "crashed"}
        try:
            meta = json.loads((d / "meta.json").read_text())
        except (OSError, ValueError):
            meta = {}
        cause, detail = classify_install(inst)
        rows.append({"unit": d.name, "group": meta.get("group") or "?", "pm": inst.get("package_manager", "-"),
                     "status": inst.get("status", "missing"), "cause": cause, "detail": detail,
                     "seconds": inst.get("total_seconds")})
    return rows


def summarize(rows: list[dict[str, Any]]) -> str:
    out = [f"{'unit':44.44s} {'group':6s} {'pm':5s} {'status':14s} cause", "-" * 100]
    for r in rows:
        out.append(f"{r['unit']:44.44s} {r['group']:6s} {r['pm']:5s} {r['status']:14s} {r['cause']}"
                   + (f"  | {r['detail']}" if r["detail"] else ""))
    n = len(rows)
    bad = [r for r in rows if r["status"] not in ("ok", "ok_no_scripts")]
    out.append("")
    out.append(f"{n} installs: {sum(r['status'] == 'ok' for r in rows)} ok, "
               f"{sum(r['status'] == 'ok_no_scripts' for r in rows)} ok without scripts, {len(bad)} failed")
    by_group: dict[str, Counter] = {}
    for r in rows:
        by_group.setdefault(r["group"], Counter())[r["status"] in ("ok", "ok_no_scripts")] += 1
    out.append("success rate by group: " + ", ".join(
        f"{g} {c[True]}/{c[True] + c[False]}" for g, c in sorted(by_group.items())))
    causes = Counter(r["cause"] for r in rows if r["cause"] != "ok")
    if causes:
        out.append("\ncauses (most common first):")
        for cause, k in causes.most_common():
            out.append(f"  {k:3d} x {cause}: {ADVICE.get(cause, '')}")
    return "\n".join(out)
