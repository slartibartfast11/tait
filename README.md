# taitd · Tait TM8000 radio console

Monitor and control Tait TM8100 and TM8200 radios over their
CCDI serial interface. The web console shows which
channel a radio is on, when the receiver was busy and which channels
account for the most airtime. Radios that receive GPS or automatic number
identification (ANI) bursts can also show unit reports.

One Python daemon owns each serial port. The console, command-line client
and Broadcastify metadata publisher all use the daemon's local HTTP API.
They can run together, and closing the console leaves capture and feed
updates running.

![Radio console showing a simulated TM8200 scan capture on channel 354 and its channel history](docs/radio-console.png)

## Try it without a radio

Run from the repository root with Python 3.11 or newer. Replaying a fixture
uses only the standard library and never opens a serial port.

```sh
python3 -m taitd radio3 --config config/radios.example.toml --replay tests/fixtures/high.txt
```

Each line is a JSON event. The example starts with a scan in zone 2,
group 12, followed by a capture on channel 238. A capture means the
scanner stopped on a channel. A receiver busy event alone cannot identify
the channel. Some TM8100 configurations report only carrier activity
during a scan.

### Open the console in replay mode

Install the dependencies and start the replay server in one terminal.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m taitd.server radio3 --config config/radios.example.toml --replay tests/fixtures/high.txt
```

In a second terminal, start the console from the same checkout.

```sh
.venv/bin/python -m taitd.panel --config config/radios.example.toml
```

Open [radio3 on the local console](http://127.0.0.1:8210/#radio3).
The server reads the fixture immediately and keeps the final state and
recent events available. Control is disabled for replay. The other three
example radios appear offline unless their daemons are running.
Stop both processes with Ctrl+C before starting services on the same ports.

## Connect a radio

1. Copy [the example configuration](config/radios.example.toml) to
   `config/radios.toml`. Keep one section per radio. Set its name, model,
   device, baud rate and unique HTTP port. Each device pattern must resolve
   to exactly one character device.
2. Check the radio's CCDI settings. Enable **Send status messages** for
   channel and receiver updates where supported. To decode GPS and ANI,
   add `position = "enabled"` inside that radio's `capabilities` table.
3. Stop any other reader on that serial port. Concurrent readers can split
   the incoming data. Leave `allow_queries` and `allow_control` off for
   passive monitoring.

For example, start the VHF Hi daemon and panel in separate terminals.

```sh
.venv/bin/python -m taitd.server radio3 --config config/radios.toml --live
```

```sh
.venv/bin/python -m taitd.panel --config config/radios.toml
```

The panel and daemon each load configuration at startup. **Restart both
after editing a radio's settings.** A quiet radio can be connected with
an unknown channel until its first report.

## Use the radio services

| Task | Guide |
| --- | --- |
| See recent activity, receiver utilisation, last RX and vehicle locations | [Web console and remote access](docs/panel.md) |
| Read status or subscribe to Server-Sent Events | [HTTP API, recording and replay](docs/service.md) |
| Check model, firmware, channel or display support | [CCDI queries](docs/interrogation.md) |
| Select a channel, hold a scan capture or resume scanning | [Channel control and scan targets](docs/control.md) |
| Publish channel labels to a separate feed uploader | [Broadcastify metadata](docs/metadata.md) |
| Install systemd services, rotate captures or migrate a legacy feed | [Deployment and rollback](docs/deployment.md) |

The panel reconstructs radio state from events. It works without LCD
readback. Channel control requires both queries and control to be enabled
on the target radio. Scan selectors depend on the radio's programming.

**Keep the API and console private.** Both listen on loopback without
built-in authentication. Clients can read unit IDs and positions and can
retune radios with control enabled. Use the console guide for SSH tunnelling
or an authenticated reverse proxy. Treat raw recordings as sensitive.

## Development and compatibility

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The suite uses synthetic recordings and Linux pseudo-terminals. PHP CLI
enables the legacy label comparisons. The standalone reader also accepts
timestamped `grabserial3.py` logs and raw binary captures.

The root-level `taitgrab`, `grabserial3.py`, `cddi_channel.php` and `pos.php`
support the legacy workflow. `tait_ccdi_send.py` accesses a serial port
directly. Use `taitd.ctl` on a managed radio. The external `update-vps.php`
uploader and its credentials are site-specific and excluded from this repository.
