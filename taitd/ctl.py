"""Monitor or control the running radio daemon without opening a serial device."""

import argparse
import http.client
import json
import sys
from contextlib import closing
from pathlib import Path

from .metadata import subscribe
from .queries import QUERIES
from .reader import Radio

CONTROLS = ("select", "hold", "resume")


def screen(objects):
    lines = {}
    for obj in sorted(objects, key=lambda item: (item["y"], item["x"])):
        value = obj["text"] if obj["type"] == "text" else f"[icon {obj['icon_id']:02X}]"
        lines.setdefault(obj["y"], []).append(value)
    return "\n".join("   ".join(row) for row in lines.values()) or "(no display objects)"


def status_line(item):
    """Render reported state only. A carrier alone cannot identify a channel."""
    fields = [item["radio"], item["source"], item["phase"]]
    if item["source"] == "replay" or item["connected"]:
        channel = item["channel"]
        if channel is None:
            fields.append("channel unknown")
        else:
            fields.append(channel["mode"])
            for key in ("zone", "group", "channel"):
                if channel.get(key) is not None:
                    fields.append(f"{key} {channel[key]}")
        fields.append({True: "RX busy", False: "RX idle", None: "RX unknown"}[item["busy"]])
    return " | ".join("".join(c if c.isprintable() else " " for c in field) for field in fields)


def watch(port, radio_id, model, as_json):
    interactive = sys.stdout.isatty() and not as_json
    try:
        with closing(subscribe(port, include_receiver=True)) as stream:
            for item in stream:
                if item.get("radio") != radio_id or item.get("model") != model:
                    raise ValueError("radio ID or model mismatch, check config and port")
                line = json.dumps(item) if as_json else status_line(item)
                if interactive:
                    print("\r\033[2K" + line, end="", flush=True)
                else:
                    print(line, flush=True)
    except KeyboardInterrupt:
        return 0
    finally:
        if interactive:
            print()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("radio")
    parser.add_argument("command", choices=[*QUERIES, *CONTROLS, "capabilities", "cached-display", "watch"],
                        help="watch follows reported channel and receiver activity without polling")
    parser.add_argument("channel", nargs="?", type=int, help="channel number for select")
    parser.add_argument("--zone", type=int, help="optional TM8200 zone for select")
    parser.add_argument("--config", type=Path, default=Path("/etc/tait/radios.toml"))
    parser.add_argument("--port", type=int, help="override configured port")
    parser.add_argument("--trace", action="store_true", help="show the query and matching frames")
    parser.add_argument("--json", action="store_true", help="show full display objects or watch events")
    args = parser.parse_args()
    if args.command == "select":
        if args.channel is None or not 0 <= args.channel <= 9999:
            parser.error("select requires a channel in 0..9999")
        if args.zone is not None and not 0 <= args.zone <= 99:
            parser.error("zone must be in 0..99")
    elif args.channel is not None or args.zone is not None:
        parser.error("only select accepts a channel or zone")
    try:
        radio = Radio.load(args.config, args.radio)
        port = args.port if args.port is not None else radio.port
        if port is None or not 1 <= port <= 65535:
            parser.error("Configure port or supply --port")
        if args.command == "watch":
            return watch(port, args.radio, radio.model, args.json)
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=25)) as conn:
            suffix = "?trace=true" if args.trace else ""
            if args.command in CONTROLS:
                data = {}
                if args.command == "select":
                    data["channel"] = args.channel
                    if args.zone is not None:
                        data["zone"] = args.zone
                conn.request("POST", "/api/v1/control/" + args.command + suffix,
                             body=json.dumps(data), headers={"X-Tait-Radio": args.radio,
                                                            "Content-Type": "application/json"})
            elif args.command in QUERIES:
                conn.request("POST", "/api/v1/query/" + args.command + suffix,
                             headers={"X-Tait-Radio": args.radio})
            else:
                route = "queries" if args.command == "capabilities" else "display"
                conn.request("GET", "/api/v1/" + route)
            with conn.getresponse() as response:
                body = json.load(response)
                if response.status != 200:
                    print(f"HTTP {response.status}: {json.dumps(body)}", file=sys.stderr)
                    if args.command == "display" and body.get("detail", "").startswith("CCDI 003:"):
                        print("Radio rejected the display parameter. Check radio-side XON/XOFF "
                              "(should be off). Use watch for passive channel and RX status.",
                              file=sys.stderr)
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
