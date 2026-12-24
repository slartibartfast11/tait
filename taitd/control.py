"""Explicit channel changes with a fresh observation on each side of the write."""

import asyncio
from dataclasses import asdict
from time import monotonic

from .ccdi import Channel, encode_frame
from .queries import QueryError


def goto_frame(selector, zone=None):
    """Tait MMA-00038-02 section 1.9.4. Preserve zero and fixed zoned widths."""
    if type(selector) is not int or not 0 <= selector <= 9999:
        raise QueryError(422, "Expected channel number 0..9999")
    if zone is None:
        return encode_frame("g", str(selector))
    if type(zone) is not int or not 0 <= zone <= 99:
        raise QueryError(422, "Expected zone 0..99")
    return encode_frame("g", f"{zone:02d}{selector:04d}")


async def ready(q, port):
    delay = q.next_write - monotonic()
    if delay > 0:
        await asyncio.sleep(delay)
    if q.port is not port:
        raise QueryError(503, "Radio connection changed during control")


async def control(monitor, action, args, trace=False):
    q = monitor.queries
    radio = q.radio
    if monitor.source != "serial":
        raise QueryError(409, "Control unavailable in replay")
    if not (radio.allow_control and radio.allow_queries and q.available("channel")):
        raise QueryError(403, "Control or channel verification disabled")
    if action not in ("select", "hold", "resume"):
        raise QueryError(404, "Unknown control")
    scans = radio.scan_targets or ([radio.scan_target] if radio.scan_target else [])
    scan = scans[0] if scans else None
    if action == "select":
        if set(args) not in ({"channel"}, {"channel", "zone"}):
            raise QueryError(422, "Expected channel and optional zone")
        if "zone" in args and (radio.model != "TM8200" or args["zone"] is None):
            raise QueryError(422, "Only TM8200 accepts a numeric zone")
        packet = goto_frame(args["channel"], args.get("zone"))
    elif action == "resume":
        if args:
            if set(args) != {"target"} or not isinstance(args["target"], str):
                raise QueryError(422, "Expected a scan target name")
            scan = next((entry for entry in scans if entry.get("name") == args["target"]), None)
            if scan is None:
                raise QueryError(422, "Unknown scan target")
        if not scan:
            raise QueryError(409, "Configure scan_target before resuming")
        packet = goto_frame(scan["selector"], scan.get("zone"))
    else:
        if args:
            raise QueryError(422, "Unexpected control arguments")
        capture = monitor.state.channel
        if capture is None or capture.mode != "captured" or capture.channel is None:
            raise QueryError(409, "No current scan capture to hold")
        packet = goto_frame(capture.channel, capture.zone)

    # Never queue a retune behind another operation that could change the target.
    if q.depth:
        raise QueryError(409, "Another radio operation is in progress")
    history = []
    changed = False
    try:
        async with q.session() as port:
            before = await q.transaction(port, "channel", False, history=history)
            current = before["channel"]
            if not current or current["mode"] not in ("selected", "scanning", "captured"):
                raise QueryError(409, "Cannot verify current channel state")
            zone = args.get("zone", current["zone"])
            # An explicit selector in the matching zone is the same radio
            # entry as Scan. Never infer a mapping from a numeric ID alone.
            if action == "select":
                scan = next((entry for entry in scans if
                             args["channel"] == entry["selector"] and zone == entry.get("zone")), None)
            if action == "resume" or (action == "select" and scan is not None):
                target = Channel("scanning", scan.get("zone"), group=scan.get("group"))
            elif action == "hold":
                if current != asdict(capture):
                    raise QueryError(409, "Scan capture changed before hold")
                target = Channel("selected", capture.zone, capture.channel)
            else:
                target = Channel("selected", zone, args["channel"])

            await ready(q, port)
            if monitor.state.channel != Channel(**current):
                raise QueryError(409, "Radio changed during preflight")
            mode_only = target.mode == "scanning" and radio.model == "TM8100"

            def matches(channel):
                # Short TM8100 scan reports cannot identify the programmed group.
                if mode_only:
                    return channel is not None and channel["mode"] == "scanning"
                return channel == asdict(target)

            observed = current
            shared_readback = target.mode == "scanning" and sum(
                entry.get("zone") == target.zone and entry.get("group") == target.group
                for entry in scans
            ) > 1
            if shared_readback or not matches(current):
                changed = True
                await q.transaction(port, "channel", False, history=history, change=packet)
                await ready(q, port)
                after = await q.transaction(port, "channel", False, history=history)
                observed = after["channel"]
                if not matches(observed) or monitor.state.channel != Channel(**observed):
                    raise QueryError(409, f"Retune unverified. Expected {asdict(target)}, "
                                          f"observed {observed}. Check current channel.")
            result = {"before": current, "channel": observed, "change_sent": changed,
                      "match": "observed_scan_mode" if mode_only else
                      "observed_scan_group" if shared_readback else "observed_target"}
            if trace:
                result["trace"] = history
            return result
    except QueryError as exc:
        exc.change_attempted = changed
        if trace:
            exc.trace = history
        raise
