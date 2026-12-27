#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

def main():
    parser = argparse.ArgumentParser(description="Read-only Markdown heading validation.")
    parser.add_argument("report", type=Path)
    parser.add_argument("--heading", action="append", required=True)
    args = parser.parse_args()
    lines = args.report.read_text(encoding="utf-8").splitlines()
    headings = {line.lstrip("#").strip() for line in lines if line.startswith("#")}
    missing = [item for item in args.heading if item not in headings]
    print(json.dumps({"passed": not missing, "missing": missing}, indent=2))
    return 1 if missing else 0

if __name__ == "__main__":
    raise SystemExit(main())
