# Tait

The existing feed uses `taitgrab`, `grabserial3.py` and `cddi_channel.php`.
The experimental `taitd` reader runs separately. Start with offline replay.
It requires Python 3.11+ and runs from this checkout.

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
python3 -m unittest discover -s tests -v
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
over 4096 bytes until CR or LF. It ignores unknown modes and ambiguous
short TM8100 channel numbers. For a short scan marker the group is unknown.
Other binary traffic is opaque. There is no SDM decoder, API or command
sender in this milestone.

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
