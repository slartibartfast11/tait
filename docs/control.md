# Optional channel control

Use this only on a live radio configured for CCDI command mode. The API
listens on loopback without authentication. Any local account can retune an
enabled radio. The target header checks which daemon receives a request.
It does not prove who sent it. Keep the API private.

## Trial on radio3

Start with the [query checks](interrogation.md). Confirm the radio reports
the expected channel. The display query is independent. Leave the other
radios unchanged. Run the following from the deployment checkout.

```bash
cd ~/tait
.venv/bin/python -m unittest discover -s tests -v &&
    sudo install -m 0644 taitd/*.py /opt/tait/taitd/
sudoedit /etc/tait/radios.toml
```

Set these keys once inside the existing `[radio3]` section.

```toml
allow_queries = true
allow_control = true
```

Leave `scan_target` unset for the first test. Check the file, then restart
only this daemon. The metadata client reconnects on its own.

```bash
cd /opt/tait
.venv/bin/python -c 'from pathlib import Path; from taitd.reader import Radio; Radio.load(Path("/etc/tait/radios.toml"), "radio3")' &&
    sudo systemctl restart tait@radio3
.venv/bin/python -m taitd.ctl radio3 capabilities
.venv/bin/python -m taitd.ctl radio3 channel --trace
```

Wait for both `connected` and `control` to be true. Have access to the
front panel to resume scanning. For a radio with channels 653 and 652
programmed in zone 2, start parked on 653 and try the following commands
one at a time. Each select can change the audio source for the feed.

```bash
.venv/bin/python -m taitd.ctl radio3 select 652 --zone 2 --trace
.venv/bin/python -m taitd.ctl radio3 select 653 --zone 2 --trace
```

Expect a channel query, a single change and a second channel query.
If already on the requested channel, only the first query is sent.
When a scan has captured a channel, `hold` selects that channel
until the next manual or remote change. It aborts if preflight detects
a changed capture.

```bash
.venv/bin/python -m taitd.ctl radio3 hold --trace
```

To disable control, set `allow_control = false` and restart that instance.
Read-only queries can remain enabled. Disabling control does not retune
the radio.

## Returning to a scan group

### TM8100

The web **Scan** key uses the same action as `taitd.ctl radio2 resume`.
Set `allow_queries = true`, `allow_control = true` and a selector in the
appropriate radio section. Use the entry that starts scanning in the
programming for that particular radio. For example, to trial selector 0
on radio2, use

```toml
scan_target = { selector = 0 }
```

Selector 0 started scanning on the tested TM8100. Other programming may
use a different selector. With the setting above, entering 0 in **Select**
or running `select 0` uses the same verification as **Scan**. Without a
mapping, 0 remains a normal channel request. The short `p04211068` report
indicates scanning and does not establish the selector. Keep the front panel
available to restore scanning. Start on a known fixed channel, then run
`python -m taitd.ctl radio2 resume --trace`. A verified change requires
`change_sent: true` and `match: observed_scan_mode`. A selected channel
with the same number fails verification. When already scanning, no change
is sent. This cannot switch between groups while scanning or verify group
identity. Omit scan_target on a radio with no scan function.

Update the daemon modules before adding the setting. Restart each affected
daemon and the panel, then reload the browser. The panel installer alone
does not update the radio daemon.

### TM8200

The live TM8200 trial started in zone 2, scan group 1 (`p0921102000170`).
Sending `g0602065303` produced `p0921002065364` immediately and the same
report after a fresh `f03052A0` query. This confirms that `select 653 --zone 2`
can leave scanning and park on channel 653.

The reverse trial on radio3 used selector 1 in zone 2 (`g0602000110`).
The immediate report indicated group 0 (`p0921102000071`). Both the
verification query and a separate channel query reported group 1
(`p0921102000170`). The same pattern occurred when starting in group 1.
The reason for that difference is unknown. Preserve both reports and
use the queried group for the configured target.

For this radio3 configuration, add this line in the existing `[radio3]`
section of `/etc/tait/radios.toml`. Leave both permissions enabled.

```toml
scan_target = { zone = 2, selector = 1, group = 1 }
```

Restart only the affected instance. When connected, verify the mapping
with a round trip. The first select will interrupt scanning.

```bash
cd /opt/tait
sudo systemctl restart tait@radio3
.venv/bin/python -m taitd.ctl radio3 capabilities
.venv/bin/python -m taitd.ctl radio3 select 653 --zone 2 --trace
.venv/bin/python -m taitd.ctl radio3 resume --trace
.venv/bin/python -m taitd.ctl radio3 channel --trace
```

Expect `resume` to report `observed_target` with mode `scanning`, zone 2
and group 1. If already scanning that group, `resume` queries the radio
and skips the retune (`change_sent: false`).

### Other programming configurations

On a TM8200, select the normal scan entry manually and query `channel --trace`
while scanning between calls. Record the reported zone and group. A
captured-channel report alone cannot identify its group.

Tait documents GO_TO_CHANNEL for conventional channels and reports
scan/vote group IDs separately. A front-panel selector entry does not
establish that CCDI accepts the same number. The daemon never infers
a selector from the group, the next channel number or a position on the dial.

To try an unconfigured number with `select`, be prepared to restore scanning
manually. Check `channel --trace` afterwards even if `select` reports HTTP
409. The command expects a single selected channel, so a readback showing
the desired scan group will fail that check. Conversely, a successful
`select` with mode `selected` means the radio parked on a channel. If the
mode is `captured`, wait for scanning to resume before checking the group.

Configure one `scan_target` per TM8200 using the verified selector and
queried group. Restart the instance after changes. Selecting that number
in the configured zone uses the same verification as `resume`. If the zone
is omitted, the daemon uses the current zone for matching. The selector is sent
as a conventional channel number. A wrong mapping could leave the radio on
another channel. `resume` requires an observed scanning report with the
configured zone and group. A selected channel with the same number or
an immediate capture cannot verify group identity. Check the front panel
or `watch` if verification fails. There is no automated retry, rollback,
scan bank edit or nuisance delete.

For multiple programmed TM8200 scan lists, replace `scan_target` with
`scan_targets` in that radio's section:

```toml
scan_targets = [
    { name = "Summer", zone = 2, selector = 1, group = 1 },
    { name = "Winter", zone = 2, selector = 2, group = 1 },
    { name = "Summer No simplex", zone = 2, selector = 3, group = 1 },
]
```

Click **Scan**, then choose a list when several are configured. An empty resume request uses the first
entry. A named request sends `{"target":"Winter"}`. Names and zone/selector
pairs must be unique. When multiple entries report the same zone and group,
the daemon sends the requested selector even if the radio is already scanning.
Readback confirms the reported group only.

## Interface

Use POST under `/api/v1/control/` with JSON, `Content-Type: application/json`
and `X-Tait-Radio` set to the configured radio ID. Add `?trace=true` for
the serial exchange. These routes never operate on replay.

| CLI after the radio ID | Path suffix | JSON body |
|---|---|---|
| select 23 | select | `{"channel":23}` |
| select 12 --zone 1 | select | `{"channel":12,"zone":1}` |
| hold | hold | `{}` |
| resume | resume | `{}` |

Numbers must be integers. The wire format allows 0–9999 for channels and
0–99 for TM8200 zones. Valid numbers depend on programming. Omitting zone
keeps the current zone. A TM8100 requires unambiguous channel reports for
verification. Carrier-only radios cannot confirm a change.

The daemon reserves the transaction queue during preflight, change and
verification. Normal progress events still reach SSE. A competing control
returns HTTP 409. Commands never carry over to a new connection.
A 350 ms interval allows the radio to reject the change before readback.
Only an observed target matches. Spontaneous reports can be indistinguishable
from solicited replies. No LCD response or prompt is used as confirmation.

For a failed transaction check `change_attempted`. If true, or if the HTTP
connection was lost, read the channel before taking further action. A
timeout does not establish whether the radio changed. Never retry blindly.

Protocol reference — [Tait MMA-00038-02](https://manuals.repeater-builder.com/2007/TM8000/TM8000%20CCDI%20Protocol%20Manual/TM8000%20CCDI%20Protocol%20Manual%20MMA-00038-02.pdf),
pages 25, 29 and 46.
