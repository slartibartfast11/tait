# Broadcastify metadata client

The client reads `channel.*` and `radio.*` events from the loopback service.
One client writes one status file. Keep `update-vps.php` running with its
existing credentials. The client never opens a serial port, reads uploader
credentials or uploads data itself.

| Instance | Destination | Example contents |
|---|---|---|
| radio2 | `/run/shm/VHF Mid.log` | `VHF Mid- Ch: 23` |
| radio3 | `/run/shm/VHF Hi.log` | `VHF Hi- (scanning)` |

The configured name is both the basename and the label prefix. Each changed
label ends with LF. Selected, captured and temporary channels use the same
number format. Invalid channels show `(invalid)`. A missing channel, serial
disconnect, lost HTTP connection or normal service stop leaves a zero-byte
file. This matches the launcher's initial empty file. Check how the private
uploader treats empty input before relying on remote tag clearing.

On reconnect the client asks for a fresh snapshot to avoid uploading missed
historical labels. It retries transport failures after 1, 2, 4, 8 and then 15
seconds. The socket timeout is 45 seconds. Heartbeats normally arrive every
15 seconds. A mismatched radio ID or model is an error. Only `--publish`
uses the live directory, and it rejects replay. Files are replaced atomically
with mode 0644. Use a private directory for testing.

## Try the existing replay server

From the repository root after installing the [dependencies](../README.md),
use the [offline replay instructions](service.md) if the server is not
running already. With the radio3 replay on port 8213:

```bash
.venv/bin/python -m taitd.metadata radio3 --config config/radios.example.toml --debug --once
trial=$(mktemp -d)
.venv/bin/python -m taitd.metadata radio3 --config config/radios.example.toml --outdir "$trial" --once
cat "$trial/VHF Hi.log"
```

Omit `--once` to follow changes. Completed replays send the final snapshot
then heartbeats. Use the test suite for a full stream with a daemon restart.

## Trial cutover on Starbase

Start with radio3. Leave radio1, radio2, radio4 and the uploader alone.
This is a temporary trial, with no boot changes. Stop any replay instance
on port 8213 first. The new unit does not append to `/tmp/radio3.log`.
The original log is preserved. If continuous raw logging matters, see the
[manual capture option](service.md) before switching.

### Install from the PR checkout

These commands assume a dedicated /opt/tait installation, Debian, and
the original device mapping. Review the site config, especially the label
and port. The service account needs read access to that file.

```bash
cd ~/tait
sudo install -d /opt/tait/taitd /etc/tait
sudo install -m 0644 taitd/*.py /opt/tait/taitd/
sudo python3 -m venv /opt/tait/.venv
sudo /opt/tait/.venv/bin/python -m pip install -r requirements.txt
sudo cp -n config/radios.example.toml /etc/tait/radios.toml
cat /etc/tait/radios.toml
id tait-metadata >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin tait-metadata
sudo install -m 0644 systemd/tait@.service systemd/tait-metadata@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify tait@radio3.service tait-metadata@radio3.service
```

### Release one serial port

Do not run `taitgrab stop`. The old launcher restarts all pipelines regardless
of its arguments. Check that no scheduled job will relaunch it during the
trial. The saved PID can identify the pipeline shell. Stop the actual Python
reader and let the PHP process see EOF.

```bash
dev=$(readlink -e /dev/TTYUSBs/ttyUSB_xHCI_Host_Controller_?4102)
printf 'radio3 serial device: %s\n' "$dev"
sudo fuser -v "$dev"
sudo pgrep -af '^/usr/bin/python /usr/local/grabserial/grabserial3[.]py '
```

After checking that the device is the intended radio, use this Bash block.
It requires one matching old reader. It checks again for competing readers
and the old PHP writer before starting the daemon.

```bash
(
    set -eu
    [[ "$dev" =~ ^/dev/ttyUSB[0-9]+$ ]]
    pid=$(sudo pgrep -f "^/usr/bin/python /usr/local/grabserial/grabserial3[.]py -d $dev -b 19200 ")
    [[ "$pid" =~ ^[0-9]+$ ]]
    sudo kill -TERM "$pid"
    sleep 2
    if sudo fuser "$dev" || sudo pgrep -af '^php /usr/local/grabserial/cddi_channel[.]php VHF Hi$'; then
        echo 'Legacy process still running. Check the process list.'
        exit 1
    fi
    sudo systemctl start tait@radio3
)
```

Check the daemon before publishing. Wait for `source=serial` and
`connected=true`. A quiet radio can have an empty label until its first
channel report. Ctrl-C exits the debug client.

```bash
curl -sS http://127.0.0.1:8213/api/v1/health | jq
.venv/bin/python -m taitd.metadata radio3 --config /etc/tait/radios.toml --debug
```

### Hand over the shared file

The sticky bit on shared memory prevents a different user from replacing
the original file. Move the old file aside once, after its writer exits.
The service starts without enabling it at boot.

```bash
(
    set -eu
    backup=$(sudo mktemp -d /run/shm/tait-backup.XXXXXXXX)
    echo "Backup directory: $backup"
    if [ -e '/run/shm/VHF Hi.log' ]; then
        sudo mv '/run/shm/VHF Hi.log' "$backup/"
    fi
    sudo systemctl start tait-metadata@radio3
)
sudo journalctl -u tait@radio3 -u tait-metadata@radio3 -n 30 --no-pager
watch -n 1 'cat "/run/shm/VHF Hi.log"'
```

Check the external feed separately. The repository cannot verify delivery
through the private uploader. Keep the client and daemon as the only owners
of their file and port respectively. For radio2 use suffix 4101, label
`VHF Mid`, port 8212 and instance radio2.

### Roll back radio3 alone

Stop both new units. Restore the old reader pipeline in the foreground
under the original service account, using the same device as above. The
following example assumes the original pipeline ran as root. This leaves
the other readers and uploader running. Do not launch another copy if
the legacy scheduler has already restored it.

```bash
sudo systemctl stop tait-metadata@radio3 tait@radio3
sudo fuser -v "$dev"
```

If no process holds the port:

```bash
sudo /usr/bin/python /usr/local/grabserial/grabserial3.py -d "$dev" -b 19200 \
    -T --split lf --crtonewline --tee-stdout -o /tmp/radio3.log |
    sudo php /usr/local/grabserial/cddi_channel.php 'VHF Hi'
```

This foreground pipeline lasts until Ctrl-C. Stop it before the next normal
legacy startup. No keys or changes to the uploader are required.
