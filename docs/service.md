# One monitoring service per radio

This version exposes receiver and channel reports on IPv4 loopback. Keep
the existing production readers and updater running for the offline trial.
The service does not write Broadcastify metadata or decode positions.

## Offline trial on the capture host

Run from the checkout after installing the [README dependencies](../README.md).
On Debian, install python3-venv if needed. Snapshot a log in a private directory
so the input stays stable. No serial port is opened in replay mode.

```sh
(
    set -eu
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    cp /tmp/radio3.log "$work/input"
    .venv/bin/python -m taitd.server radio3 --config config/radios.example.toml --replay "$work/input"
)
```

In a second terminal:

```sh
api=http://127.0.0.1:8213/api/v1
curl -sS "$api/info" | jq
curl -sS "$api/health" | jq
curl -sS "$api/status" | jq
curl -sS "$api/events/recent?types=channel.*&limit=10" | jq
curl -N "$api/events?types=channel.*,radio.*"
```

Replay reads once at full speed, then stays online with phase `complete`
and `connected: false`. The timestamps are UTC processing times. The
original recording times are not used. After EOF a new SSE client receives
a snapshot and heartbeats. Use the recent endpoint for earlier events.
Ctrl-C stops the client or server in its respective terminal.

## Configuration

Use one process and one worker per radio. Choose ports in the TOML file
or override with `--port`. The service requires an explicit source.

| Section | Name | Model | Port | Typical observation |
|---|---|---|---|---|
| radio1 | 6AR | TM8100 | 8211 | Fixed channel, position traffic, possibly no progress events |
| radio2 | VHF Mid | TM8100 | 8212 | Infrequent scanning activity and manual changes |
| radio3 | VHF Hi | TM8200 | 8213 | Zone, group, captures and carrier changes |
| radio4 | UHF | TM8100 | 8214 | Carrier changes with unknown channel |

The optional capabilities table describes the operator's knowledge of
the radio. Allowed values are `enabled`, `disabled`, `unsupported` and
`unknown` (default). These declarations neither enable hardware features
nor suppress observations. A quiet log alone cannot establish a licence
restriction. Radio1's position capability describes the input only.

## API contract

The monitoring routes below use GET under `/api/v1`. Local users can read
the unauthenticated API. Keep it on loopback. The optional
[query endpoints](interrogation.md) and separately enabled
[channel controls](control.md) send serial requests on explicit POSTs.

| Path | Result |
|---|---|
| /info | Configured identity, model, source and capability declarations |
| /status | Current snapshot including event ID, connection, channel and busy state |
| /channel | Radio ID and last channel observation, possibly null |
| /health | Connection and input counters, timestamps and last error |
| /events/recent | JSON array, oldest first, last 20 matches by default, limit 1–512 |
| /events | Server-Sent Events, one JSON snapshot per transition |

A healthy serial service returns HTTP 200 even when the radio is quiet.
HTTP 503 signals startup or disconnection. A missing device is retried
every three seconds. Each re-open resolves the USB pattern again.
Disconnect clears the channel, busy state and any incomplete frame.
Health counters and timestamps cover the process lifetime. The last byte
and valid progress frame times are independent. The receiver/channel
timestamps track transitions. Position time remains null until decoding
is added. Single-file capture stops input on write failure. Daily mode keeps
serving events and reports storage issues under `capture`.

Both event routes support comma-separated `types` such as
`channel.captured,receiver.busy` or `channel.*,radio.*`. Subscribe to
`radio.*` to receive disconnects as well as the chosen traffic.
Channel and busy values are independent. A receiver event alone cannot
confirm a channel, even if the snapshot still contains an earlier channel.

SSE starts with `radio.snapshot`. Save the opaque ID of the last processed
event and send it in the `Last-Event-ID` header to resume. The service
holds 512 events shared by all clients. A missed window, invalid ID or
process restart yields `radio.reset` with current state. Replace cached
state on snapshots and resets, which bypass filters. Idle streams send
a comment every 15 seconds. The buffer is transient and slow clients
cannot block serial acquisition.

## Live bench and systemd

Only use a free serial port. The legacy reader does not take the advisory
lock. Starting both on one device can split traffic. Verify the resolved
device, its dialout permissions and ownership with `fuser` before use.
Opening a port can change modem control lines. No CCDI commands are sent automatically.

For a manual bench run replace `--replay FILE` with `--live`. Add
`--capture /private/path/new.bin` to retain exact serial bytes. This mode
refuses existing files and has no rotation. For daily retention use
`--capture-dir /private/radio3` with an existing 0700 directory instead.
The supplied systemd template enables daily capture. See the
[deployment guide](deployment.md) before migrating production radios.

For a fresh dedicated installation, copy the application from this checkout
and create its virtual environment at the final path. Review the example
before enabling an instance. Preserve any existing site configuration.

```sh
sudo install -d /opt/tait /etc/tait
sudo cp -r taitd /opt/tait/
sudo python3 -m venv /opt/tait/.venv
sudo /opt/tait/.venv/bin/python -m pip install -r requirements.txt
sudo cp -n config/radios.example.toml /etc/tait/radios.toml
sudoedit /etc/tait/radios.toml
sudo install -m 0644 systemd/tait@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

For example, **only when radio4 is free**:

```sh
sudo systemctl start tait@radio4
systemctl status tait@radio4
journalctl -u tait@radio4 -n 25
curl -sS http://127.0.0.1:8214/api/v1/health | jq
sudo systemctl stop tait@radio4
```

The template uses a dynamic user with the dialout supplementary group.
Starting a unit does not enable it at boot. See the [metadata client guide](metadata.md) for a one-radio cutover.
