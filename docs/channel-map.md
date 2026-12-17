# Local channel map

Copy config/channels.example.conf to /etc/tait/channels.conf and edit it
to match the programmed radios. The file is optional and should remain
local. Sections use radio IDs from radios.toml. Rows contain local channel,
official channel identifier, full name, brief name, and optionally linked
radio ID and that radio's local channel. Quote CSV names containing commas.
Use zone/channel for zoned memory slots; a zone-specific row wins over an
unzoned fallback. Official identifiers are strings.

The console uses the map for display only; control selectors, physical
digits and archived channel observations remain unchanged. Missing entries
retain numeric labels. The map is reloaded when requested; an invalid edit
retains the last valid map until corrected. Links are declarations only:
this change does not infer channels or operate audio.
