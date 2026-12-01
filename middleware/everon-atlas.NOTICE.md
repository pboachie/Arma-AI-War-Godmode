# Everon terrain atlas

Everon is a fictional Arma Reforger terrain by Bohemia Interactive a.s. This is community data for the AI War
middleware, not a Bohemia Interactive product.

`everon-atlas.json` (atlas schema 2) lists candidate positions, roads, bases, stock patrol spawn points, razor-wire
positions and map labels of Everon. It was generated offline by a private, deterministic script from game files
the terrain studies had already decoded: the decoded heightmap and road splines of the base world, the decoded
production worlds and their composition prefabs, and the two planner seeds derived from the same files. No
position comes from memory or from a third-party map.

Method:

- Coordinates are Enfusion world metres (x east, y height, z north), rounded to 0.1 m.
- Roads: spline control points densified to 5 m and joined at ends, crossings and small gaps; shortest paths
  are by class-weighted cost, distances in metres along the path. Axes: Everon keeps the seed's axes; Arland
  groups the paths from each start to every base, the relay, the depots and the land map labels. A road stretch
  several axes share belongs to the first in priority order; a site's axis is the axis owning the road stretch
  nearest to it, the same rule as the corridor candidates.
- Base and stock patrol point ids: the game's site census rule (`base_` plus the entity name, `base_<x>_<z>`
  or `nsp_<x>_<z>` in whole metres for an unnamed entity) over the raw world coordinates.
- Corridor candidates: one every 50 m of road along every axis out to 2,500 m, offset 15 to 60 m to the side
  with the best ground (clear of razor wire and stock patrol points first, then relief within 300 m, then cover).
- Razor wire: every entity of the production worlds whose prefab carries the special-collision component
  (seven wire prefabs), expanded through its composition prefabs with the instance yaw (a yaw-only transform
  checked against wire positions measured on a dedicated server at the authored Everon posts: within 0.1 m).
- Stock patrol spawn points: the production worlds' ambient patrol spawn points, expanded the same way.
- Rows the project keeps private are left out: Relay Rush points, side-operation sites, production hand
  placements, AI War placements that are not stock positions, and every candidate within 5 m of a Relay Rush
  point or a side-operation site. Stock game data (patrol spawn points, razor wire, map labels, bases and
  candidates on stock positions) stays even where a private point lies near it. Operators install the
  private data separately.
- Every position is a prior only. The game validates each one before any use.

Sources: Arma Reforger game files decoded on 2026-11-30 (the Everon base world: terrain heights, road
splines and its entities; the production scenario worlds: AI War - Everon and AI War - Relay Rush layers; the composition and prop prefabs they
instance) and the planner seeds derived from them. Input set SHA-256 `f6dc16fe4d30fd8b3b0cdeffdad6fd4629d200e25c5502c50c14dcb1ce457338`, seed SHA-256 `f836181e29d5a58e23c903482ffe87b74219e09974420b9ee080ecf137fc59c9`.

Bounds: x 0.0 to 12800.0, z 0.0 to 12800.0.

Contents: 274 sites, 178 corridor candidates, 53 razor-wire points, 37 stock patrol spawn points, 13 bases,
24 patrol loops, 11 objectives, 117 packages, 52 map labels, 16 guidance anchors.

`guidance_anchors` is a frozen copy of the place coordinates in `terrain_maps.py`, which come from
Bewilderbeest (Nick Ludlam)'s EnfusionMapMaker locations (see the co-located map notice).

Licence: the data is derived from Arma Reforger game files and is distributed under the
[Arma Public License Share Alike (APL-SA)](https://www.bohemia.net/en/licenses/arma-public-license-share-alike).
The repository's software licence does not relicense this material.

JSON SHA-256 `58e15bc5cd312c2f19495e1ad063f9fecf3581ac118576579ef1278495b7d128`.
Content digest (`digest` field) `59b76cdef94a81f7a8e2d18129fa8314205c5c0745b469de2e677186986987c3`.
