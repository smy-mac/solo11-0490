"""Concurrency acceptance tests for the phased Terminal start_unload.

The acceptance discipline implemented by Terminal: a lift is validated and its
support reactions are computed without the facility-wide lock; the destination
claim, the mobile-unit/operator lease and the lift record are committed
together under the lock against current state. Contention for a unit or
operator is therefore decided at commit time, a lift still being prepared has
no visible footprint, and a failed commit undoes only its own allocations.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import patch

import dock_readiness.terminal as terminal_module
from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Terminal, VehicleProfile, Window, Zone)
from dock_readiness.cargo import Freight, Visit
from dock_readiness.lifting import Movement
from dock_readiness.models import Reservation


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)

DOCKS = ('east', 'west', 'pier', 'gate', 'yard', 'spur')


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class StartUnloadConcurrencyTests(unittest.TestCase):
    def make_terminal(self):
        load = Envelope(10, 3, 4, 10000)
        terminal = Terminal(
            [Dock(dock, load, {'restraint'}) for dock in DOCKS],
            [Zone('north', 5000, 1), Zone('south', 5000, 1), Zone('annex', 5000, 5)],
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(120))),
             Operator('O2', {'lift'}, Window(at(0), at(120)))])
        for dock in DOCKS:
            terminal.record_inspection(Inspection(dock, 'restraint', Window(at(0), at(120)), True))
        for unit in ('F1', 'F2'):
            terminal.perform('inspect_mobile', f'setup-check-{unit}', unit_id=unit, at=at(0),
                             expires=at(120), passed=True, evidence='daily physical check')
        return terminal

    def setUp(self):
        self.terminal = self.make_terminal()
        self.profile = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)

    def cleared_visit(self, terminal, visit_id, dock, cargo=None):
        """Open a visit whose whole manifest is physically scanned on deck."""
        cargo = cargo if cargo is not None else [Cargo(f'{visit_id}-1', 1000, 5000)]
        booking = terminal.reserve(dock, Envelope(10, 3, 4, 10000), Window(at(0), at(60)))
        terminal.arrive(booking.id, at(0))
        terminal.perform('open_visit', f'open-{visit_id}', reservation_id=booking.id,
                         visit_id=visit_id, vehicle_id=f'TRUCK-{visit_id}',
                         driver_id=f'DRIVER-{visit_id}', expected_seal='S', observed_seal='S',
                         profile=self.profile, cargo=cargo, at=at(0))
        for index, item in enumerate(cargo):
            terminal.perform('scan', f'scan-{visit_id}-{index}', visit_id=visit_id,
                             item_id=item.id, evidence='number checked on vehicle', at=at(1))
        return [item.id for item in cargo]

    @staticmethod
    def lift_args(visit_id, item_id, movement_id, destination, unit='F1', operator='O1', minute=2):
        return dict(visit_id=visit_id, item_id=item_id, movement_id=movement_id,
                    destination=destination, unit_id=unit, operator_id=operator, at=at(minute))

    @contextmanager
    def parked_reactions(self, visit_id):
        """Hold one visit's lift inside the support-reaction calculation."""
        entered, release = Event(), Event()
        original = Terminal._check_supports

        def gated(terminal, visit, cargo):
            if visit.id == visit_id and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('parked lift was not released by the test')
            return original(terminal, visit, cargo)

        with patch.object(Terminal, '_check_supports', gated):
            yield entered, release

    def run_lift(self, terminal, request_id, **arguments):
        outcome = {}

        def call():
            try:
                outcome['response'] = terminal.perform('start_unload', request_id, **arguments)
            except Exception as error:  # collected for assertions in the main thread
                outcome['error'] = error

        thread = Thread(target=call)
        thread.start()
        return thread, outcome

    def join(self, thread):
        thread.join(10)
        self.assertFalse(thread.is_alive(), 'worker thread did not finish')

    def three_vehicle_contention(self):
        """甲 parked mid-calculation; 乙 and 丙 submit and finish first.

        Returns (items, outcome_a, outcome_b, outcome_c). 乙 wins F1/O1 at
        commit time, 丙 uses independent F2/O2, and 甲 is refused on resume.
        """
        items = {}
        items['A'] = self.cleared_visit(self.terminal, 'V-A', 'east')[0]
        items['B'] = self.cleared_visit(self.terminal, 'V-B', 'west')[0]
        items['C'] = self.cleared_visit(self.terminal, 'V-C', 'pier')[0]
        with self.parked_reactions('V-A') as (entered, release):
            thread_a, out_a = self.run_lift(self.terminal, 'req-A',
                                            **self.lift_args('V-A', items['A'], 'M-A', 'north'))
            self.assertTrue(entered.wait(10), 'lift A never reached the reaction calculation')
            # 甲 is parked inside the calculation and has produced no records.
            self.assertEqual(self.terminal.visit_status('V-A')['movements'], [])
            self.assertEqual(self.terminal.zone_status('north')['incoming'], [])
            self.assertEqual(self.terminal.handling_status(), {})
            thread_b, out_b = self.run_lift(self.terminal, 'req-B',
                                            **self.lift_args('V-B', items['B'], 'M-B', 'south'))
            thread_c, out_c = self.run_lift(self.terminal, 'req-C',
                                            **self.lift_args('V-C', items['C'], 'M-C', 'annex',
                                                             'F2', 'O2'))
            self.join(thread_b)
            self.join(thread_c)
            # 丙 (and 乙) received their success responses before 甲 resumed.
            self.assertNotIn('error', out_c)
            self.assertEqual(out_c['response']['movement']['state'], 'lifting')
            self.assertEqual(self.terminal.zone_status('annex')['incoming'], [items['C']])
            self.assertEqual(self.terminal.handling_status()['M-C'],
                             {'unit': 'F2', 'operator': 'O2'})
            self.assertNotIn('error', out_b)
            self.assertEqual(out_b['response']['movement']['state'], 'lifting')
            self.assertEqual(self.terminal.zone_status('south')['incoming'], [items['B']])
            self.assertEqual(self.terminal.handling_status()['M-B'],
                             {'unit': 'F1', 'operator': 'O1'})
            release.set()
            self.join(thread_a)
        return items, out_a, out_b, out_c

    def test_unrelated_docks_commit_while_peer_prepares(self):
        items, out_a, _, _ = self.three_vehicle_contention()
        # 甲 resumed and found F1/O1 already leased to 乙's movement.
        self.assertNotIn('response', out_a)
        self.assertIsInstance(out_a['error'], ValueError)
        self.assertIn('mobile unit or operator is already handling freight', str(out_a['error']))
        # 甲's refused commit left nothing behind.
        self.assertEqual(self.terminal.visit_status('V-A')['movements'], [])
        self.assertEqual(self.terminal.zone_status('north')['incoming'], [])
        self.assertEqual(self.terminal.visit_status('V-A')['visit']['last_action'], at(1))
        # The dispatcher sees 乙 and 丙 working; 甲 never started.
        self.assertEqual(set(self.terminal.handling_status()), {'M-B', 'M-C'})

    def test_landing_releases_fleet_and_replay_keeps_landed_state(self):
        items, out_a, out_b, _ = self.three_vehicle_contention()
        self.assertIn('mobile unit or operator is already handling freight', str(out_a['error']))
        # Land 丙 so F2/O2 are idle again for the fourth vehicle.
        self.terminal.perform('finish_unload', 'land-C', movement_id='M-C',
                              evidence='pallet placed and forks clear', at=at(3))
        # Before 乙 lands, its claim already consumes the only pallet space.
        item_e = self.cleared_visit(self.terminal, 'V-E', 'gate')[0]
        with self.assertRaises(ValueError) as caught:
            self.terminal.perform('start_unload', 'req-E',
                                  **self.lift_args('V-E', item_e, 'M-E', 'south', 'F2', 'O2'))
        self.assertIn('storage pallet capacity exceeded', str(caught.exception))
        # 乙 lands: the claim becomes physical occupancy and F1/O1 come back.
        self.terminal.perform('finish_unload', 'land-B', movement_id='M-B',
                              evidence='pallet placed and forks clear', at=at(4))
        with self.assertRaises(ValueError) as caught:
            self.terminal.perform('start_unload', 'req-E',
                                  **self.lift_args('V-E', item_e, 'M-E', 'south', 'F2', 'O2'))
        self.assertIn('storage pallet capacity exceeded', str(caught.exception))
        self.assertEqual(self.terminal.zone_status('south')['physical'], [items['B']])
        # 甲, refused earlier, re-applies for F1/O1 toward its own empty zone
        # under the same request ID and is now accepted.
        response_a = self.terminal.perform('start_unload', 'req-A',
                                           **self.lift_args('V-A', items['A'], 'M-A', 'north'))
        self.assertEqual(response_a['movement']['state'], 'lifting')
        self.assertEqual(self.terminal.zone_status('north')['incoming'], [items['A']])
        self.assertEqual(self.terminal.handling_status()['M-A'], {'unit': 'F1', 'operator': 'O1'})
        # Replaying 乙's original request returns the response from that time...
        replay = self.terminal.perform('start_unload', 'req-B',
                                       **self.lift_args('V-B', items['B'], 'M-B', 'south'))
        self.assertEqual(replay, out_b['response'])
        self.assertEqual(replay['movement']['state'], 'lifting')
        # ...while the movement itself is landed and the replay claimed and
        # leased nothing: no extra pallet space, no equipment taken back.
        self.assertEqual(self.terminal.visit_status('V-B')['movements'][0]['state'], 'landed')
        south = self.terminal.zone_status('south')
        self.assertEqual(south['physical'], [items['B']])
        self.assertEqual(south['incoming'], [])
        self.assertEqual(south['spaces_committed'], 1)
        self.assertEqual(self.terminal.zone_status('north')['incoming'], [items['A']])
        self.assertEqual(set(self.terminal.handling_status()), {'M-A'})

    def test_prepared_lift_rechecks_zone_closure_at_commit(self):
        item = self.cleared_visit(self.terminal, 'V-P', 'east')[0]
        with self.parked_reactions('V-P') as (entered, release):
            thread, out = self.run_lift(self.terminal, 'req-P',
                                        **self.lift_args('V-P', item, 'M-P', 'annex'))
            self.assertTrue(entered.wait(10))
            self.terminal.perform('close_zone', 'close-annex', zone_id='annex',
                                  reason='spill isolation')
            release.set()
            self.join(thread)
        # The destination closed during preparation: no lifting on stale state.
        self.assertNotIn('response', out)
        self.assertIsInstance(out['error'], ValueError)
        self.assertIn('storage zone is closed', str(out['error']))
        self.assertEqual(self.terminal.zone_status('annex')['incoming'], [])
        self.assertEqual(self.terminal.handling_status(), {})
        visit = self.terminal.visit_status('V-P')
        self.assertEqual(visit['movements'], [])
        self.assertEqual(visit['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(visit['visit']['last_action'], at(1))
        # Reopened, the identical request is accepted under the same ID.
        self.terminal.perform('reopen_zone', 'reopen-annex', zone_id='annex',
                              evidence='cleaned and inspected')
        response = self.terminal.perform('start_unload', 'req-P',
                                         **self.lift_args('V-P', item, 'M-P', 'annex'))
        self.assertEqual(response['movement']['state'], 'lifting')

    def test_prepared_lift_rechecks_mobile_inspection_at_commit(self):
        item = self.cleared_visit(self.terminal, 'V-Q', 'east')[0]
        with self.parked_reactions('V-Q') as (entered, release):
            thread, out = self.run_lift(self.terminal, 'req-Q',
                                        **self.lift_args('V-Q', item, 'M-Q', 'annex', minute=10))
            self.assertTrue(entered.wait(10))
            # A check recorded during preparation is in effect at the lift time.
            self.terminal.perform('inspect_mobile', 'check-F1-fail', unit_id='F1', at=at(5),
                                  expires=at(60), passed=False, evidence='leak found')
            release.set()
            self.join(thread)
        self.assertNotIn('response', out)
        self.assertIsInstance(out['error'], ValueError)
        self.assertIn('mobile unit is unsafe or inspection expired', str(out['error']))
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.zone_status('annex')['incoming'], [])
        self.assertEqual(self.terminal.visit_status('V-Q')['visit']['last_action'], at(1))
        # A newer passing check lets the identical request through.
        self.terminal.perform('inspect_mobile', 'check-F1-pass', unit_id='F1', at=at(6),
                              expires=at(60), passed=True, evidence='repair verified')
        response = self.terminal.perform('start_unload', 'req-Q',
                                         **self.lift_args('V-Q', item, 'M-Q', 'annex', minute=10))
        self.assertEqual(response['movement']['state'], 'lifting')

    def test_failed_lease_rolls_back_only_its_own_allocations(self):
        item_a = self.cleared_visit(self.terminal, 'V-A', 'east')[0]
        item_g = self.cleared_visit(self.terminal, 'V-G', 'west')[0]
        with self.parked_reactions('V-G') as (entered, release):
            thread_g, out_g = self.run_lift(self.terminal, 'req-G',
                                            **self.lift_args('V-G', item_g, 'M-G', 'annex'))
            self.assertTrue(entered.wait(10))
            # Another dock completes its lift while 庚 is parked in preparation.
            response_a = self.terminal.perform('start_unload', 'req-A',
                                               **self.lift_args('V-A', item_a, 'M-A', 'north'))
            self.assertEqual(response_a['movement']['state'], 'lifting')
            release.set()
            self.join(thread_g)
        # 庚's destination passed its check; recording the equipment lease
        # failed because F1/O1 now serve M-A.
        self.assertNotIn('response', out_g)
        self.assertIsInstance(out_g['error'], ValueError)
        self.assertIn('mobile unit or operator is already handling freight', str(out_g['error']))
        # The rollback removed only 庚's own claim: 甲's work is untouched.
        self.assertEqual(self.terminal.zone_status('annex')['incoming'], [])
        self.assertEqual(self.terminal.zone_status('north')['incoming'], [item_a])
        self.assertEqual(self.terminal.handling_status(), {'M-A': {'unit': 'F1', 'operator': 'O1'}})
        visit_g = self.terminal.visit_status('V-G')
        self.assertEqual(visit_g['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(visit_g['movements'], [])
        self.assertEqual(visit_g['visit']['last_action'], at(1))
        # 甲 lands and frees F1/O1; 庚's identical request is then accepted.
        self.terminal.perform('finish_unload', 'land-A', movement_id='M-A',
                              evidence='pallet placed and forks clear', at=at(3))
        response_g = self.terminal.perform('start_unload', 'req-G',
                                           **self.lift_args('V-G', item_g, 'M-G', 'annex'))
        self.assertEqual(response_g['movement']['state'], 'lifting')
        self.assertEqual(self.terminal.handling_status(), {'M-G': {'unit': 'F1', 'operator': 'O1'}})

    def test_failed_lift_record_rolls_back_claim_and_lease(self):
        item_a = self.cleared_visit(self.terminal, 'V-A', 'east')[0]
        item_h = self.cleared_visit(self.terminal, 'V-H', 'west')[0]
        self.terminal.perform('start_unload', 'req-A', **self.lift_args('V-A', item_a, 'M-A', 'north'))
        self.terminal.perform('finish_unload', 'land-A', movement_id='M-A',
                              evidence='pallet placed and forks clear', at=at(3))
        # 何 reuses the resolved movement ID: the destination claim and the
        # equipment lease are recorded before the lift record itself fails.
        with self.assertRaises(ValueError) as caught:
            self.terminal.perform('start_unload', 'req-H',
                                  **self.lift_args('V-H', item_h, 'M-A', 'annex', 'F2', 'O2'))
        self.assertIn('movement ID already exists', str(caught.exception))
        # No claim, no lease, original vehicle state and access time remain...
        self.assertEqual(self.terminal.zone_status('annex')['incoming'], [])
        self.assertEqual(self.terminal.handling_status(), {})
        visit_h = self.terminal.visit_status('V-H')
        self.assertEqual(visit_h['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(visit_h['movements'], [])
        self.assertEqual(visit_h['visit']['last_action'], at(1))
        # ...and the other dock's landed work is not erased.
        self.assertEqual(self.terminal.zone_status('north')['physical'], [item_a])
        self.assertEqual(self.terminal.visit_status('V-A')['movements'][0]['state'], 'landed')
        # Corrected input under the same request ID is accepted.
        response = self.terminal.perform('start_unload', 'req-H',
                                         **self.lift_args('V-H', item_h, 'M-H', 'annex', 'F2', 'O2'))
        self.assertEqual(response['movement']['state'], 'lifting')
        self.assertEqual(self.terminal.handling_status(), {'M-H': {'unit': 'F2', 'operator': 'O2'}})

    def test_concurrent_identical_request_replays_single_execution(self):
        item = self.cleared_visit(self.terminal, 'V-P', 'east')[0]
        barrier, outcomes = Barrier(2), []

        def call():
            barrier.wait()
            try:
                outcomes.append(('ok', self.terminal.perform(
                    'start_unload', 'req-P', **self.lift_args('V-P', item, 'M-P', 'annex'))))
            except Exception as error:
                outcomes.append(('error', error))

        threads = [Thread(target=call), Thread(target=call)]
        for thread in threads:
            thread.start()
        for thread in threads:
            self.join(thread)
        # Same request ID, same content: one execution, one shared response.
        self.assertEqual(sorted(kind for kind, _ in outcomes), ['ok', 'ok'])
        self.assertEqual(outcomes[0][1], outcomes[1][1])
        self.assertEqual(len(self.terminal.visit_status('V-P')['movements']), 1)
        self.assertEqual(self.terminal.handling_status(), {'M-P': {'unit': 'F1', 'operator': 'O1'}})
        self.assertEqual(self.terminal.zone_status('annex')['incoming'], [item])

    def test_concurrent_conflicting_request_is_rejected(self):
        item = self.cleared_visit(self.terminal, 'V-Q', 'east')[0]
        barrier, outcomes = Barrier(2), []

        def call(movement, zone):
            barrier.wait()
            try:
                outcomes.append(('ok', self.terminal.perform(
                    'start_unload', 'req-Q', **self.lift_args('V-Q', item, movement, zone))))
            except Exception as error:
                outcomes.append(('error', error))

        threads = [Thread(target=call, args=('M-Q1', 'annex')),
                   Thread(target=call, args=('M-Q2', 'north'))]
        for thread in threads:
            thread.start()
        for thread in threads:
            self.join(thread)
        # Same request ID, different content: exactly one winner, one conflict.
        self.assertEqual(sorted(kind for kind, _ in outcomes), ['error', 'ok'])
        conflict = next(error for kind, error in outcomes if kind == 'error')
        self.assertIsInstance(conflict, Rejected)
        self.assertIn('request_conflict', conflict.issues)
        movements = self.terminal.visit_status('V-Q')['movements']
        self.assertEqual(len(movements), 1)
        self.assertIn(movements[0]['id'], ('M-Q1', 'M-Q2'))
        self.assertEqual(set(self.terminal.handling_status()), {movements[0]['id']})

    def test_start_unload_never_copies_or_expands_background_manifest(self):
        totals = []
        for declared in (100, 5000):
            with self.subTest(declared=declared):
                terminal = self.make_terminal()
                # The target lift sits on a small, fully counted manifest.
                self.cleared_visit(terminal, 'V-T', 'east',
                                   [Cargo('T-1', 1000, 4000), Cargo('T-2', 1000, 6000)])
                # An unrelated vehicle only registers declared, unseen freight.
                background = [Cargo(f'BG-{index}', 1, 0) for index in range(declared)]
                booking = terminal.reserve('west', Envelope(10, 3, 4, 10000), Window(at(0), at(60)))
                terminal.arrive(booking.id, at(0))
                terminal.perform('open_visit', 'open-V-BG', reservation_id=booking.id,
                                 visit_id='V-BG', vehicle_id='TRUCK-V-BG', driver_id='DRIVER-V-BG',
                                 expected_seal='S', observed_seal='S', profile=self.profile,
                                 cargo=background, at=at(0))
                probe = CopyProbe('V-BG', 'BG-')
                with probe.active():
                    response = terminal.perform(
                        'start_unload', 'req-T',
                        **self.lift_args('V-T', 'T-1', 'M-T', 'annex'))
                self.assertEqual(response['movement']['state'], 'lifting')
                self.assertEqual(terminal.zone_status('annex')['incoming'], ['T-1'])
                # No background cargo record was copied or expanded, and no
                # business record was copied at all for acceptance or rollback.
                self.assertEqual(probe.background_records, 0)
                self.assertEqual(probe.background_expansions, 0)
                self.assertEqual(probe.records, 0)
                # Only the lift's own movement snapshot is expanded.
                self.assertEqual(probe.expansions, 1)
                totals.append((probe.records, probe.expansions))
        # The acceptance cost does not depend on the background manifest size:
        # the whole terminal state is not repackaged in any form.
        self.assertEqual(totals[0], totals[1])


class CopyProbe:
    """Counts business records copied or expanded while a request is served."""

    BUSINESS = (Freight, Cargo, Visit, Movement, Reservation)

    def __init__(self, background_visit, background_prefix):
        self.background_visit = background_visit
        self.background_prefix = background_prefix
        self.records = 0
        self.background_records = 0
        self.expansions = 0
        self.background_expansions = 0

    def _is_background(self, value):
        if getattr(value, 'visit_id', None) == self.background_visit:
            return True
        ident = getattr(value, 'id', None)
        return isinstance(ident, str) and ident.startswith(
            (self.background_visit, self.background_prefix))

    def scan(self, value, seen=None):
        if seen is None:
            seen = set()
        if id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, self.BUSINESS):
            self.records += 1
            if self._is_background(value):
                self.background_records += 1
        if isinstance(value, dict):
            for key, item in value.items():
                self.scan(key, seen)
                self.scan(item, seen)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                self.scan(item, seen)
        elif isinstance(value, (str, bytes, int, float, bool, type(None))):
            return
        else:
            try:
                self.scan(vars(value), seen)
            except TypeError:
                pass

    @contextmanager
    def active(self):
        real_deepcopy = terminal_module.deepcopy
        real_freight_snapshot = Freight.snapshot
        real_movement_snapshot = Movement.snapshot
        probe = self

        def counting_deepcopy(value, *args, **kwargs):
            probe.scan(value)
            return real_deepcopy(value, *args, **kwargs)

        def counting_freight_snapshot(row):
            probe.expansions += 1
            if row.visit_id == probe.background_visit:
                probe.background_expansions += 1
            return real_freight_snapshot(row)

        def counting_movement_snapshot(move):
            probe.expansions += 1
            if move.visit_id == probe.background_visit:
                probe.background_expansions += 1
            return real_movement_snapshot(move)

        terminal_module.deepcopy = counting_deepcopy
        Freight.snapshot = counting_freight_snapshot
        Movement.snapshot = counting_movement_snapshot
        try:
            yield self
        finally:
            terminal_module.deepcopy = real_deepcopy
            Freight.snapshot = real_freight_snapshot
            Movement.snapshot = real_movement_snapshot


if __name__ == '__main__':
    unittest.main()
