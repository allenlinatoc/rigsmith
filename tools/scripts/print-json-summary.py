#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

def main():
    parser = argparse.ArgumentParser(description="Read a local JSON file and summarize its top-level shape.")
    parser.add_argument("path", type=Path)
    value = json.loads(parser.parse_args().path.read_text(encoding="utf-8"))
    result = {"type": type(value).__name__}
    if isinstance(value, (dict, list)):
        result["items"] = len(value)
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    main()
