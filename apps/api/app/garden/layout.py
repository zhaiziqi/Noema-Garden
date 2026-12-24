"""Semantic garden placement: stable trait anchors, optional semantic neighbours."""

from __future__ import annotations

import json
import math
from typing import Literal, Protocol, Sequence

from app.genome.mapping import SeededRandom

GARDEN_RADIUS = 15.0
MIN_DISTANCE = 2.8
R_INNER = 3.5
Point = tuple[float, float]


class HasTraits(Protocol):
    warmth: float
    valence: float
    hope: float
    calm: float
    energy: float


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _clamp01(v: float) -> float:
    if v != v:  # NaN
        return 0.5
    return max(0.0, min(1.0, float(v)))


def ideal_polar(traits: HasTraits, seed: int) -> tuple[float, float]:
    """Return (angle_rad, radius) for the thought's semantic ideal."""
    rng = SeededRandom(seed ^ 0x5EED)

    warmth = _clamp01(traits.warmth)
    valence = _clamp01(traits.valence)
    hope = _clamp01(traits.hope)
    calm = _clamp01(traits.calm)
    energy = _clamp01(traits.energy)

    angle = (0.55 * warmth + 0.45 * valence) * math.tau
    angle += (rng.next() - 0.5) * 0.55

    outward = 0.45 * calm + 0.35 * (1.0 - energy) + 0.2 * (1.0 - hope)
    inward = hope
    t = _clamp01(0.15 + outward * 0.75 - inward * 0.35)
    radius = R_INNER + t * (GARDEN_RADIUS - R_INNER)
    radius += (rng.next() - 0.5) * 0.6
    radius = max(R_INNER, min(GARDEN_RADIUS, radius))

    return angle, radius


def _polar_to_xz(angle: float, radius: float) -> tuple[float, float]:
    return (math.cos(angle) * radius, math.sin(angle) * radius)


class _GardenSpace:
    """Keep earlier plants fixed. Search a hexagonal grid only on collision."""

    # A small margin keeps rounded grid neighbours at least MIN_DISTANCE apart.
    step = MIN_DISTANCE + 0.001

    def __init__(self, occupied: Sequence[Point] = ()) -> None:
        self.occupied = list(occupied)
        self.radius = GARDEN_RADIUS
        self.vacancies = self._open_grid()

    def _fits(self, point: Point) -> bool:
        return all(_dist(point, p) >= MIN_DISTANCE for p in self.occupied)

    def _open_grid(self) -> list[Point]:
        dz = self.step * math.sqrt(3) / 2
        extent = math.ceil(self.radius / dz)
        vacancies = []
        for row in range(-extent, extent + 1):
            for col in range(-extent, extent + 1):
                x = (col + (row % 2) * 0.5) * self.step
                point = (round(x, 4), round(row * dz, 4))
                if R_INNER <= math.hypot(*point) <= self.radius and self._fits(point):
                    vacancies.append(point)
        return vacancies

    def place(self, ideal: Point) -> Point:
        target = (round(ideal[0], 4), round(ideal[1], 4))
        if not self._fits(target):
            while not self.vacancies:
                self.radius += self.step
                self.vacancies = self._open_grid()
            target = min(self.vacancies, key=lambda p: _dist(p, ideal))
        self.occupied.append(target)
        self.vacancies = [
            p for p in self.vacancies if _dist(target, p) >= MIN_DISTANCE
        ]
        return target


def find_open_position(
    occupied: list[Point],
    seed: int,
    traits: HasTraits,
) -> Point:
    """Place a new plant near its trait ideal without moving existing ones."""
    return _GardenSpace(occupied).place(_polar_to_xz(*ideal_polar(traits, seed)))


def valid_embedding(data: object) -> list[float] | None:
    if not isinstance(data, list) or len(data) < 2:
        return None
    if not all(type(v) in (int, float) for v in data):
        return None
    try:
        length = math.hypot(*data)
    except OverflowError:
        return None
    if not math.isfinite(length) or length < 1e-12:
        return None
    return [float(v) for v in data]


def parse_embedding(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    try:
        return valid_embedding(json.loads(raw))
    except (TypeError, ValueError):
        return None


def dump_embedding(vec: list[float] | None) -> str | None:
    data = valid_embedding(vec)
    return json.dumps(data) if data else None


Item = tuple[int, HasTraits, list[float] | None]
LayoutMode = Literal["traits", "semantic"]


def _near_neighbour(
    angle: float,
    radius: float,
    unit: list[float],
    group: list[tuple[int, list[float], Point]],
) -> Point:
    similarity, (x, z) = max(
        (
            (sum(a * b for a, b in zip(unit, vec)), anchor)
            for _, vec, anchor in group
        ),
        key=lambda pair: pair[0],
    )
    # Compress small cosine distances so paraphrases stay within a few steps
    # of each other even at the rim. Traits choose the side and bias the radius.
    similarity = _clamp01(similarity)
    near_angle = math.atan2(z, x)
    side = math.sin(angle - near_angle)
    gap = math.pi * (1 - similarity) ** 2
    angle = near_angle + math.copysign(gap, side)
    radius += similarity * (math.hypot(x, z) - radius)
    return _polar_to_xz(angle, radius)


def layout_with_modes(
    items: Sequence[Item],
    models: Sequence[str | None],
    *,
    fixed: Sequence[Point] = (),
) -> list[tuple[Point, LayoutMode]]:
    """Place only the suffix after fixed. Explicit rearrangement starts empty.

    The oldest member anchors each compatible group. Missing or incompatible
    vectors follow their own traits without disabling the remaining groups.
    """
    space = _GardenSpace(fixed)
    groups: dict[tuple[str | None, int], list[tuple[int, list[float], Point]]] = {}
    result: list[tuple[Point, LayoutMode]] = []

    for i, ((seed, traits, raw), model) in enumerate(zip(items, models, strict=True)):
        vector = valid_embedding(raw)
        length = math.hypot(*vector) if vector else 0
        unit = [v / length for v in vector] if vector else []
        group = groups.setdefault((model, len(unit)), []) if unit else []
        if i < len(fixed):
            point = fixed[i]
        else:
            angle, radius = ideal_polar(traits, seed)
            target = (
                _near_neighbour(angle, radius, unit, group)
                if group else _polar_to_xz(angle, radius)
            )
            point = space.place(target)
        if len(group) == 1:
            first = group[0][0]
            result[first] = (result[first][0], "semantic")
        result.append((point, "semantic" if group else "traits"))
        if unit:
            group.append((i, unit, point))
    return result


def layout_garden(items: Sequence[Item]) -> list[Point]:
    """Lay out vectors from one embedding model, preserving creation order."""
    return [point for point, _ in layout_with_modes(items, [None] * len(items))]
