#!/usr/bin/env python3
# Read and count finding severities from a local JSON array; no writes.
import argparse
import collections
import json
from pathlib import Path

def main():
    parser = argparse.ArgumentParser(description="Summarize supplied findings JSON.")
    parser.add_argument("findings", type=Path)
    data = json.loads(parser.parse_args().findings.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        parser.error("expected an array of finding objects")
    counts = collections.Counter(str(item.get("severity", "unspecified")) for item in data)
    print(json.dumps({"count": len(data), "by_severity": dict(counts)}, indent=2))

if __name__ == "__main__":
    main()
