"""Actual lift stages and two-support vehicle reactions; no unload-order planner."""

from dataclasses import asdict, dataclass, field
from fractions import Fraction

from .cargo import positive, text


@dataclass(frozen=True)
class VehicleProfile:
    length_mm: int
    tare_kg: int
    tare_center_mm: int
    front_support_mm: int
    rear_support_mm: int
    front_limit_kg: int
    rear_limit_kg: int

    def __post_init__(self):
        for name in ('length_mm', 'tare_kg', 'front_limit_kg', 'rear_limit_kg'):
            positive(getattr(self, name), name)
        for name in ('tare_center_mm', 'front_support_mm', 'rear_support_mm'):
            if type(getattr(self, name)) is not int:
                raise ValueError('vehicle coordinates must be integer millimetres')
        if not 0 <= self.front_support_mm < self.rear_support_mm <= self.length_mm:
            raise ValueError('invalid support coordinates')
        if not 0 <= self.tare_center_mm <= self.length_mm:
            raise ValueError('invalid tare center')

    def reactions(self, cargo):
        cargo = tuple(cargo)
        if any(item.position_mm > self.length_mm for item in cargo):
            raise ValueError('cargo lies outside the vehicle deck')
        mass = self.tare_kg + sum(item.mass_kg for item in cargo)
        moment = self.tare_kg * self.tare_center_mm + sum(
            item.mass_kg * item.position_mm for item in cargo)
        rear = Fraction(moment - mass * self.front_support_mm,
                        self.rear_support_mm - self.front_support_mm)
        front = mass - rear
        issues = []
        if front < 0 or rear < 0:
            issues.append('support_lift_off')
        if front > self.front_limit_kg:
            issues.append('front_support_overload')
        if rear > self.rear_limit_kg:
            issues.append('rear_support_overload')
        return dict(front_kg=str(front), rear_kg=str(rear), mass_kg=mass, issues=issues)


@dataclass
class Movement:
    id: str
    visit_id: str
    item_id: str
    destination: str
    started_at: object
    state: str = 'lifting'
    events: list = field(default_factory=list)

    def snapshot(self):
        return asdict(self)


class LiftLedger:
    def __init__(self):
        self.movements = {}

    def start(self, id, visit_id, item_id, destination, at):
        text(id)
        if id in self.movements:
            raise ValueError('movement ID already exists')
        movement = Movement(id, visit_id, item_id, destination, at,
                            events=[dict(action='lift', at=at)])
        self.movements[id] = movement
        return movement

    def pause(self, id, at, reason):
        movement = self.movements[id]
        if movement.state != 'lifting':
            raise ValueError('only an active lift can be paused')
        movement.state = 'paused'
        movement.events.append(dict(action='pause', at=at, reason=text(reason)))
        return movement.snapshot()

    def close(self, id, at, outcome, evidence):
        movement = self.movements[id]
        if movement.state not in ('lifting', 'paused'):
            raise ValueError('movement is already resolved')
        movement.state = outcome
        movement.events.append(dict(action=outcome, at=at, evidence=text(evidence)))
        return movement.snapshot()
