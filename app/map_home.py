"""Where the search map opens before any search: the area of the clinic's own placed offices (docs/map.md).

`home_box(points)` is the box that holds the offices, leaving out far-off strays, with a little margin:

1. The offices are put in square cells, from about 15 km a side upward (0.125 degrees, doubling up to 16 degrees).
   Offices in touching cells form one group.
2. At the smallest cell size at which one group holds most of the offices (all but a tenth; from three offices on,
   all but one at least), that group is the area:
   an office far from the rest (another state, a typo'd ZIP) is left out, and where the offices lie in a few
   places, the cells grow until the place holding most of them is one group.
3. Offices near that group come back in: any within the group's own size of its box (at least `NEAR` degrees)
   on each side, so a few offices in the next town (Madison beside Milwaukee) stay in view; only offices far from
   the rest (Miami beside Milwaukee) are strays.
4. When no group ever holds that many (offices spread evenly over the country), the box holds them all.

A margin of `MARGIN` (10%) of the box's own size, at least `MIN_MARGIN` degrees, is added on every side, so the
outermost offices do not sit on the edge. Pure: no database, no network.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Optional

Box = tuple[tuple[float, float], tuple[float, float]]  # ((west, south), (east, north))

MOST = 0.9  # what "most of them" means: all but a tenth (n // 10)
CELLS = (0.125, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
MARGIN = 0.1
MIN_MARGIN = 0.02
NEAR = 0.5


def _groups(points: list[tuple[float, float]], size: float) -> list[list[tuple[float, float]]]:
    """The offices in groups of touching cells of `size` degrees, largest first."""
    cells: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for lat, lon in points:
        cells.setdefault((math.floor(lon / size), math.floor(lat / size)), []).append((lat, lon))
    seen: set[tuple[int, int]] = set()
    groups = []
    for start in cells:
        if start in seen:
            continue
        seen.add(start)
        todo, members = [start], []
        while todo:
            x, y = todo.pop()
            members.extend(cells[(x, y)])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    near = (x + dx, y + dy)
                    if near in cells and near not in seen:
                        seen.add(near)
                        todo.append(near)
        groups.append(members)
    return sorted(groups, key=len, reverse=True)


def _with_near(group: list[tuple[float, float]], points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The group and every office within the group's own size of its box (at least NEAR degrees) on each side."""
    south, north = min(p[0] for p in group), max(p[0] for p in group)
    west, east = min(p[1] for p in group), max(p[1] for p in group)
    dy, dx = max(north - south, NEAR), max(east - west, NEAR)
    return [p for p in points if south - dy <= p[0] <= north + dy and west - dx <= p[1] <= east + dx]


def _box(points: list[tuple[float, float]]) -> Box:
    south = min(p[0] for p in points)
    north = max(p[0] for p in points)
    west = min(p[1] for p in points)
    east = max(p[1] for p in points)
    dx = max((east - west) * MARGIN, MIN_MARGIN)
    dy = max((north - south) * MARGIN, MIN_MARGIN)
    return ((round(max(west - dx, -180.0), 4), round(max(south - dy, -90.0), 4)),
            (round(min(east + dx, 180.0), 4), round(min(north + dy, 90.0), 4)))


def home_box(points: Iterable[tuple[float, float]]) -> Optional[Box]:
    """The area of the offices at `points` ((lat, lon) pairs), as `((west, south), (east, north))`; None for none."""
    pts = [(float(lat), float(lon)) for lat, lon in points
           if lat is not None and lon is not None and math.isfinite(lat) and math.isfinite(lon)]
    if not pts:
        return None
    # Most of them: all but a tenth, and from three offices on, at least one may be a stray.
    n = len(pts)
    need = n - (max(1, n // 10) if n >= 3 else 0)
    for size in CELLS:
        largest = _groups(pts, size)[0]
        if len(largest) >= need:
            return _box(_with_near(largest, pts))
    return _box(pts)


__all__ = ["home_box"]
