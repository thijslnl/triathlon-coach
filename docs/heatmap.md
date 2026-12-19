# The heatmap

Back to the [README](../README.md).

Our own Strava-like heatmap of all GPS tracks
([tricoach/heatmap.py](../tricoach/heatmap.py), tab **🗺️ Heatmap**). Not a training
analysis, so transport rides do count here: it is about where you go, not about
the training stimulus.

**Line density, not point density.** This is the whole trick. The watch logs every
second, so where you go slowly (traffic lights, a climb, waiting at a crossing)
the points pile up. A heatmap that counts raw GPS points lights up there although
you did not go there more often: on our own data a single standstill reaches
**320 points in one grid cell**, while a route ridden ten times reaches 10. The
traffic light would then be brighter than the daily commute, which is exactly
wrong. That is why every track is **resampled to points at a fixed distance**
before counting (every 10 m, interpolating between the logged points). Every metre
ridden then weighs the same; ten minutes of standing still gives one point. Jumps
of more than 500 m (pause, car ride) are not bridged, so no dead straight ghost
lines appear.

After that the number of **passes** per grid cell (20 m by default) is counted:
consecutive points in the same cell within one track count as one pass, a later
return as a new one. That way the angle at which you cross a cell no longer
matters either.

**Colour scale.** From dull dark red (one pass) via orange and yellow to white,
and never linear, because one daily route would otherwise flatten everything else
to just above black. Two scales that answer different questions:

| Scale | What you see |
|---|---|
| logarithmic (default) | the proportions between counts stay recognisable; a route ridden ten times is clearly brighter than one ridden twice |
| percentile | everything you did more than once jumps far up; answers "where do I go more than once", at the cost of the distinction at the top |

**Cache.** The coordinates come from the original FIT files in `uploads/` (the
`records` table stores no positions). FIT stores positions in *semicircles*:
`degrees = semicircles × 180 / 2³¹`. The resampled points go into `track_points`,
with one row per activity in `track_extract`, also for sessions **without** GPS, so
that a pool session or virtual ride is not opened again on every render. Each FIT
file is therefore parsed once; opening the tab only updates new activities.

**Initial view.** The map opens on the area that holds at least 90% of your grid
cells, not on the full bounding box: a single run abroad would otherwise zoom the
map out to country level and turn your own surroundings into a speck. Those distant
routes are still there: they only fall outside the initial view, and zooming out
brings them back (the UI reports how many cells that is). Trimming quantiles
symmetrically works badly there: if a distant group is just above the allowed
fraction, the boundary ends up in the middle of it and the map stays zoomed out just
as far. That is why `view_bounds` at each step pulls in the edge that gains the most
map width per cell given up: a compact distant group disappears in one go, while an
evenly spread distribution largely stays in view.

**Privacy.** Tracks start and end at the front door. The privacy zone (adjustable
centre, 400 m radius by default) leaves out points inside it and is on by default;
the routes simply continue up to the edge of the zone. The centre is stored in
`data/heatmap_privacy.json` and **not** in config.yaml: the centre *is* the home
address and therefore belongs in `data/`, which never goes into git. If nothing has been saved yet, the zone uses an
estimate from the median of all starting points.

The map background is CartoDB Dark Matter (free, no API key) via pydeck; the
required attribution (OpenStreetMap contributors and CARTO) is shown below the map
in the UI.
