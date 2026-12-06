#!/usr/bin/env python3
"""Resolve remaining .gitignore conflict blocks as a union (keep both sides).

Usage: python scripts/_gitignore_union.py .gitignore
"""
import sys

path = sys.argv[1] if len(sys.argv) > 1 else ".gitignore"
raw = open(path, "rb").read()
s = raw.decode("utf-8", errors="replace")
nl = "\r\n" if "\r\n" in s else "\n"
lines = s.split(nl)

out, ours, theirs, mode = [], [], [], None
blocks = 0
for ln in lines:
    t = ln.strip()
    if t.startswith("<<<<<<< "):
        mode, ours, theirs = "ours", [], []
        continue
    if t == "=======" and mode == "ours":
        mode = "theirs"
        continue
    if t.startswith(">>>>>>> ") and mode == "theirs":
        mode = None
        blocks += 1
        out.extend([x for x in ours if x.strip()])
        out.extend([x for x in theirs if x.strip()])
        ours, theirs = [], []
        continue
    if mode == "ours":
        ours.append(ln)
    elif mode == "theirs":
        theirs.append(ln)
    else:
        out.append(ln)

open(path, "w", encoding="utf-8", newline="").write(nl.join(out))
print("blocks=" + str(blocks) + " lines=" + str(len(out)))
