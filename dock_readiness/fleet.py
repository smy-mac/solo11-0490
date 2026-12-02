"""Physical mobile handling units and operators shared across all docks."""

from dataclasses import dataclass

from .cargo import positive, text
from .models import Window, utc


@dataclass(frozen=True)
class MobileUnit:
    id: str
    capacity_kg: int
    qualification: str

    def __post_init__(self):
        text(self.id)
        positive(self.capacity_kg, 'mobile unit capacity')
        text(self.qualification)


@dataclass(frozen=True)
class Operator:
    id: str
    qualifications: frozenset[str]
    shift: Window

    def __post_init__(self):
        text(self.id)
        object.__setattr__(self, 'qualifications', frozenset(self.qualifications))
        if not self.qualifications:
            raise ValueError('operator qualification is required')


class Fleet:
    def __init__(self, units, operators):
        self.units = {unit.id: unit for unit in units}
        self.operators = {operator.id: operator for operator in operators}
        if len(self.units) != len(units) or len(self.operators) != len(operators):
            raise ValueError('duplicate fleet or operator identity')
        self.checks = {}
        self.leases = {}

    def inspect(self, unit_id, at, expires, passed, evidence):
        self.units[unit_id]
        validity = Window(at, expires)
        if type(passed) is not bool:
            raise ValueError('mobile inspection must be true or false')
        check = dict(validity=validity, passed=passed, evidence=text(evidence))
        history = self.checks.setdefault(unit_id, {})
        if validity.start in history and history[validity.start] != check:
            raise ValueError('conflicting mobile inspection')
        history[validity.start] = check

    def eligible(self, unit_id, operator_id, mass_kg, at, own=None):
        at = utc(at)
        unit = self.units[unit_id]
        operator = self.operators[operator_id]
        if unit.capacity_kg < mass_kg:
            raise ValueError('mobile unit overload')
        if unit.qualification not in operator.qualifications:
            raise ValueError('operator is not qualified for this mobile unit')
        if not operator.shift.start <= at < operator.shift.end:
            raise ValueError('operator is outside the recorded shift')
        history = self.checks.get(unit_id, {})
        times = [time for time in history if time <= at]
        if not times:
            raise ValueError('mobile unit has no current inspection')
        check = history[max(times)]
        if not check['passed'] or not at < check['validity'].end:
            raise ValueError('mobile unit is unsafe or inspection expired')
        for key, lease in self.leases.items():
            if key != own and (lease['unit'] == unit_id or lease['operator'] == operator_id):
                raise ValueError('mobile unit or operator is already handling freight')

    def acquire(self, movement_id, unit_id, operator_id, mass_kg, at):
        if movement_id in self.leases:
            raise ValueError('movement already holds handling resources')
        self.eligible(unit_id, operator_id, mass_kg, at)
        self.leases[movement_id] = dict(unit=unit_id, operator=operator_id)

    def check_movement(self, movement_id, mass_kg, at):
        lease = self.leases[movement_id]
        self.eligible(lease['unit'], lease['operator'], mass_kg, at, own=movement_id)

    def reassign(self, movement_id, unit_id, operator_id, mass_kg, at):
        self.leases[movement_id]
        self.eligible(unit_id, operator_id, mass_kg, at, own=movement_id)
        self.leases[movement_id] = dict(unit=unit_id, operator=operator_id)

    def release(self, movement_id):
        del self.leases[movement_id]
