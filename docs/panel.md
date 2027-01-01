# Radio console

The optional web control head uses the running radio daemons on the same
host. It has no serial device access. Closing the browser or stopping the
panel leaves capture, channel metadata, the uploader and the current radio
selection alone.

![Simulated TM8200 capturing channel 354 with a previous channel staged for selection](radio-console.png)

This example uses simulated radio traffic. The big digits show reported
state. The entry fields on the right hold a proposed change.

## Try it on a running installation

Use the Python environment and TOML file from the [daemon setup](deployment.md).
Use the same checkout for the panel and the radio daemons. Start the panel
in the foreground with the following commands.

```bash
cd ~/tait
.venv/bin/python -m taitd.panel --config /etc/tait/radios.toml
```

The default listener is IPv4 loopback on port 8210. Use `--port` for an
alternative. Use `--host` only for an explicitly secured remote proxy setup;
see below. Radio IDs come from the top-level TOML sections. Each section
needs its own configured daemon port. Offline radios reconnect independently.

On a remote workstation, keep this SSH tunnel open, substituting the
appropriate login and host.

```bash
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8210:127.0.0.1:8210 grogers@starbase
```

Open [the radio console](http://127.0.0.1:8210/#radio3). Omit the fragment
to start on the first control-enabled radio, falling back to the first
TM8200 or first configured radio. Browser traffic to loopback should
bypass any proxy. The panel uses direct HTTP connections to the daemons.

**Access** — The local API has no login. Anyone who can reach the loopback
listeners can use enabled functions, including retuning the audio feed.
Keep the listeners private and use trusted local accounts. Host, origin and
target checks protect the browser interface from cross-site requests.
They do not authenticate local programs. No public web listener is needed.

## Authenticated Apache reverse proxy

The console can also be mounted beneath a URL prefix, for example
`https://radio.example.invalid/tait/`. The trailing slash is required for
browser-relative asset, event stream, command and statistics URLs. Keep the
panel and all radio daemons bound to loopback when Apache is local; proxy only
the panel.
The panel has no authentication of its own.

Example Apache HTTPS virtual-host excerpt using an existing
mod_auth_openidc client configuration (replace the public hostname and
authorised username):

```apache
# OIDCRedirectURI https://radio.example.invalid/oidc/callback
<Location /oidc/callback>
    AuthType openid-connect
    Require user YOUR_USERNAME
</Location>

<Location /tait/>
    AuthType openid-connect
    Require user YOUR_USERNAME

    RequestHeader unset Origin "expr=req('Origin') != 'https://radio.example.invalid'"
    RequestHeader edit Origin "^https://radio[.]example[.]invalid$" "http://127.0.0.1:8210"
</Location>

ProxyRequests Off
ProxyPreserveHost Off
RedirectMatch 302 ^/tait$ /tait/
ProxyPass /tait/ http://127.0.0.1:8210/ connectiontimeout=5 timeout=60
ProxyPassReverse /tait/ http://127.0.0.1:8210/
SetEnvIf Request_URI "^/tait/events$" no-gzip=1
```

The example assumes the OIDC callback is handled locally by Apache
and that no broader proxy rule takes precedence. Register the exact
callback URI with the identity provider. Do not expose the daemon ports
or create unprotected root-level aliases for the panel APIs.

The backend still checks the allowed Host, same-origin command POSTs
and radio target header. Translate only the exact trusted public Origin
inside the protected location; never manufacture a valid Origin for
missing or foreign values. Restrict access to authorised operators
because the console can retune receivers and show AVL data.
After authenticating, verify the CSS, SSE, utilisation and activity
requests all stay under the mounted prefix. A command with a missing
or foreign Origin must still be rejected.

### Remote proxy on a different host or container

Keep radio daemon listeners on loopback. Where Apache runs on a different
host, the panel must listen on an address reachable by that proxy. For
example, with a panel at `10.5.44.101` and Apache at `10.5.44.44`, use
`sudo systemctl edit tait-panel` and retain the restriction to the
proxy source IP:

```ini
[Service]
ExecStart=
ExecStart=/opt/tait/.venv/bin/python -m taitd.panel --config /etc/tait/radios.toml --port 8210 --host 0.0.0.0 --trusted-host 10.5.44.101
IPAddressAllow=10.5.44.44/32
```

The default unit's `IPAddressDeny=any` and `IPAddressAllow=localhost`
remain in force. Keep a host firewall restriction to the proxy source IP
as well, especially if systemd IP filtering is unavailable in a container.
Never expose the unauthenticated panel publicly. Listening on
`0.0.0.0` allows both the proxy and the local health push client to reach
the panel; exact backend Host validation remains enabled. If Apache uses
a different backend hostname, specify that name with `--trusted-host`
instead (repeat the option for multiple names). Wildcards and ports are
not accepted.

Use the actual backend address in Apache's ProxyPass/ProxyPassReverse and
in the exact trusted Origin translation, for example
`http://10.5.44.101:8210`. Keep ProxyPreserveHost Off and protect the
entire mounted prefix with authentication as above. Reload systemd and
restart the panel. The drop-in is retained by subsequent panel installs.

## AVL reports

Update the daemon and panel together. With `position = "enabled"` in
capabilities, the console shows up to 30 recent GPS, partial and ANI
reports per radio, newest first. Open [radio1](http://127.0.0.1:8210/#radio1)
for 6AR. Received times are Perth processing times, including during
replay. GPS times come from the unit in UTC. A partial or ANI report
never inherits an earlier location. The Channel column shows the reported
channel and zone at receipt (e.g. Z2/139), not the current radio state.
A dash means no individual channel was identified; scan group numbers
are not substituted for channels. Clicking coordinates shares those
coordinates with OpenStreetMap in a new tab. The console loads no map tiles.

The panel sends all enabled radios' reports to connected browsers, including
unit IDs and locations. Keep access private. The Broadcastify metadata
client continues to handle channel changes separately.

## Operating the console

- Choose a radio to show its channel and receiver status. The screen is
  reconstructed from daemon events. It cannot display radio menus. No
  LCD or channel queries run on page load.
- The group number appears while scanning. Channel numbers appear for
  selections and captures. The RX indication follows carrier activity
  independently. Dashes mean unknown. A group of zero is a valid value.
  Position-only and carrier-only radios can have no channel reports.
- **Read** requests a fresh channel observation if queries are enabled.
  **Select** changes to the entered channel. A blank TM8200 zone keeps
  the current zone. Selecting a history arrow only fills the form.
- **Hold** parks on the current captured channel. **Scan** runs the daemon's
  `resume` action. It needs a configured scan target and enabled control.
  It is disabled when already scanning the target (any scan on a TM8100). See [control settings](control.md).
  A failed or lost reply can follow a successful retune. Check the channel
  before trying again.
- Activity shows up to 30 recent channel changes, newest first, in Perth
  time. The daemon retains a limited event history. On reconnect the
  panel reloads the available channel records. Short carrier transitions
  may be combined on screen. The daemon's event stream remains unaffected.
- Replay is labelled and read-only. The panel disables controls on
  disconnect. Recheck the state after reconnecting.

## Receiver activity timeline

The expandable receiver activity section works for every radio and shows
busy, idle and unknown time over a selectable 1, 5, 15 or 60 minute window.
Captured channel numbers (and zone where available) label busy segments;
hover for details or use the recent segment table for short bursts. A new
channel observation during a busy interval splits the interval. A cached
scan capture is not reused after idle; time before a fresh capture is
labelled ?. Fixed channel reports can label subsequent receiver events.
These are CCDI observations, not independently verified RF measurements.

The panel collects events even without a browser. On initial connection
or reconnection it reloads up to 512 combined daemon events; the daemon's
shared event buffer may contain fewer. The panel keeps up to 10,000 relevant
events per radio in memory, with a one-hour time horizon and a predecessor
for the left edge. The short graph is not persistent across panel/daemon restarts
or SSE reconnects beyond the available daemon buffer. Unknown periods are
not counted as idle; occupancy uses known time only and coverage is shown.
Replay is not treated as live receiver activity. The timeline is passive
and does not send radio commands. No daemon or configuration update is
needed on top of the web panel prerequisites.

## Channel utilisation and last RX

Expand Channel utilisation for 24-hour, seven-day, 30-day or all-recorded
statistics. Each observed zone/channel has its own row; a channel that has
not been heard within the chosen period still retains its all-recorded last
RX timestamp. Last RX is the end of the latest observed busy interval (or
current time during an active one). Unidentified carrier activity is
separate, including on TM8100 scan configurations which do not report the
captured channel. Utilisation is RX time divided by known receiver time;
share is the fraction of observed RX time. Neither measures RF activity on
channels that were not being monitored.

The panel service creates a private systemd StateDirectory at
/var/lib/tait-panel, with one SQLite archive per radio. Foreground runs can
use --state-dir PATH; without it, the archive is in memory. No raw GPS or
ANI records are stored. Known intervals are retained indefinitely, with
open intervals checkpointed every 30 seconds; a crash can lose the
uncheckpointed tail. An initial empty archive can seed from the daemon
buffer, but later reconnects do not backfill an existing archive, avoiding
double counting. Time without observations during panel outages is not
assumed idle. The archive does not import serial capture files.

## Run under systemd

Stop any foreground panel with Ctrl+C first. On an existing deployment,
run these commands from the checkout as the normal checkout owner.

```bash
bash scripts/install-panel
sudo systemctl enable --now tait-panel
systemctl status --no-pager tait-panel
curl --noproxy '*' -fsS http://127.0.0.1:8210/ >/dev/null
```

The installer copies the panel module, static assets and systemd unit.
It leaves radio modules, configuration and running services untouched.
For updates, run the installer again and restart only `tait-panel`.
Reload the browser after updating. Restart the panel after editing the
configuration, along with any daemons whose settings changed.

To stop the panel and remove it from boot, use
`sudo systemctl disable --now tait-panel`. For diagnostics run
`sudo journalctl -u tait-panel -n 50 --no-pager`. If a radio is offline,
also check its daemon, configured ID, model and port.

## Optional Uptime Kuma radio health push

The panel exposes `GET /health` on its existing local listener. HTTP 200
means every configured receiver is connected; HTTP 503 means at least one
is offline (including after startup and during replay). The JSON includes
the connected and total counts plus each radio's ID, name, phase and
connection flag. These are the same states used by the console's connected
counter. RF silence and lack of received calls are not failures.

To use the optional push monitor even when the panel's port is firewalled:

1. Create an Uptime Kuma **Push** monitor, with a heartbeat interval of
   120 seconds. Apply your desired notification settings.
2. Run the panel installer and restart the panel as above.
3. Put the complete generated Push URL in a root-only file on the panel host
   (the URL includes a secret token; never put it in Git):

   ```bash
   sudo test -e /etc/tait/kuma-radio-health.url || sudo install -m 0600 /dev/null /etc/tait/kuma-radio-health.url
   sudo chmod 0600 /etc/tait/kuma-radio-health.url
   sudoedit /etc/tait/kuma-radio-health.url
   ```

4. Check the endpoint and trigger a test push before enabling the timer:

   ```bash
   curl --noproxy '*' -sS http://127.0.0.1:8210/health | jq
   sudo systemctl start tait-radio-health.service
   sudo journalctl -u tait-radio-health.service -n 10 --no-pager
   sudo systemctl enable --now tait-radio-health.timer
   ```

The timer checks approximately every minute and pushes `up` with a message
such as `5/5 radios connected`, or `down` with
`4/5 radios connected; offline: simoco`. A stopped/unreachable panel
also pushes down; a stopped timer or host is detected by the absence of
heartbeats. A delivered down report is a successful oneshot execution.
The service runs separately from the panel, so no change to the panel's
network sandbox or radio daemons is required. It does not poll the
physical radios, verify audio delivery, or infer health from RF traffic.

If using a non-default panel port, override the health service's ExecStart
with the same command plus `--port PORT`. To disable push monitoring use
`sudo systemctl disable --now tait-radio-health.timer` and pause the
corresponding Kuma monitor. The installer never enables the timer itself.

## Optional Simoco SRM9000 receiver

The panel can subscribe to the independent [srm9000 daemon](https://github.com/slartibartfast11/srm9000).
Add to the panel configuration (do not start a tait@simoco instance):

```toml
[simoco]
name = "UHF Omni"
model = "SRM9000"
port = 8215
allow_volume_control = true
capabilities = { receiver_activity = "enabled", channel_reporting = "enabled", display = "unsupported", position = "disabled" }
```

Volume control also requires the Simoco daemon to advertise controls.volume=true.
Use the panel's plus/minus buttons; each click requests one verified absolute step.
No channel controls are enabled. The SRM9030-inspired green display and decorative
keypad are not an emulation of its actual LCD. The unconfirmed reported number
during scanning is shown separately, never attributed to a received channel.
RSSI and flags are refreshed on the selected Simoco tab via a loopback status
read every five seconds; RSSI does not add utilisation events. All activity and
utilisation records remain separate by receiver, even when audio is combined.

The Simoco section is panel-only. If another utility enumerates every section
of the shared radios.toml, use a separate panel config with the four existing
Tait entries plus the Simoco section and point tait-panel at it. No Tait
serial service or radio firmware changes are needed.

### Reception RSSI

The meter shows the latest reading from the selected radio. Tait radios
use [automatic CCDI sampling](interrogation.md#automatic-tait-rssi-sampling).
Simoco uses status and reception reports from its own daemon.

The activity view shows initial, average, minimum and peak RSSI alongside
the reported channel and sample count. The console adds a receptions table
to the per-radio SQLite archive and deduplicates summaries by event ID.
On reconnect it can recover summaries within the daemon's event buffer.
Receptions without an identified channel appear as unknown.

Channel utilisation uses a sample-weighted arithmetic mean of RSSI from
complete receptions ending in the selected period. Partial receptions
remain visible in the history. The database stores summaries with Tait
levels in dB and Simoco levels in dBm. Existing airtime remains available
when no RSSI measurements exist.

## Operational journal

Open **Journal** in the console header (or the relative `journal` URL).
It combines all configured receivers into a single newest-first log of actual
carrier-start events and received AVL/ANI reports in Perth time. Scan changes,
idle transitions, replay, periodic signal readings and snapshots do not create
rows. A captured channel arriving within two seconds of an unidentified
carrier start can fill that row while the carrier remains active. Channel
names and official numbers use the local channel map; unknown or merely
cross-receiver inferred channels are not represented as reported facts.

The panel collects entries even without an open browser, keeps up to 500
per receiver in memory, and returns the latest 500 combined. On reconnection
it reuses the existing bounded daemon activity and AVL backfill and deduplicates
by daemon event ID. Older data is not recovered from the utilisation database,
and AVL is not written to disk. The page refreshes once per second, can be
paused, and shows receiver availability and stale-data status. It uses the
same authenticated proxy prefix and sends no radio commands.

## Stream listener counts

The shared console and journal header shows the published total for 6AR
(`warsug`), DFES (`dfes`) and Railway (`railway`). Railway is a stream,
not a configured receiver. The direct/Broadcastify breakdown is available
in each count's tooltip. Missing counts display a dash, not zero.

The optional `tait-streamstats.timer` fetches the fixed HTTPS endpoint
`https://rog-tech.net/streamstats.json` once per minute. Enable it after
running the panel installer:

```bash
sudo systemctl enable --now tait-streamstats.timer
sudo systemctl start tait-streamstats.service
sudo systemctl restart tait-panel
```

A separate network-capable oneshot service atomically publishes validated
JSON into `/run/tait-streamstats-public/streamstats.json`. The loopback-only
panel service keeps its existing network sandbox and serves the cache at
the authenticated, prefix-relative `streamstats` endpoint. The browser
refreshes every 15 seconds. A failed fetch leaves the last good cache
in place; source timestamps older than ten minutes are marked stale (the
upstream appears to publish at five-minute intervals). The fetcher uses a
dedicated static, non-login system account created by the installer; a
preserved DynamicUser runtime directory would be inaccessible to the panel.
The public runtime directory is readable but writable only by the fetcher.
The runtime cache does not survive reboot. Check the fetcher with
`journalctl -u tait-streamstats.service`. The timer is not automatically
enabled by the installer.

## MDC1200 from a local audio decoder

Add `mdc1200_port = 9101` to the section in `/etc/tait/radios.toml` for
the Tait receiver supplying the decoder audio. Use a separate UDP destination
port per receiver. Leave the setting out to disable it. Position decoding
can stay disabled. Update both the radio daemon and the panel, then restart
the affected tait@ instance and tait-panel. An occupied port prevents that
instance starting. Only live mode listens, on IPv4 loopback.

Each datagram carries one JSON object (up to 1024 bytes), for example

```json
{"type":"MDC1200","timestamp":"1798076869","op":"01","arg":"00","unitID":"0389","ex0":"00","ex1":"00","ex2":"00","ex3":"00"}
```

The console and journal use the daemon receipt time and the channel known
at that instant. Decoder lag during scanning can affect channel attribution.
The ani.report event preserves the original Unix seconds in ani.decoder_timestamp
and all six hex bytes. The panel displays the raw operation and argument.
Each valid datagram produces a separate report. These events share the
in-memory ANI history and are absent from serial capture files.
