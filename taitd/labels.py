"""Legacy Broadcastify status text shared by replay and the HTTP client."""

from .ccdi import Channel


def label(name: str, channel: Channel) -> str:
    if channel.channel is None:
        return f"{name}- ({channel.mode})"
    return f"{name}- Ch: {channel.channel}"
