"""Calibrated, north-up dashboard profiles. Image routes are fixed allowlist entries."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TerrainMap:
    id: str
    name: str
    extent: tuple[float, float, float, float]
    grid_m: int
    places: tuple[tuple[str, float, float], ...]
    image: str | None = None
    image_extent: tuple[float, float, float, float] | None = None
    image_type: str = "image/jpeg"
    image_style: str = "satellite"

    def describe(self) -> dict:
        axes = ("min_x", "min_z", "max_x", "max_z")
        return {
            "id": self.id, "name": self.name,
            "bounds": dict(zip(axes, self.extent)), "grid_m": self.grid_m,
            "places": self.places,
            "image_bounds": dict(zip(axes, self.image_extent or self.extent)) if self.image else None,
            "image_type": self.image_type if self.image else None,
            "image_style": self.image_style if self.image else None,
        }


# See the co-located map notices for source, license and calibration.
TERRAINS = {
    "everon": TerrainMap("everon", "Everon", (0, 0, 12800, 12800), 1000, (
        ("Everon Airport", 4893.46, 11800.709), ("Saint-Philippe", 4500.872, 10776.053),
        ("Meaux", 4517.52, 9467.668), ("Tyrone", 4948.837, 9075.68),
        ("Gravette", 4128.282, 7792.364), ("Montignac", 4775.641, 7086.945),
        ("Entre-Deux", 5760.571, 7061.821), ("Lamentin", 1281.055, 5946.839),
        ("Villeneuve", 2847.008, 6339.848), ("Provins", 5488.17, 6083.411),
        ("Chotain", 7087.74, 6011.904), ("Figari", 5256.366, 5341.263),
        ("Levie", 7456.592, 4737.094), ("Morton", 5137.254, 4009.941),
        ("Durras", 8826.12, 2746.123), ("Saint-Pierre", 9689.432, 1558.166),
    ), "everon-map.jpg"),
    "arland": TerrainMap("arland", "Arland", (0, 0, 4096, 4096), 500, (
        ("Beauregard", 3168.79, 2796.257), ("Farm", 2208.907, 2909.468),
        ("Airport Base", 946.642, 2895.52), ("Military Training Base", 1413.433, 1857.548),
        ("Arleville", 2776.831, 1623.51), ("Moss Hill", 2292.761, 1223.622),
        ("Signal Hill", 2506.83, 2267.231),
    ), "arland-map.png", image_type="image/png", image_style="relief"),
}
