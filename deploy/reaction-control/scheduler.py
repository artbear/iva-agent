"""Shadow-only CLI. All structured input is read from stdin."""
import argparse
import json
from pathlib import Path
import sys
import time

from registry import process, start
from report import report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("start").add_argument("--days", type=int, choices=[2, 3], required=True)
    for name in ("queue", "observe", "owner", "tick"):
        sub.add_parser(name)
    comparison = sub.add_parser("report").add_mutually_exclusive_group()
    comparison.add_argument("--samples", type=Path)
    comparison.add_argument("--compare", nargs=2, metavar=("REMINDER_ID", "BASELINE_FROM"))
    args = parser.parse_args()
    if args.data is None:
        root = Path(__file__).resolve().parent
        if root.parts[-4:] != ("custom", "agent", "skills", "reaction-control"):
            parser.error("run the installed skill or supply --data")
        args.data = root.parents[3]
    path = args.data / "reaction-control.sqlite3"
    now = int(time.time())
    if args.command == "start":
        start(path, now, args.days)
        return
    if args.command == "report":
        samples = json.loads(args.samples.read_text()) if args.samples else None
        result = report(path, samples, args.compare)
    else:
        payload = json.load(sys.stdin) if args.command in {"observe", "owner"} else None
        result = process(path, args.command, now, payload)
    if args.command != "tick":
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
