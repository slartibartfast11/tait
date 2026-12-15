"""Query the running radio daemon. This client never opens a serial device."""

import argparse
import http.client
import json
import sys
from contextlib import closing
from pathlib import Path

from .queries import QUERIES
from .reader import Radio


def screen(objects):
    lines = {}
    for obj in sorted(objects, key=lambda item: (item["y"], item["x"])):
        value = obj["text"] if obj["type"] == "text" else f"[icon {obj['icon_id']:02X}]"
        lines.setdefault(obj["y"], []).append(value)
    return "\n".join("   ".join(row) for row in lines.values()) or "(no display objects)"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("radio")
    parser.add_argument("command", choices=[*QUERIES, "capabilities", "cached-display"])
    parser.add_argument("--config", type=Path, default=Path("/etc/tait/radios.toml"))
    parser.add_argument("--port", type=int, help="override configured port")
    parser.add_argument("--trace", action="store_true", help="show the query and matching frames")
    parser.add_argument("--json", action="store_true", help="show all display object fields")
    args = parser.parse_args()
    try:
        radio = Radio.load(args.config, args.radio)
        port = args.port if args.port is not None else radio.port
        if port is None or not 1 <= port <= 65535:
            parser.error("Configure port or supply --port")
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=25)) as conn:
            if args.command in QUERIES:
                suffix = "?trace=true" if args.trace else ""
                conn.request("POST", "/api/v1/query/" + args.command + suffix,
                             headers={"X-Tait-Radio": args.radio})
            else:
                route = "queries" if args.command == "capabilities" else "display"
                conn.request("GET", "/api/v1/" + route)
            with conn.getresponse() as response:
                body = json.load(response)
                if response.status != 200:
                    print(f"HTTP {response.status}: {json.dumps(body)}", file=sys.stderr)
                    return 1
        if args.command in ("display", "cached-display") and not args.json:
            if args.trace:
                print(json.dumps(body.get("trace", [])), file=sys.stderr)
            frame = body.get("display", body)
            print(screen(frame["objects"]) if frame else "(display not queried)")
        else:
            print(json.dumps(body, indent=2))
        return 0
    except (OSError, http.client.HTTPException, TypeError, ValueError, KeyError) as exc:
        print(f"taitctl: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
