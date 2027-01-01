"""Push the panel's live radio connection health to Uptime Kuma."""

import argparse
import http.client
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

MAX_BYTES = 65536
TIMEOUT = 5


def read_json(response):
    body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("Oversized response")
    return json.loads(body)


def panel_status(port):
    """Fail closed on an unavailable or inconsistent panel response."""
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)) as conn:
            conn.request("GET", "/health")
            with conn.getresponse() as response:
                status = response.status
                if status not in (200, 503):
                    raise ValueError("Unexpected panel status")
                result = read_json(response)

        radios = result["radios"]
        if not isinstance(radios, list) or not radios:
            raise ValueError("No configured radios")
        if any(not isinstance(radio["radio"], str) or not radio["radio"]
               or type(radio["connected"]) is not bool for radio in radios):
            raise ValueError("Invalid radio state")
        ids = [radio["radio"] for radio in radios]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate radio ID")

        offline = [radio["radio"] for radio in radios if not radio["connected"]]
        total = len(radios)
        connected = total - len(offline)
        if (result["connected"] != connected or result["total"] != total
                or result["status"] != ("degraded" if offline else "ok")
                or status != (503 if offline else 200)):
            raise ValueError("Inconsistent panel health")

        message = f"{connected}/{total} radios connected"
        if offline:
            return "down", message + "; offline: " + ", ".join(offline)
        return "up", message
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return "down", "Radio panel unavailable or invalid health response"


def push_status(url, status, message):
    """Use the generated push URL without logging it or following redirects."""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.fragment or "/api/push/" not in parts.path
            or parts.path.endswith("/")):
        raise ValueError("Invalid Kuma push URL")
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in ("status", "msg", "ping")]
    query.extend([("status", status), ("msg", message), ("ping", "")])
    target = parts.path + "?" + urlencode(query)
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    with closing(connection(parts.hostname, parts.port, timeout=TIMEOUT)) as conn:
        conn.request("GET", target)
        with conn.getresponse() as response:
            if response.status != 200 or read_json(response).get("ok") is not True:
                raise ValueError("Kuma rejected push")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8210, help="Local panel port")
    parser.add_argument("--url-file", type=Path, default=Path(
        os.environ.get("CREDENTIALS_DIRECTORY", "/etc/tait")) / "kuma-radio-health.url")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Invalid panel port")
    try:
        url = args.url_file.read_text().strip()
        status, message = panel_status(args.port)
        push_status(url, status, message)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        # Exceptions from HTTP libraries can include the secret push URL.
        print("Unable to send radio health to Kuma; check credential and connectivity",
              file=sys.stderr)
        return 1
    print(f"{status}: {message}")
    # A delivered down report is a successful execution of the push task.
    return 0


if __name__ == "__main__":
    sys.exit(main())
