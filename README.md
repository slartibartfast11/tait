# Tait

The existing feed uses `taitgrab`, `grabserial3.py` and `cddi_channel.php`.
The experimental `taitd` reader runs separately. Start with offline replay.
It requires Python 3.11+ and runs from this checkout.

## Web control head

The [radio console](docs/panel.md) shows the configured radios, RX state
and recent channel activity in Perth time. Run `python -m taitd.panel`
on an installed host, then open [the local panel](http://127.0.0.1:8210/).
The guide covers SSH access and optional systemd installation.

## Optional radio queries

Run `python -m taitd.ctl radio3 watch` to follow channel and receiver
reports from the installed daemon. This works with queries disabled.
The [optional CCDI queries](docs/interrogation.md) require per-radio
opt-in. The TM8200 display query is experimental. One unit running
CCDI 03.06 rejected the documented request.

## Optional channel control

The [channel control guide](docs/control.md) covers `select`, `hold` and
scan `resume`. All three require separate per-radio opt-in.
The daemon reads back the channel after a change. The LCD is optional.

## Permanent installation

Follow the [Starbase deployment guide](docs/deployment.md) to install
the systemd units, update the legacy launcher and hand over one radio at
a time. The units record private binary files daily, retaining 14 Perth
calendar dates per radio by default. Existing foreground capture and
offline replay commands keep their original behaviour.

## Broadcastify metadata

The [metadata client and cutover guide](docs/metadata.md) covers offline
testing, a radio3 trial and rollback. It keeps the existing shared-memory
filenames and uploader. With a radio3 service running, try:

```sh
.venv/bin/python -m taitd.metadata radio3 --config config/radios.example.toml --debug --once
```

## Read-only HTTP service

See [HTTP API and systemd setup](docs/service.md) for offline API replay,
per-radio configuration and live bench operation. The service requires
the dependencies below. The standalone replay CLI still uses only Python.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m taitd.server radio3 --config config/radios.example.toml --replay tests/fixtures/high.txt
```

In another terminal, run
`curl -sS 'http://127.0.0.1:8213/api/v1/events/recent?types=channel.*' | jq`.

## Check against a running feed without touching its serial ports

Copy each active log once so both decoders see identical input. Run from
the repository root on the capture host. Keep captures local because they
can contain identifiers and positions.

```sh
(
    set -eu
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    for id in radio2 radio3; do
        case "$id" in
            radio2) name="VHF Mid" ;;
            radio3) name="VHF Hi" ;;
        esac
        cp "/tmp/$id.log" "$work/input"
        php cddi_channel.php "$name" --debug < "$work/input" > "$work/debug"
        sed 's/^DEBUG: //' "$work/debug" > "$work/legacy"
        python3 -m taitd "$id" --config config/radios.example.toml \
            --replay "$work/input" --metadata > "$work/new"
        echo "$id label counts"
        wc -l "$work/legacy" "$work/new"
        test -s "$work/legacy"
        diff -u "$work/legacy" "$work/new"
    done
)
```

Expect nonzero matching counts and no diff. The check stops at the first
mismatch. Review malformed frames, model settings and short TM8100 reports
before changing any running service. Replay never opens a serial device.

## Try the synthetic fixtures

Midband activity is sparse. Use `mid-scan.txt` for repeatable TM8100 scan
coverage. It models two captures, repeated carrier activity during one
capture, and both orders of carrier and channel reports. The timing and
ordering are hypothetical. A live TM8100 capture is an optional follow-up.

```sh
python3 -m taitd radio3 --config config/radios.example.toml --replay tests/fixtures/high.txt
python3 -m taitd radio2 --config config/radios.example.toml --replay tests/fixtures/mid.txt --metadata
python3 -m taitd radio2 --config config/radios.example.toml --replay tests/fixtures/mid-scan.txt
python3 -m unittest discover -s tests -p test_reader.py -v
```

The synthetic `uhf.txt` fixture models radio4 reporting only carrier activity.
A busy or idle report does not identify the active channel. With no channel
reports, JSON carries `"channel": null` and `--metadata` produces no labels.
If a channel was reported earlier, the snapshot retains that last observation.
Do not attribute a new transmission to it on the evidence of a busy event
alone. The reader does not infer licensing from missing reports.

Normal output is one JSON object per state transition. Receiver busy/idle
and channel state are independent last observations. Unknown values are null.
The channel modes are selected, scanning, captured, temporary and invalid.
A captured channel becoming manually selected is a new event even if the
channel number stays the same. `--metadata` emits only changed PHP-style
labels to stdout. No shared-memory files or uploaders are touched.

The decoder checks ASCII progress length and checksum, accepts PTYPE 21
for the configured model and 05/06 for carrier state, and discards records
over 4096 bytes until CR or LF. TM8100 single-digit selections are decoded
even when omitted by the legacy PHP script. It ignores other ambiguous
short TM8100 channel numbers. For a short scan marker the group is unknown.
Other binary traffic stays opaque in the standalone reader.

## Live bench test on Linux

Install pySerial with `python3 -m pip install -r requirements.txt` in a
virtual environment, or use Debian's python3-serial with system Python.
The tests use PHP CLI for comparison and pySerial for a Linux pseudo-terminal
test. Missing optional components cause those tests to skip.

Copy `config/radios.example.toml` to `config/radios.toml` and check the
physical USB mapping. Each pattern must match exactly one character device.

**Use a free port only.** The legacy logger does not participate in pySerial's
advisory lock. Concurrent readers can steal each other's bytes. The reader
sends no commands and assumes the radio already emits progress reports.
Opening a serial port can still change modem control lines.

```sh
python3 -m taitd radio3 --config config/radios.toml --live --capture radio3.bin
```

Ctrl-C stops the reader. A serial disconnect exits with an error.
Capture is optional, refuses existing files and records the exact byte stream
without timestamps or rotation. Use a new path in a private directory and
monitor free space. Replay accepts this format and existing timestamped logs.

## Passive GPS and ANI in taitd.server

With `position = "enabled"` in the radio capabilities (as in the radio1
example), live and replay feeds decode raw CR-terminated bursts using
the masks and field order from pos.php. No queries or control are needed.

```sh
curl -sS 'http://127.0.0.1:8211/api/v1/events/recent?types=position.*,ani.*' | jq
```

The same filters work on the SSE stream. Each event includes the current
channel state. A `position.report` carries a nested `position` with a
four-character unit ID, status, signed decimal degrees, speed in km/h,
UTC clock and reported day of month. The daemon never infers a month or
year. Health's `last_position_at` records processing time, including on replay.
Short GPS bursts produce `position.partial` with available metadata only.
Short 0x82–0x8F bursts produce `ani.report` with nested `ani`.
Neither advances position health. Invalid full BCD values are rejected.
Keep event access private. Unfiltered history and streams on enabled
radios now include location and unit data.
