"""Collect candidate TypeScript repositories from the GitHub search API.

Search only produces *candidates*.  Whether a candidate is human-written or
LLM-generated is decided afterwards from its git history (see provenance.py).
Set GITHUB_TOKEN to avoid the tiny anonymous rate limit.
"""
from __future__ import annotations

import os
import time
from typing import Any

import requests

API = "https://api.github.com/search/repositories"


def _headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if os.environ.get("GITHUB_TOKEN"):
        h["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    return h


def build_query(group: str, *, human_before: str, llm_after: str, min_stars: int,
                min_size_kb: int, max_size_kb: int, keyword: str | None = None) -> str:
    created = f"created:<{human_before}" if group == "human" else f"created:>={llm_after}"
    parts = ["language:TypeScript", created, f"stars:>={min_stars}",
             f"size:{min_size_kb}..{max_size_kb}", "fork:false"]
    if keyword:
        parts.insert(0, f"{keyword} in:readme,description")
    return " ".join(parts)


def search(query: str, limit: int, sort: str = "stars") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page = 1
    while len(out) < limit and page <= 10:  # the search API caps at 1000 results
        r = requests.get(API, headers=_headers(), timeout=30,
                         params={"q": query, "sort": sort, "order": "desc", "per_page": 100, "page": page})
        if r.status_code in (403, 429) and r.headers.get("X-RateLimit-Remaining") == "0":
            wait = max(1, int(r.headers.get("X-RateLimit-Reset", time.time() + 60)) - int(time.time()))
            print(f"rate-limited, sleeping {min(wait, 120)}s")
            time.sleep(min(wait, 120) + 1)
            continue
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items:
            break
        out.extend(items)
        page += 1
        time.sleep(2)  # be polite to the search endpoint (30 req/min with a token)
    return out[:limit]


def collect(group: str, *, limit: int, keywords: list[str], sort: str, snapshot_before: str,
            **query_kw: Any) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for kw in keywords or [None]:  # type: ignore[list-item]
        q = build_query(group, keyword=kw, **query_kw)
        print(f"[{group}] {q}")
        for it in search(q, limit, sort):
            seen.setdefault(it["full_name"], {
                "repo": it["full_name"], "url": it["clone_url"], "group_hint": group,
                "snapshot_before": snapshot_before if group == "human" else "",
                "created_at": it["created_at"][:10], "pushed_at": it["pushed_at"][:10],
                "stars": it["stargazers_count"], "size_kb": it["size"],
                "description": (it.get("description") or "")[:140],
            })
    return list(seen.values())[:limit]
