"""Local JSON datagrams from the external MDC1200 audio decoder."""

import asyncio
import json
import re


def decode(packet):
    if len(packet) > 1024:
        return None
    try:
        data = json.loads(packet.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("type") != "MDC1200":
        return None
    timestamp = data.get("timestamp")
    if not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{1,12}", timestamp):
        return None
    report = {"protocol": "MDC1200", "decoder_timestamp": int(timestamp)}
    for key in ("unitID", "op", "arg", "ex0", "ex1", "ex2", "ex3"):
        value = data.get(key)
        width = 4 if key == "unitID" else 2
        if (not isinstance(value, str) or len(value) != width
                or not re.fullmatch(r"[0-9a-fA-F]+", value)):
            return None
        report["unit_id" if key == "unitID" else key] = value.upper()
    return report


class Listener(asyncio.DatagramProtocol):
    def __init__(self, monitor):
        self.monitor = monitor

    def datagram_received(self, packet, address):
        report = decode(packet)
        if report is not None:
            self.monitor.publish("ani.report", ani=report)
