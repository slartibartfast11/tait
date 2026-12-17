"""Fetch public stream listener totals outside the radio panel network sandbox."""
import json
import os
import tempfile
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

URL = "https://rog-tech.net/streamstats.json"
CACHE = Path("/run/tait-streamstats-public/streamstats.json")
STREAMS = ("warsug", "dfes", "railway")
MAX_BYTES = 16384
STALE_SECONDS = 600


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate(data, now=None):
    now = time.time() if now is None else now
    if (not isinstance(data, dict) or type(data.get("schema")) is not int
            or data["schema"] != 1 or type(data.get("timestamp")) is not int
            or not 0 < data["timestamp"] <= now + 60
            or not isinstance(data.get("streams"), dict)):
        raise ValueError("Invalid stream statistics envelope")
    streams = {}
    for name in STREAMS:
        item = data["streams"].get(name)
        if item is None:
            continue
        if not isinstance(item, dict) or any(
                type(item.get(k)) is not int or not 0 <= item[k] <= 1000000000
                for k in ("direct", "broadcastify", "total")):
            raise ValueError("Invalid listener count for " + name)
        streams[name] = {k: item[k] for k in ("direct", "broadcastify", "total")}
    if not streams:
        raise ValueError("No recognised stream counts")
    return {"schema": 1, "timestamp": data["timestamp"], "streams": streams}


def read_stats(path=CACHE, now=None):
    now = time.time() if now is None else now
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Oversized stats cache")
        result = validate(json.loads(raw), now)
    except (OSError, ValueError, UnicodeError):
        return {"schema": 1, "timestamp": None, "streams": {}, "status": "unavailable"}
    result["status"] = "stale" if now - result["timestamp"] > STALE_SECONDS else "ok"
    return result


def fetch_stats(path=CACHE):
    request = Request(URL, headers={"Accept": "application/json", "User-Agent": "tait-streamstats/1"})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Oversized stream statistics response")
    data = validate(json.loads(raw))
    # Keep the previous complete snapshot on errors; publish atomically.
    fd, name = tempfile.mkstemp(prefix=".stats-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
            f.write("\n")
            os.fchmod(f.fileno(), 0o644)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    fetch_stats()
