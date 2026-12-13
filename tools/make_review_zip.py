#!/usr/bin/env python3
"""Package the project for review/transfer (stdlib only).

    python tools/make_review_zip.py [--out ../relay-capstone-review.zip]

Uses forward-slash paths (unlike PowerShell Compress-Archive), so `unzip` on
Linux extracts cleanly without warnings. Excludes the virtualenv, git history,
local databases, caches, logs and any .env file.
"""

import argparse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".venv", ".git", "__pycache__", ".pytest_cache", "scratch", "_zipstage"}
SKIP_SUFFIXES = {".db", ".db-wal", ".db-shm", ".log", ".pyc"}
SKIP_NAMES = {".env"}

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(ROOT.parent / "relay-capstone-review.zip"))
out = Path(ap.parse_args().out).resolve()

files = sorted(
    p for p in ROOT.rglob("*")
    if p.is_file()
    and not (set(p.relative_to(ROOT).parts[:-1]) & SKIP_DIRS)
    and p.suffix not in SKIP_SUFFIXES and p.name not in SKIP_NAMES and p.resolve() != out
)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in files:
        z.write(p, ("relay-capstone/" + p.relative_to(ROOT).as_posix()))
print(f"{out}  {out.stat().st_size / 1024:.1f} KB  {len(files)} files")
