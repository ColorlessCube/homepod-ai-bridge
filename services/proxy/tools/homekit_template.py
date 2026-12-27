"""Adds one home-control template, taken from a recorded turn, to the proxy's template file.

Only Apple's semantic parse data (ProtoIntent protobufs) of the turn's RunSiriKitExecutor
is kept: no contact card, device or session identifiers, which the HomePod does not need
(a study-light turn on 2026-12-24 without them was carried out).

    python tools/homekit_template.py data/live_capture/<session>.events.json --turn 1 \
        --name 厨房灯 --action on
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "src" / "homepod_proxy" / "homekit_templates.json"


def turn_parses(capture: Path, turn: int) -> list[str]:
    """The base64 ProtoIntent parses of the RunSiriKitExecutor in the given turn (1-based)."""
    count = 0
    for event in json.loads(capture.read_text("utf-8"))["events"]:
        plist = event.get("plist")
        if not isinstance(plist, dict):
            continue
        if plist.get("$class") == "StartSpeechRequest":
            count += 1
        if count != turn or event.get("direction") != "response" or plist.get("$class") != "AddResultObjects":
            continue
        for item in plist.get("objects") or []:
            if item.get("$class") != "RunSiriKitExecutor":
                continue
            parse = item["parse"]
            primary = parse["nlv3Parse"]["data"]["$base64"]
            alternatives = [a["data"]["$base64"] for a in parse.get("nlv3ParseWithAlternatives") or []]
            if alternatives and alternatives[0] != primary:
                raise SystemExit("the first alternative is not the primary parse")
            for data in alternatives or [primary]:
                base64.b64decode(data, validate=True)
            return alternatives or [primary]
    raise SystemExit(f"turn {turn} has no RunSiriKitExecutor")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    parser.add_argument("--turn", type=int, required=True, help="1-based turn in the capture")
    parser.add_argument("--name", required=True, help="the name the voice service uses, such as 厨房灯")
    parser.add_argument("--action", choices=("on", "off"), required=True)
    parser.add_argument("--out", type=Path, default=TEMPLATES)
    args = parser.parse_args()
    parses = turn_parses(args.capture, args.turn)
    data = json.loads(args.out.read_text("utf-8")) if args.out.exists() else {"templates": []}
    data["templates"] = [t for t in data["templates"] if (t["name"], t["action"]) != (args.name, args.action)]
    data["templates"].append({"name": args.name, "action": args.action, "parses": parses})
    data["templates"].sort(key=lambda t: (t["name"], t["action"]))
    args.out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", "utf-8")
    print(f"{args.name} {args.action}: {len(parses)} parses -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
