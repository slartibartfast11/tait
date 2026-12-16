# Linked receiver observations

Declare links in the local channel map, from a receiver that lacks channel
reports to a receiver that provides them. The panel overlays inferred
labels (marked ≈) on unidentified carrier intervals, never changing the
underlying SQLite records. The recent activity overlay is provisional.
The reception table also labels RSSI summaries where there is sufficient
overlap with a linked carrier.

GET /correlation/{radio}?days=1 (1, 7 or 30) returns a historical report
from the interval archives, including matched bursts, unattributed bursts
and per-official-channel carrier overlap and exclusive time for the matched
sample. This is calculated on demand, so revised channel maps can be applied
retroactively. It excludes open intervals and uses only intervals contained
within the requested window. It is not a measurement of intelligible audio
or all missed receptions. Unmatched carrier intervals remain unidentified.

Start tolerance is one second, with substantial overlap required; a
competing overlapping source channel blocks attribution. Multiple target
bursts may match a single source burst. No extrapolation across a source
carrier gap is attempted without durable capture-session information.
No audio routing or metadata publication is changed.
