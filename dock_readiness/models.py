"""Values used by the dock readiness service."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from math import isfinite


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timestamps must include a timezone")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    def __post_init__(self):
        object.__setattr__(self, 'start', utc(self.start))
        object.__setattr__(self, 'end', utc(self.end))
        if self.start >= self.end:
            raise ValueError("window must have positive duration")

    def overlaps(self, other: 'Window') -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class Envelope:
    """Length, width and height in metres, mass in kilograms."""

    length: float
    width: float
    height: float
    mass: float

    def __post_init__(self):
        quantities = (self.length, self.width, self.height, self.mass)
        if any(not isfinite(value) or value <= 0 for value in quantities):
            raise ValueError("dimensions and mass must be finite and positive")


@dataclass(frozen=True)
class Dock:
    id: str
    limits: Envelope
    equipment: frozenset[str]

    def __post_init__(self):
        object.__setattr__(self, 'equipment', frozenset(self.equipment))


@dataclass(frozen=True)
class Inspection:
    dock_id: str
    equipment_id: str
    validity: Window
    passed: bool | None

    def __post_init__(self):
        if self.passed is not None and not isinstance(self.passed, bool):
            raise ValueError("inspection outcome must be true, false or unknown")


@dataclass(frozen=True)
class Assessment:
    issues: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.issues


class Status(str, Enum):
    RESERVED = 'reserved'
    OCCUPIED = 'occupied'
    COMPLETED = 'completed'
    CANCELLED = 'cancelled'


@dataclass(frozen=True)
class Reservation:
    id: str
    dock_id: str
    window: Window
    task: Envelope
    status: Status = Status.RESERVED
    arrived_at: datetime | None = None
    completed_at: datetime | None = None
