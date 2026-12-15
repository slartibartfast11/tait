# Starbase deployment

Install once and migrate one serial port at a time. If the old cron job
has been removed, skip step 2, enable all four radios individually in step 3,
and follow step 4 to restore uploader startup before rebooting. Otherwise
use the guarded launcher in step 2 for any remaining legacy readers and
the uploader. Keep only one startup path for each process.

## 1. Install without interrupting the feeds

Run as the checkout owner with sudo rights on Debian 13. The scripts use
Python 3.11+, python3-venv, systemd, curl, jq and fuser (psmisc). The checkout
virtual environment must use the same Python minor version as /usr/bin/python3.

```bash
cd ~/tait
.venv/bin/python -m unittest discover -s tests -v
bash scripts/install-systemd
cat /etc/tait/radios.toml
```

The installer downloads wheels using the checkout owner's proxy environment,
then installs offline into /opt/tait/.venv. It installs the Python modules,
creates the metadata service account if missing, installs the units, reloads
systemd and verifies both templates. Existing /etc/tait/radios.toml is preserved.
It does not start or restart services. If upgrading a working installation,
restart only the instances you want to update after reviewing the changes.

## 2. Make the old boot job skip migrated radios

Find the actual launcher invoked at boot. These are discovery commands:

```bash
command -v taitgrab || true
sudo grep -RIlE 'taitgrab|start_tait_radios|grabserial3[.]py' \
    /usr/local/bin /usr/local/sbin /usr/local/grabserial /etc/rc.local \
    /etc/cron.d /etc/crontab /etc/systemd/system /var/spool/cron/crontabs 2>/dev/null
```

Use the path of the **shell launcher** that starts grabserial3.py. Do not
pass the crontab, rc.local, Python reader or PHP uploader. For example, if
the installed launcher is /usr/local/grabserial/taitgrab:

```bash
bash scripts/update-launcher /usr/local/grabserial/taitgrab
```

The helper recognises the original launcher by SHA-256, saves a numbered
backup and installs the guarded one. If the site copy differs, check its
local changes and apply the guards manually before proceeding. An already
updated copy is left alone. The script does not run the launcher. If there
is no legacy startup job, arrange independent startup of the existing
uploader before retiring its launcher.

An enabled or active tait@ instance is skipped during both stop and start.
Do not invoke the legacy launcher during migration. Its original behaviour
for the other readers and uploader is unchanged. It is not a stop command.

## 3. Hand over radio3

Stop the foreground metadata client first and then the interactive daemon
with Ctrl-C in their respective terminals. This closes the one-off capture
in ~/tait-capture. Leave the uploader running. If still on the old pipeline,
stop only the verified Python reader for this device and wait for PHP to
exit. The [trial guide](metadata.md#release-one-serial-port) explains how.

```bash
cd ~/tait
bash scripts/enable-radio radio3
systemctl status --no-pager tait@radio3 tait-metadata@radio3
curl --noproxy '*' -fsS http://127.0.0.1:8213/api/v1/health | jq
cat '/run/shm/VHF Hi.log'
sudo ls -lh /var/log/tait-radio3/
```

The helper checks for an occupied device, starts the reader and waits for
the right live API with daily capture before enabling it at boot. For the
two VHF radios it moves the old label to a temporary backup on shared
memory, starts the metadata service and checks file ownership before
enabling that service. If any step fails, inspect both units. A reader
that passed the health check may already be running and enabled.

Change channel once and check that bytes_written increases, the label
changes and the existing uploader sees it. A newly opened quiet radio can
have a null channel and no capture file yet. No radio commands are sent.

| Section | Service port | Capture directory | Metadata |
|---|---|---|---|
| radio1 | 8211 | /var/log/tait-radio1 | None |
| radio2 | 8212 | /var/log/tait-radio2 | VHF Mid |
| radio3 | 8213 | /var/log/tait-radio3 | VHF Hi |
| radio4 | 8214 | /var/log/tait-radio4 | None |

Repeat the handover with the corresponding instance name for other radios.
Radio1 carries position reports. If a downstream job needs timestamped
/tmp/radio1.log records, leave that reader on the legacy path until that
job supports binary input. Radio4 can report receiver activity without a channel number.

## 4. Optional standalone uploader when retiring cron

Deleting the cron entry leaves running processes alone. Before rebooting,
check that all four reader instances and both VHF metadata instances have
been enabled. Install the optional uploader unit separately. No keys or
PHP files are copied. The old uploader ran as root. The new unit runs as
tait-metadata, so verify that account can read and parse the script first.

```bash
cd ~/tait
sudo -u tait-metadata /usr/bin/php -l /usr/local/grabserial/update-vps.php
sudo install -m 0644 systemd/tait-uploader.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify tait-uploader.service
sudo systemctl enable tait-uploader.service
pgrep -af '^(/usr/bin/)?php /usr/local/grabserial/update-vps[.]php$'
```

If the lint check fails, resolve permissions or PHP errors before enabling.
Keep keys private. Do not make the script world-readable. Check any
dependencies on the root home directory, network proxy settings or local
files. The service uses a read-only filesystem outside shared memory and
private temporary storage. It suppresses PHP output like the original
launcher. A successful lint does not check remote delivery.

Enabling without starting prevents a second uploader alongside the old
process. To take over immediately, stop only the verified old PHP PID,
then start the unit once the old process exits. If no copy is running,
start the unit directly. Check the external feed and restart counter.

```bash
sudo systemctl start tait-uploader.service
systemctl show tait-uploader.service -p ActiveState -p MainPID -p NRestarts
systemctl is-enabled tait@radio{1..4} tait-metadata@radio{2,3} tait-uploader
```

The uploader creates missing empty label files without truncating existing
ones. To return to the legacy uploader, disable and stop the standalone unit
before restoring the legacy startup job.

## Capture policy

Each systemd service receives a private LogsDirectory. The default settings
per radio in /etc/tait/radios.toml are:

```toml
retention_days = 14
capture_timezone = "Australia/Perth"
```

The current calendar date counts as day one. For 14 days on 15 December,
files dated 2–15 December are kept. Files are created on first input, with
mode 0600, named ccdi-YYYY-MM-DD.bin and appended on same-day restart.
The first chunk on the next local date goes to a new file. Maintenance
also runs at startup and every minute while a radio is quiet. It removes
only expired, owned, singly linked regular files with valid managed names.
Use a dedicated private directory per radio. Keep other recordings elsewhere.
Shortening retention takes effect on the next service start. Existing
/tmp logs and one-off --capture files are outside this policy.

The files preserve exact bytes, including binary data and CR/LF. They do
not add timestamps. Boundaries can fall inside a frame. Replay consecutive
files in order if the boundary matters. Retention limits age, not disk space.
Keep recordings private. To replay a file as the site user, first copy it
into a private directory with appropriate ownership.

A disk error does not stop channel events. Check capture.error,
capture.retention_error and capture.bytes_dropped in /api/v1/health, as
well as the journal. Write errors trigger a 30-second retry delay. Lost bytes
are counted and cannot be recovered. Process counters reset on restart.
HTTP 200 indicates serial availability even if recording is degraded.

## Rollback

```bash
sudo systemctl disable --now tait-metadata@radio3
sudo systemctl disable --now tait@radio3
sudo fuser -v /dev/TTYUSBs/ttyUSB_xHCI_Host_Controller_?4102
```

After confirming the port is free, restore the [old foreground pipeline](metadata.md#roll-back-radio3-alone)
or let the guarded launcher start it at the next boot. During same-boot
rollback check the old /run/grabserial/radio3.pid before running the
legacy launcher again. It may refer to an exited process. Do not signal
a stale PID. The numbered launcher backup is for a full rollback only,
after all managed readers are disabled. Captures stay on disk.
