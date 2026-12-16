"""Conservative temporal attribution; never changes native observations."""
from bisect import bisect_left
from collections import defaultdict


def overlap(a, b):
    return max(0., min(a["end"], b["end"]) - max(a["start"], b["start"]))


def correlate(target, bursts, sources, channel_map, tolerance=1.0):
    """Return a parallel list of optional inferences for target busy intervals.

    Sources map receiver IDs to chronological, non-overlapping busy intervals.
    Same-start or substantially contained bursts can match. A competing
    overlapping channel (even if not linked) prevents attribution.
    """
    indexed = {}
    linked = {e.link_radio for e in channel_map.entries.values() if e.radio == target and e.link_radio}
    for key in sorted(linked & sources.keys()):
        rows = sorted(sources[key], key=lambda r: r["start"])
        indexed[key] = ([r["end"] for r in rows], rows)
    result = []
    for burst in bursts:
        duration = burst["end"] - burst["start"]
        if burst.get("channel") is not None or duration <= 0:
            result.append(None)
            continue
        candidates = []
        observed = set()
        for key, (ends, rows) in indexed.items():
            i = bisect_left(ends, burst["start"])
            while i < len(rows) and rows[i]["start"] < burst["end"]:
                source = rows[i]
                i += 1
                seconds = overlap(burst, source)
                if seconds <= 0:
                    continue
                channel = source.get("channel")
                if channel is None:
                    observed.add((key, None, None))
                    continue
                number, zone = channel["number"], channel.get("zone")
                observed.add((key, zone, number))
                entries = channel_map.linked(target, key, number, zone)
                src_entry = channel_map.lookup(key, number, zone)
                if len(entries) != 1:
                    continue
                entry = entries[0]
                if src_entry and src_entry.official != entry.official:
                    continue
                if (seconds >= .8 * duration or
                        (abs(burst["start"] - source["start"]) <= tolerance and
                         seconds >= .5 * duration)):
                    candidates.append((entry, key, source, seconds))
        identities = {(e.zone, e.local) for e, _, _, _ in candidates}
        if len(observed) != 1 or len(identities) != 1:
            result.append(None)
            continue
        entry, key, source, seconds = max(candidates, key=lambda c: c[3])
        result.append({"number": entry.local, "zone": entry.zone, "inferred": True,
                       "official": entry.official, "source_radio": key,
                       "source_channel": source["channel"],
                       "source_start": source["start"], "source_end": source["end"],
                       "overlap_seconds": seconds,
                       "confidence": "high" if seconds >= .8 * duration and
                       abs(burst["start"] - source["start"]) <= tolerance else "probable"})
    return result


def report(target, bursts, sources, channel_map):
    matches = correlate(target, bursts, sources, channel_map)
    totals = defaultdict(lambda: {"matched_bursts": 0, "target_seconds": 0.,
                                  "overlap_seconds": 0., "source_seconds": 0.,
                                  "source_only_seconds": 0., "target_only_seconds": 0.})
    seen = set()
    for b, m in zip(bursts, matches):
        if m is None:
            continue
        row = totals[m["official"]]
        duration = b["end"] - b["start"]
        seconds = m["overlap_seconds"]
        row["matched_bursts"] += 1
        row["target_seconds"] += duration
        row["overlap_seconds"] += seconds
        row["target_only_seconds"] += duration - seconds
        source_id = (m["source_radio"], m["source_start"], m["source_end"])
        if source_id not in seen:
            seen.add(source_id)
            row["source_seconds"] += m["source_end"] - m["source_start"]
    for row in totals.values():
        row["source_only_seconds"] = max(0., row["source_seconds"] - row["overlap_seconds"])
        row["combined_seconds"] = row["source_seconds"] + row["target_only_seconds"]
    return {"channels": dict(totals), "matched_bursts": sum(m is not None for m in matches),
            "unattributed_bursts": sum(m is None and b.get("channel") is None
                                       for b, m in zip(bursts, matches)),
            "matches": [{"start": b["start"], "end": b["end"], "channel": m}
                        for b, m in zip(bursts, matches) if m is not None]}
