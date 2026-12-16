# Combined stereo metadata

The optional independent feed service consumes read-only loopback SSE streams.
It produces one local printable ASCII (7-bit) title, atomically replaced on change, and never
uploads it. No panel dependency, audio switching, or external credentials.

Copy config/feed.example.toml to /etc/tait/feeds/NAME.toml, change the name
(which determines NAME.log, case-sensitive) and left/right receiver ID lists.
Keep the actual channel map and feed config local. The map is optional.
Existing individual publishers are unaffected. Accents and common Unicode
punctuation are normalised for feed titles; unsupported characters and
control characters are removed or replaced by spaces. Console labels are
unaffected. The file ends with a single ASCII newline.

First try from the checkout:
    .venv/bin/python -m taitd.feed_metadata --feed /etc/tait/feeds/NAME.toml --debug

To test a file instead of stdout, use --outdir with an existing private
directory. Use --publish only when ready to create the independent shared
memory file. The service template is installed by scripts/install-systemd
without enabling or starting it. Start the instance explicitly:
    sudo systemctl enable --now tait-feed-metadata@NAME

Watch the resulting /run/shm/NAME.log before configuring any external consumer.
Ensure no other service writes that filename; shared memory sticky-bit rules
may require moving aside an older file as its owner.

Captured channel reports remain displayed through carrier idle until scan
resumes. Selected or temporary channels are shown only when busy. Linked
channels with coincident busy transitions can be deduplicated by official ID
within one stereo group. An unidentified carrier-only receiver has a two
second fallback hold. Generic unidentified labels wait 500 ms from the
start of receiver activity to allow a native channel report or linked
channel inference to arrive first. Known labels are not delayed, other
receivers continue to update, and repeated busy events do not restart the
grace period. The event loop checks expiry even without new receiver events.
Unidentified simultaneous traffic is not silently
assigned the other receiver's channel. Live inference is intentionally more
conservative than historical correlation; no inference from reconnect snapshots
or old capture alone. A generic receiver name may temporarily appear alongside
a named channel during flutter. These titles describe detected radio activity,
not verified downstream audio; no voter has been installed.

The existing private external publisher may consume this file after validation.
Keep any connection information and credentials outside this repository.
