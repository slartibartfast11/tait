"""Decode TM8000 GPS and ANI bursts into position and unit reports."""

import re

START = re.compile(rb"[\x80-\x8f]")


def coordinate(digits, limit):
    degrees, minutes = int(digits[:-5]), int(digits[-5:])
    if minutes >= 60000 or degrees > limit or (degrees == limit and minutes):
        raise ValueError("Invalid coordinate")
    return degrees + minutes / 60000


def decode(data):
    """Return an event and its fields, or None for malformed records."""
    size = len(data)
    if not size or not 0x80 <= data[0] <= 0x8f:
        return None
    fields = dict(status=data[0] & 15, length=size,
                  unit_id=data[1:3].hex().upper() if size >= 3 else None)
    if data[0] >= 0x82:
        return ("ani.report", fields) if size <= 4 else None
    if size > 17:
        return None
    if size >= 6:
        clock = bytes(b & 0x7f for b in data[3:6]).hex()
        if not clock.isdigit() or clock[:2] >= "24" or clock[2:4] >= "60" or clock[4:] >= "60":
            return None
        fields["time_utc"] = f"{clock[:2]}:{clock[2:4]}:{clock[4:]}"
    if size >= 7:
        flags = data[6]
        fields.update(flags=flags, north_south="S" if flags & 0x10 else "N",
                      east_west="W" if flags & 0x08 else "E")
    if size < 17:
        return "position.partial", fields

    # pos.php indexes hex nibbles. Strip the marker in each minutes
    # tens digit separately from the degree and hemisphere flags.
    h = data.hex()
    lat = str(flags & 7) + h[14] + str(data[7] & 7) + h[16:20]
    lon = f"{data[10] & 0x1f:02x}" + h[22] + str(data[11] & 7) + h[24:28]
    day = f"{data[14] & 0x3f:02x}"
    try:
        if not 1 <= int(day) <= 31:
            return None
        fields.update(day=int(day),
                      latitude=coordinate(lat, 90) * (-1 if flags & 0x10 else 1),
                      longitude=coordinate(lon, 180) * (-1 if flags & 0x08 else 1),
                      speed_kmh=round(int(h[30:34]) * 0.1852, 1))
    except ValueError:
        return None
    return "position.report", fields
