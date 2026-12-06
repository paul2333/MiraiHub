#!/usr/bin/env python3
"""生成「上游更新 -> 待移植」的机器可读清单。

用法：
    python scripts/upstream_delta.py --repo . --from <sha> --to <sha> --out out/

只做客观取证：提交、文件、路由、平台、依赖的增删。语义判断留给人。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROUTE_RE = re.compile(r"@router\.(get|post|put|patch|delete)\(\s*['\"]([^'\"]+)")
PREFIX_RE = re.compile(r"APIRouter\(\s*prefix\s*=\s*['\"]([^'\"]+)")
BT = chr(96) * 3

AREA_ORDER = [
    ("admin/platform/marvis", "marvis"),
    ("admin/platform/", "platform"),
    ("admin/ui/", "frontend"),
    ("admin/console/", "legacy-console"),
    ("admin/routers/", "api-routers"),
    ("admin/", "backend-core"),
    ("tests/", "tests"),
    ("docs/", "docs"),
]


def git(repo, *args):
    out = subprocess.run(["git", "-C", str(repo), *args],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise SystemExit("git failed: " + " ".join(args) + " :: " + out.stderr.strip()[:300])
    return out.stdout


def area_of(path):
    for prefix, name in AREA_ORDER:
        if path.startswith(prefix):
            return name
    return path.split("/", 1)[0] if "/" in path else "root"


def changed_files(repo, frm, to):
    raw = git(repo, "diff", "--name-status", "--no-renames", frm + ".." + to)
    buckets = {"added": [], "modified": [], "deleted": []}
    for line in raw.splitlines():
        if not line.strip():
            continue
        status, _, path = line.partition("\t")
        key = {"A": "added", "M": "modified", "D": "deleted", "T": "modified"}.get(status[0], "modified")
        buckets[key].append(path)
    return buckets


def routes_at(repo, rev, paths):
    routes = set()
    for path in paths:
        if not path.endswith(".py"):
            continue
        try:
            text = git(repo, "show", rev + ":" + path)
        except SystemExit:
            continue
        prefix = ""
        m = PREFIX_RE.search(text)
        if m:
            prefix = m.group(1).rstrip("/")
        for method, route in ROUTE_RE.findall(text):
            full = prefix + route if route.startswith("/") else prefix + "/" + route
            routes.add(method.upper() + " " + full)
    return routes


def platforms_at(repo, rev):
    raw = git(repo, "ls-tree", "-d", "--name-only", rev + ":admin/platform")
    return {n for n in raw.split() if n and n != "__pycache__"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--from", dest="frm", required=True)
    ap.add_argument("--to", dest="to", required=True)
    ap.add_argument("--out", default="out")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    # 解析成完整 40 位 SHA：下游工具要拿它跟 pin 直接比对，不能是 HEAD 这种字面量
    frm = git(repo, "rev-parse", args.frm).strip()
    to = git(repo, "rev-parse", args.to).strip()

    commits = []
    for line in git(repo, "log", "--format=%H%x1f%s%x1f%an", frm + ".." + to).splitlines():
        parts = (line.split("\x1f") + ["", ""])[:3]
        commits.append({"sha": parts[0], "short": parts[0][:7], "subject": parts[1], "author": parts[2]})

    files = changed_files(repo, frm, to)
    all_files = files["added"] + files["modified"] + files["deleted"]
    area_counter = Counter(area_of(p) for p in all_files)

    plats_before = platforms_at(repo, frm)
    plats_after = platforms_at(repo, to)
    route_before = routes_at(repo, frm, files["modified"] + files["deleted"])
    route_after = routes_at(repo, to, files["modified"] + files["added"])

    deps_touched = "requirements.txt" in all_files
    dep_diff = git(repo, "diff", frm + ".." + to, "--", "requirements.txt") if deps_touched else ""

    payload = {
        "from": frm,
        "to": to,
        "commits": commits,
        "files": files,
        "by_area": dict(area_counter.most_common()),
        "routes": {"added": sorted(route_after - route_before),
                   "removed": sorted(route_before - route_after)},
        "platforms": {"added": sorted(plats_after - plats_before),
                      "removed": sorted(plats_before - plats_after)},
        "dependencies": {"touched": deps_touched, "diff": dep_diff},
    }

    out = repo / args.out
    out.mkdir(parents=True, exist_ok=True)
    slug = frm[:7] + ".." + to[:7]
    json_path = out / ("upstream-delta-" + slug + ".json")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md = ["# 上游增量 " + slug, "", "- from: " + frm, "- to: " + to,
          "- 提交 " + str(len(commits)) + " 个，文件 " + str(len(all_files)) + " 个", ""]
    md.append("## 提交")
    for c in commits:
        md.append("- " + c["short"] + " " + c["subject"])
    md.append("")
    md.append("## 按领域")
    for area, count in area_counter.most_common():
        md.append("- " + area + ": " + str(count))
    md.append("")
    if payload["platforms"]["added"]:
        md.append("## 新平台")
        md.extend("- " + p for p in payload["platforms"]["added"])
        md.append("")
    if payload["routes"]["added"] or payload["routes"]["removed"]:
        md.append("## 路由变化")
        md.extend("- 新增 " + r for r in payload["routes"]["added"])
        md.extend("- 删除 " + r for r in payload["routes"]["removed"])
        md.append("")
    if deps_touched:
        md.append("## 依赖变化 (requirements.txt)")
        md.append(BT)
        md.extend(dep_diff.splitlines()[:80])
        md.append(BT)
    md_path = out / ("upstream-delta-" + slug + ".md")
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    print("commits=" + str(len(commits)) + " files=" + str(len(all_files)) +
          " new_platforms=" + str(payload["platforms"]["added"]))
    print("json: " + str(json_path))
    print("md  : " + str(md_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
