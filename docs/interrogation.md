# Read-only radio interrogation

The daemon owns the serial port. Each accepted query POST sends a fixed
CCDI command. [Channel control](control.md) has separate endpoints and
requires an additional opt-in. Automatic RSSI sampling requires a configured
interval on a live radio. SSE subscriptions and GET requests use cached
state and event history.

## Follow channel and receiver activity

Run this directly from the checkout against a running daemon. No service
restart or query permission is needed.

```bash
cd ~/tait
.venv/bin/python -m taitd.ctl radio3 watch
```

The initial snapshot and subsequent events update one terminal line.
Piping the output gives one line per event. Add `--json` for full events.
Press Ctrl+C to exit. If the daemon itself restarts, run the command again.

```text
radio3 | serial | connected | scanning | zone 2 | group 0 | RX idle
radio3 | serial | connected | captured | zone 2 | channel 354 | RX busy
```

These are the last reported values. Channel and carrier change independently.
A busy receiver with no channel report stays on `channel unknown`.
Menu text, icons and other LCD details require a successful display query.

## First trial on Starbase

Use radio3, the TM8200. Confirm the selected port is in **CCDI command
mode**. A transparent modem can send serial input over the air. Tait also
specifies that software handshaking must be off for display queries. The
existing progress reports are good evidence for the receive path. They
cannot establish whether the computer-to-radio data line is connected.

From the checkout, run the tests and update the installed
modules. No additional dependencies or changes to the uploader are needed.

```bash
cd ~/tait
.venv/bin/python -m unittest discover -s tests -v
sudo install -m 0644 taitd/*.py /opt/tait/taitd/
sudoedit /etc/tait/radios.toml
```

In the existing `[radio3]` section add or change this key **once**:

```toml
allow_queries = true
```

The default is false. Retain the other fields. To validate the file
and start the trial:

```bash
cd /opt/tait
.venv/bin/python -c 'from pathlib import Path; from taitd.reader import Radio; print(Radio.load(Path("/etc/tait/radios.toml"), "radio3"))'
sudo systemctl restart tait@radio3
.venv/bin/python -m taitd.ctl radio3 capabilities
.venv/bin/python -m taitd.ctl radio3 model --trace
```

Wait for `connected` and `enabled` before the model query. Only radio3
restarts. Its metadata client reconnects automatically. A snapshot may be
empty until a channel report arrives. Confirm the returned model before
trying the display.

```bash
cd /opt/tait
.venv/bin/python -m taitd.ctl radio3 display --trace
.venv/bin/python -m taitd.ctl radio3 cached-display --json
.venv/bin/python -m taitd.ctl radio3 versions
.venv/bin/python -m taitd.ctl radio3 channel
```

The CLI groups LCD text by Y coordinate, sorting each row by X. Icons
appear as hexadecimal IDs. JSON includes the coordinates, font and icon ID.
Only a complete successful LCD reply
replaces the cache. The previous successful result carries its own
`read_at` timestamp. USB disconnect clears the cache and observations.
An empty successful response is possible. The display query reports
refresh objects, so it cannot guarantee an exact visual replica.

To disable, set both `allow_control` and `allow_queries` to false and restart that instance.
Replay never writes to a serial device, regardless of configuration.

## TM8100 signal strength diagnostics

Use a live TM8100 in CCDI command mode with `allow_queries = true`.
Control permission is unnecessary. Start on a fixed channel with regular
traffic. The console and metadata clients can stay connected throughout.

```bash
cd /opt/tait
.venv/bin/python -m taitd.ctl radio1 model --trace
.venv/bin/python -m taitd.ctl radio1 rssi --trace
.venv/bin/python -m taitd.ctl radio1 rssi-raw --trace
.venv/bin/python -m taitd.ctl radio1 temperature --trace
```

Tait MMA-00038-02 (pp. 30 and 40) lists RSSI from v2.09 and PA temperature
from v2.10 on TM8100. For a TM8200 bench trial, set `cctm = "enabled"`
inside the existing radio capabilities table, keep `allow_queries = true`,
and restart that radio's daemon. The same CLI commands work with its radio
ID. TM8200 support requires hardware verification. The daemon checks
the reply checksum and matches the three-digit command in the `j` frame.
The `raw` RSSI integer is in tenths of a dB. `rssi_db` divides it by ten
without assuming a dBm reference or a particular averaging window.
Temperature returns an ordered `values` array. The manual describes degrees
Celsius and ADC millivolts. The daemon waits up to 400 ms for a second
value and leaves the readings unlabelled because the frame has no unit tag.

Once the raw query succeeds, sample it for about ten seconds with

```bash
.venv/bin/python -m taitd.ctl radio1 rssi-watch --interval 250 --count 40
```

The CLI issues one request at a time, including while idle. The target
period is 250 ms by default (range 250–60000 ms). A slow reply reduces
the sample rate. An error stops the watch. Omit `--count` to sample until
Ctrl+C. Each line shows local time, last known receiver state, scaled
level, integer result and HTTP round-trip time including queueing.
An unknown busy state means no receiver report has arrived. Samples
during scanning cannot establish which channel was measured.

Use `--json` for one JSON object per line with UTC `read_at` and nullable
`busy`. Add `--trace` to include matching frames. CLI samples are displayed in the terminal. The activity archive uses
samples from the daemon’s automatic sampler.
Serial captures include the replies.

## HTTP and CLI

The CLI uses loopback directly and defaults to /etc/tait/radios.toml.
Use `--config` and `--port` for a bench daemon. The API remains local
and unauthenticated. Every local account can issue enabled queries and
read cached screen contents. Keep the listener private. The required
target header guards against a wrong port and simple browser form posts.
It is not a credential.

| CLI operation | Method and path under /api/v1 | Result |
|---|---|---|
| capabilities | GET /queries | Policy, connection, queue depth and observations |
| watch | GET /events?types=channel.*,radio.*,receiver.* | Passive snapshot and updates |
| model | POST /query/model | Type, model family, tier and CCDI protocol version |
| versions | POST /query/versions | Software version and numbered component records |
| serial | POST /query/serial | Serial number as a string |
| channel | POST /query/channel | First matching channel observation |
| display | POST /query/display | Refresh the TM8200 screen cache |
| rssi | POST /query/rssi | TM8100 averaged RSSI (063) |
| rssi-raw | POST /query/rssi-raw | TM8100 instantaneous RSSI (064) |
| temperature | POST /query/temperature | TM8100 PA temperature results (047) |
| cached-display | GET /display | Last successful screen refresh or null |

```bash
curl --noproxy '*' -sS -X POST -H 'X-Tait-Radio: radio3' \
    'http://127.0.0.1:8213/api/v1/query/model?trace=true' | jq
```

Tracing returns the attempted request and up to 79 matching reply frames
without their delimiters. It omits unrelated traffic. The raw capture still
contains received bytes, including query responses. Treat traces, serial
numbers, screen contents and capture files as private.

### Interpretation and diagnostics

- A TM8200 running CCDI 03.06 answered the model and version requests.
  After `f03052A0`, it reported `p0921002065364` (zone 2, selected channel
  653). The display request `q0270C6` still returned `e03003A5` while
  parked. This is transaction error 03 (parameter). It does not establish
  a licensing requirement. The daemon reports HTTP 502, leaves display
  support unknown and preserves the reported channel. Tait documents the
  request on page 47 and requires radio-side XON/XOFF off on page 49.
- Use `watch` independently of LCD support. To block LCD requests on one
  unit, add `display = "disabled"` inside its existing `capabilities`
  table and restart that instance. This is optional. The daemon never
  requests the display automatically.
- The capabilities endpoint does not probe hardware. Successful queries
  confirm support in this session. Type 0 error 01 is recorded as
  unsupported. Timeouts do not establish licensing or hardware support.
  Explicitly disabled or unsupported channel/display capabilities block
  their corresponding queries. Display queries require a configured TM8200.
- The same PTYPE 21 packet can arrive spontaneously during a channel query.
  The result is marked as an observation. It also updates normal monitoring.
  A TM8110 short selection (for example `p04210960`) is decoded as channel
  9 in both queries and monitoring. Check the physical display when testing
  this interpretation on a new radio. A short scan marker has no group ID.
- Firmware records 00 through 03 are collected until all arrive or there
  is a 400 ms pause between records. Check the missing list on older firmware.
- A maximum of four requests can be active or waiting per radio. Commands
  are serialised with a four-second response timeout and a half-second
  pause after errors. There is no wire transaction ID. A very late identical
  reply could still match a later query. Wait before repeating a timeout.
  Disconnect cancels the active transaction and invalidates queued requests.
- HTTP 403 means policy or header mismatch, 409 replay, 422 unsupported
  command, 429 full queue, 502 radio or framing error, 503 disconnected,
  and 504 no complete matching reply. A timeout includes received byte
  count, which can include unsolicited traffic. Check the health rejection
  counter and the configured radio port before retrying.

Protocol reference: [Tait MMA-00038-02, April 2007](https://manuals.repeater-builder.com/2007/TM8000/TM8000%20CCDI%20Protocol%20Manual/TM8000%20CCDI%20Protocol%20Manual%20MMA-00038-02.pdf),
sections 1.8–1.10, especially pages 25, 30, 43 and 47–50.

## Testing TM8110 one-digit readback

The panel installer only copies the web interface. On an existing installation
with the control API, deploy the decoder separately from the tested checkout.

```bash
sudo install -m 0644 taitd/*.py /opt/tait/taitd/
sudo systemctl restart tait@radio4
```

Restart other radios individually when ready to load the updated modules.
Restart a running panel after editing its TOML permissions.
Before trying a retune, manually select two different programmed channels
and run `python -m taitd.ctl radio4 channel --trace` for each. Verify the
reported numbers against the front panel. The observed frame
`p04210960` is interpreted as channel 9. If the number stays fixed or the
radio is actually scanning, keep the traces for investigation. A channel
query timeout alone cannot identify a licence restriction.

## Automatic Tait RSSI sampling

Set these top-level keys inside the radio's TOML section. Both default to
zero, which disables polling for that receiver state. Nonzero periods
are in milliseconds and range from 250 to 60000. Set
`allow_queries = true`. On TM8200, include `cctm = "enabled"` in the
radio's existing capabilities table.

| Radio | `rssi_idle_ms` | `rssi_busy_ms` |
|---|---:|---:|
| radio1, fixed channel | 10000 | 500 |
| radio2 and radio4, simplex scan | 0 | 500 |
| radio3, TM8200 scan | 1000 | 250 |

Restart each configured daemon and the panel after editing the file.
Polling runs only on live radios. It uses command 064 and yields when
the serial arbiter has other work. If a busy probe times out, sampling
resumes on the next reception or channel change. The console meter's
tooltip shows the median of up to 30 idle samples on a fixed channel.
The rolling median resets on channel changes or disconnect.

The console archives sampled receptions in SQLite under its state
directory. Each row has the time, channel when known, minimum, maximum,
mean and sample count. A channel change or disconnection marks a partial
reception. Channel utilisation means weight complete receptions by
sample count. Tait values use dB. Simoco values use dBm.
