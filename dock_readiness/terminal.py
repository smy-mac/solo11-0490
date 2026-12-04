"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
import json
from threading import Event

from . import handover
from .cargo import CargoLedger, Freight, Visit, text
from .fleet import Fleet
from .lifting import LiftLedger
from .models import Status, Window, utc
from .service import Facility, Rejected
from .storage import Floor


def _json(value):
    if isinstance(value, datetime):
        return utc(value).isoformat()
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'unsupported input value: {type(value).__name__}')


class Terminal(Facility):
    """One shared in-process facility; original Facility methods stay available.

    Freight commands are atomic and replay their saved response; failed
    commands leave no partial physical state. Most commands run start to
    finish under the facility lock, exactly as before. ``start_unload``
    instead works in three phases: a short locked read of its own visit's
    records, the support-reaction arithmetic without the lock, and a short
    locked commit that re-checks the load gate against current state and
    writes the destination claim, the handling lease and the lift record
    together. A failed commit undoes only that request's own partial
    allocations, so docks sharing no resources accept lifts independently.
    State lasts for this Terminal instance, just as original reservations do.
    """

    _COMMANDS = frozenset({
        'open_visit', 'scan', 'shortage', 'retain', 'inspect_cargo', 'close_zone',
        'reopen_zone', 'inspect_mobile', 'start_unload', 'pause_unload',
        'reassign_unload', 'redirect_unload', 'finish_unload', 'return_unload',
        'relocate', 'acknowledge', 'sign_handover', 'reopen_handover', 'clear_bay', 'depart',
    })

    _ROLLBACK = ('_cargo', '_floor', '_fleet', '_lifts', '_reservations',
                 '_occupied', '_last_completion')

    def __init__(self, docks, zones, units, operators):
        super().__init__(docks)
        self._cargo = CargoLedger()
        self._floor = Floor(zones)
        self._fleet = Fleet(tuple(units), tuple(operators))
        self._lifts = LiftLedger()
        self._requests = {}
        self._inflight = {}

    def perform(self, action, request_id, **arguments):
        text(request_id, 'request ID')
        if action not in self._COMMANDS:
            raise ValueError('unknown freight command')
        payload = json.dumps(arguments, default=_json, sort_keys=True, allow_nan=False)
        while True:
            with self._lock:
                previous = self._requests.get(request_id)
                if previous is not None:
                    if previous[:2] != (action, payload):
                        raise Rejected('request_conflict')
                    return deepcopy(previous[2])
                running = self._inflight.get(request_id)
                if running is None:
                    event = Event()
                    self._inflight[request_id] = (action, payload, event)
                    break
                if running[:2] != (action, payload):
                    raise Rejected('request_conflict')
            # An identical request is already executing; wait for its record
            # without holding the lock, then replay or retry as the executor.
            running[2].wait()
        try:
            result = self._execute(action, arguments)
        except BaseException:
            with self._lock:
                self._inflight.pop(request_id, None)
                event.set()
            raise
        with self._lock:
            self._inflight.pop(request_id, None)
            self._requests[request_id] = (action, payload, deepcopy(result))
            event.set()
            return deepcopy(result)

    def _execute(self, action, arguments):
        if action == 'start_unload':
            # Locks only around the short read and commit phases; the support
            # calculation in between runs without the facility lock.
            return self._do_start_unload(**arguments)
        with self._lock:
            before = {name: deepcopy(getattr(self, name)) for name in self._ROLLBACK}
            try:
                result = getattr(self, '_do_' + action)(**arguments)
            except BaseException:
                for name, value in before.items():
                    setattr(self, name, value)
                raise
            return result

    def _at(self, visit_id, at, working=True):
        at = utc(at)
        visit = self._cargo.visit(visit_id, working)
        if at < visit.last_action:
            raise Rejected('freight_action_before_previous_action')
        visit.last_action = at
        return visit, at

    def _freight(self, visit):
        return [self._cargo.freight[key] for key in visit.cargo_ids]

    def _movements(self, visit):
        return [move for move in self._lifts.movements.values() if move.visit_id == visit.id]

    def _ready_at(self, visit, at):
        booking = self.get(visit.reservation_id)
        if booking.status is not Status.OCCUPIED:
            raise Rejected('vehicle_no_longer_occupies_dock')
        decision = self._assess(booking.dock_id, booking.task,
                                Window(at, at + timedelta(microseconds=1)), at)
        if not decision.ready:
            raise Rejected(*decision.issues)

    def _check_supports(self, visit, cargo):
        result = visit.profile.reactions(cargo)
        if result['issues']:
            raise Rejected(*result['issues'])
        return result

    def _on_vehicle(self, visit):
        return [row.cargo for row in self._freight(visit)
                if row.state in ('on_vehicle', 'retained')]

    def _do_open_visit(self, reservation_id, visit_id, vehicle_id, driver_id,
                       expected_seal, observed_seal, profile, cargo, at):
        at = utc(at)
        booking = self.get(reservation_id)
        if booking.status is not Status.OCCUPIED or at < booking.arrived_at:
            raise Rejected('visit_requires_arrived_vehicle')
        if visit_id in self._cargo.visits:
            raise ValueError('visit ID already exists')
        if any(visit.reservation_id == reservation_id for visit in self._cargo.visits.values()):
            raise ValueError('reservation already has a freight visit')
        if any(visit.vehicle_id == vehicle_id and visit.state != 'departed'
               for visit in self._cargo.visits.values()):
            raise Rejected('vehicle_already_at_another_dock')
        cargo = tuple(cargo)
        if not cargo or len({item.id for item in cargo}) != len(cargo):
            raise ValueError('manifest requires distinct cargo IDs')
        if profile.length_mm > booking.task.length * 1000:
            raise ValueError('vehicle profile exceeds reserved envelope')
        if profile.tare_kg + sum(item.mass_kg for item in cargo) > booking.task.mass:
            raise ValueError('manifest gross mass exceeds the reserved vehicle mass')
        for item in cargo:
            if item.id in self._cargo.freight:
                raise ValueError('cargo ID is already registered')
            if item.position_mm > profile.length_mm:
                raise ValueError('cargo lies outside the vehicle deck')
        visit = Visit(text(visit_id), reservation_id, text(vehicle_id), text(driver_id),
                      text(expected_seal), text(observed_seal), tuple(item.id for item in cargo),
                      profile, last_action=at)
        if expected_seal != observed_seal:
            visit.discrepancies['seal'] = dict(kind='seal', expected=expected_seal,
                                               observed=observed_seal, acknowledgement=None)
        self._cargo.visits[visit_id] = visit
        for item in cargo:
            self._cargo.freight[item.id] = Freight(item, visit_id)
        return self.visit_status(visit_id)

    def _do_scan(self, visit_id, item_id, evidence, at):
        self._at(visit_id, at)
        return self._cargo.scan(visit_id, item_id, evidence)

    def _do_shortage(self, visit_id, item_id, evidence, at):
        self._at(visit_id, at)
        return self._cargo.shortage(visit_id, item_id, evidence)

    def _do_retain(self, visit_id, item_id, reason, at):
        self._at(visit_id, at)
        return self._cargo.retain(visit_id, item_id, reason)

    def _do_inspect_cargo(self, visit_id, item_id, passed, observation, at):
        self._at(visit_id, at)
        return self._cargo.inspect(visit_id, item_id, passed, observation)

    def _do_close_zone(self, zone_id, reason):
        self._floor.close_zone(zone_id, reason)
        return self.zone_status(zone_id)

    def _do_reopen_zone(self, zone_id, evidence):
        self._floor.reopen_zone(zone_id, evidence)
        return self.zone_status(zone_id)

    def _do_inspect_mobile(self, unit_id, at, expires, passed, evidence):
        self._fleet.inspect(unit_id, at, expires, passed, evidence)
        return dict(unit=unit_id, at=utc(at), passed=passed)

    def _unload_gate(self, visit_id, item_id, at):
        """Lift preconditions, checked both when preparing and when committing.

        Runs under the facility lock and reads only this visit's records plus
        the shared ledgers' current values; nothing is copied or expanded.
        Returns the visit, the freight row and the on-vehicle cargo list.
        """
        visit = self._cargo.visit(visit_id)
        if at < visit.last_action:
            raise Rejected('freight_action_before_previous_action')
        self._ready_at(visit, at)
        freight = self._cargo.item(visit_id, item_id)
        rows = [self._cargo.freight[key] for key in visit.cargo_ids]
        if any(row.state == 'declared' for row in rows):
            raise Rejected('count_entire_manifest_before_lifting')
        if freight.state != 'on_vehicle':
            raise Rejected('cargo_is_not_available_on_vehicle')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        current = [row.cargo for row in rows if row.state in ('on_vehicle', 'retained')]
        return visit, freight, current

    def _do_start_unload(self, visit_id, item_id, movement_id, destination,
                         unit_id, operator_id, at):
        at = utc(at)
        # Prepare: gather this visit's own records under the lock. Unrelated
        # visits and their freight are neither copied nor expanded for this.
        with self._lock:
            visit, freight, current = self._unload_gate(visit_id, item_id, at)
            prepared = frozenset(item.id for item in current)
        # The support arithmetic runs without the facility lock on immutable
        # cargo values, so docks sharing no resources keep accepting work.
        self._check_supports(visit, current)
        after = self._check_supports(visit, [item for item in current if item.id != item_id])
        # Commit against current state under the lock; undo only this
        # request's own partial allocations if a step fails.
        with self._lock:
            visit, freight, current = self._unload_gate(visit_id, item_id, at)
            if frozenset(item.id for item in current) != prepared:
                raise Rejected('vehicle_load_changed_while_preparing_lift')
            self._floor.claim(movement_id, destination, freight.cargo)
            try:
                self._fleet.acquire(movement_id, unit_id, operator_id, freight.cargo.mass_kg, at)
                try:
                    move = self._lifts.start(movement_id, visit_id, item_id, destination, at)
                except BaseException:
                    self._fleet.release(movement_id)
                    raise
            except BaseException:
                self._floor.release_claim(movement_id)
                raise
            freight.state, freight.location = 'in_motion', f'movement:{movement_id}'
            visit.last_action = at
            return dict(movement=move.snapshot(), remaining_vehicle=after)

    def _movement(self, movement_id, at):
        move = self._lifts.movements[movement_id]
        visit, at = self._at(move.visit_id, at)
        if move.state not in ('lifting', 'paused'):
            raise Rejected('movement_is_already_resolved')
        freight = self._cargo.item(visit.id, move.item_id)
        return move, visit, freight, at

    def _do_pause_unload(self, movement_id, reason, at):
        move, visit, freight, at = self._movement(movement_id, at)
        return self._lifts.pause(movement_id, at, reason)

    def _do_reassign_unload(self, movement_id, unit_id, operator_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_resource_reassignment')
        self._fleet.reassign(movement_id, unit_id, operator_id, freight.cargo.mass_kg, at)
        move.events.append(dict(action='reassign', at=at, unit=unit_id,
                                operator=operator_id, evidence=text(evidence)))
        return move.snapshot()

    def _do_redirect_unload(self, movement_id, destination, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_destination_change')
        self._floor.release_claim(movement_id)
        self._floor.claim(movement_id, destination, freight.cargo)
        move.destination = destination
        move.events.append(dict(action='redirect', at=at, destination=destination,
                                evidence=text(evidence)))
        return move.snapshot()

    def _do_finish_unload(self, movement_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, freight.cargo.mass_kg, at)
        zone = self._floor.land(movement_id)
        freight.state, freight.location = 'on_floor', f'zone:{zone}'
        self._lifts.close(movement_id, at, 'landed', evidence)
        self._fleet.release(movement_id)
        return freight.snapshot()

    def _do_return_unload(self, movement_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, freight.cargo.mass_kg, at)
        self._check_supports(visit, self._on_vehicle(visit) + [freight.cargo])
        self._floor.release_claim(movement_id)
        freight.state, freight.location = 'on_vehicle', 'vehicle'
        self._lifts.close(movement_id, at, 'returned_to_vehicle', evidence)
        self._fleet.release(movement_id)
        return freight.snapshot()

    def _do_relocate(self, visit_id, item_id, destination, evidence, at):
        self._at(visit_id, at)
        freight = self._cargo.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('relocation_requires_landed_cargo')
        self._floor.relocate(item_id, destination)
        freight.location = f'zone:{destination}'
        freight.observations.append(dict(relocated_to=destination, evidence=text(evidence), at=utc(at)))
        return freight.snapshot()

    def _do_acknowledge(self, visit_id, difference, driver_id, receiver_id, explanation, at):
        visit, at = self._at(visit_id, at)
        return handover.acknowledge(visit, difference, driver_id, receiver_id, explanation)

    def _do_sign_handover(self, visit_id, driver_id, receiver_id, at):
        visit, at = self._at(visit_id, at)
        return handover.sign(visit, self._freight(visit), self._movements(visit),
                             driver_id, receiver_id, at)

    def _do_reopen_handover(self, visit_id, reason, at):
        visit, at = self._at(visit_id, at, working=False)
        return handover.reopen(visit, at, reason)

    def _do_clear_bay(self, visit_id, witness, evidence, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state != 'signed' or visit.bay_clear is not None:
            raise Rejected('bay_clearance_requires_signed_handover')
        if witness == visit.driver_id:
            raise Rejected('bay_clearance_requires_terminal_witness')
        visit.bay_clear = dict(witness=text(witness), evidence=text(evidence), at=at)
        return dict(visit.bay_clear)

    def _do_depart(self, visit_id, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state != 'signed' or visit.bay_clear is None:
            raise Rejected('departure_requires_handover_and_bay_clearance')
        self._check_supports(visit, self._on_vehicle(visit))
        booking = super().complete(visit.reservation_id, at)
        visit.state = 'departed'
        return dict(visit_id=visit.id, vehicle=visit.vehicle_id, departed_at=at,
                    reservation=asdict(booking), receipt=deepcopy(visit.handovers[-1]))

    def complete(self, reservation_id, at):
        with self._lock:
            if any(visit.reservation_id == reservation_id and visit.state != 'departed'
                   for visit in self._cargo.visits.values()):
                raise Rejected('freight_visit_requires_vehicle_departure')
            return super().complete(reservation_id, at)

    def visit_status(self, visit_id):
        with self._lock:
            visit = self._cargo.visit(visit_id, working=False)
            return deepcopy(dict(visit=asdict(visit),
                                  cargo=[row.snapshot() for row in self._freight(visit)],
                                  movements=[move.snapshot() for move in self._movements(visit)],
                                  vehicle=visit.profile.reactions(self._on_vehicle(visit))))

    def zone_status(self, zone_id):
        with self._lock:
            return deepcopy(self._floor.snapshot(zone_id))

    def handling_status(self):
        with self._lock:
            return deepcopy(self._fleet.leases)

    def available_cargo(self, zone_id=None):
        with self._lock:
            if zone_id is not None:
                self._floor.zones[zone_id]
            return [row.snapshot() for row in self._cargo.freight.values()
                    if row.state == 'accepted'
                    and row.cargo.id in self._floor.placements
                    and (zone := self._floor.placements[row.cargo.id]['zone']) not in self._floor.closed
                    and (zone_id is None or zone_id == zone)]
