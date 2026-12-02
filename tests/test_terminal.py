from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Status, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.sequence = 0
        self.load = Envelope(10, 3, 4, 10000)
        self.terminal = Terminal(
            [Dock('east', self.load, {'restraint'}), Dock('west', self.load, {'restraint'})],
            [Zone('general', 5000, 5), Zone('overflow', 5000, 5),
             Zone('chemical', 5000, 5, {'general', 'flammable', 'oxidizer'})],
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(120))),
             Operator('O2', {'lift'}, Window(at(0), at(120))),
             Operator('trainee', {'manual'}, Window(at(0), at(120)))])
        for dock in ('east', 'west'):
            self.terminal.record_inspection(Inspection(dock, 'restraint', Window(at(0), at(120)), True))
        for unit in ('F1', 'F2'):
            self.do('inspect_mobile', unit_id=unit, at=at(0), expires=at(120),
                    passed=True, evidence='daily physical check')
        self.profile = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)

    def do(self, action, **arguments):
        self.sequence += 1
        return self.terminal.perform(action, f'r{self.sequence}', **arguments)

    def visit(self, id='V1', dock='east', cargo=None, expected='S', observed='S'):
        cargo = cargo or [Cargo(id + '-A', 1000, 4000)]
        booking = self.terminal.reserve(dock, self.load, Window(at(0), at(60)))
        self.terminal.arrive(booking.id, at(0))
        self.do('open_visit', reservation_id=booking.id, visit_id=id, vehicle_id='TRUCK-' + id,
                driver_id='DRIVER-' + id, expected_seal=expected, observed_seal=observed,
                profile=self.profile, cargo=cargo, at=at(0))
        return booking

    def scan(self, visit, item):
        return self.do('scan', visit_id=visit, item_id=item, evidence='number checked on vehicle', at=at(1))

    def start(self, item='V1-A', visit='V1', movement='M1', zone='general', minute=2,
              unit='F1', operator='O1'):
        return self.do('start_unload', visit_id=visit, item_id=item, movement_id=movement,
                       destination=zone, unit_id=unit, operator_id=operator, at=at(minute))

    def land(self, movement='M1', minute=3):
        return self.do('finish_unload', movement_id=movement, evidence='pallet placed and forks clear', at=at(minute))

    def inspect(self, item='V1-A', visit='V1', passed=True, minute=4):
        return self.do('inspect_cargo', visit_id=visit, item_id=item, passed=passed,
                       observation='receiving inspection', at=at(minute))

    def acknowledge(self, difference, minute=5):
        return self.do('acknowledge', visit_id='V1', difference=difference,
                       driver_id='DRIVER-V1', receiver_id='receiver', explanation='jointly recorded', at=at(minute))

    def test_physical_landing_inspection_and_closed_zone_are_distinct(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        zone = self.terminal.zone_status('general')
        self.assertEqual(zone['incoming'], ['V1-A'])
        self.assertEqual(zone['physical'], [])
        self.assertEqual(zone['mass_committed_kg'], 1000)
        self.land()
        self.assertEqual(self.terminal.available_cargo(), [])
        self.assertEqual(self.terminal.zone_status('general')['physical'], ['V1-A'])
        self.inspect()
        self.assertEqual([row['cargo']['id'] for row in self.terminal.available_cargo()], ['V1-A'])
        self.do('close_zone', zone_id='general', reason='spill isolation')
        self.assertEqual(self.terminal.available_cargo(), [])
        self.do('relocate', visit_id='V1', item_id='V1-A', destination='overflow',
                evidence='physical move to clear area', at=at(5))
        self.assertEqual(len(self.terminal.available_cargo('overflow')), 1)
        self.assertEqual(self.terminal.zone_status('general')['physical'], [])

    def test_supports_reject_wrong_unload_order_and_leave_no_claim(self):
        self.visit(cargo=[Cargo('front', 1000, 0), Cargo('rear', 2000, 10000)])
        for item in ('front', 'rear'):
            self.scan('V1', item)
        with self.assertRaises(Rejected) as caught:
            self.start('front')
        self.assertIn('support_lift_off', caught.exception.issues)
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.zone_status('general')['incoming'], [])
        self.start('rear')
        self.land()
        self.start('front', movement='M2', minute=4)
        self.land('M2', 5)
        self.assertEqual(self.terminal.zone_status('general')['mass_used_kg'], 3000)

    def test_unobserved_manifest_cannot_supply_counterweight(self):
        self.visit(cargo=[Cargo('A', 1000, 4000), Cargo('B', 1000, 6000)])
        self.scan('V1', 'A')
        with self.assertRaises(Rejected) as caught:
            self.start('A')
        self.assertIn('count_entire_manifest_before_lifting', caught.exception.issues)
        self.do('shortage', visit_id='V1', item_id='B', evidence='joint count confirms absent', at=at(2))
        self.start('A', minute=3)
        self.land(minute=4)
        with self.assertRaises(ValueError):
            self.do('shortage', visit_id='V1', item_id='A', evidence='not permitted', at=at(5))

    def test_paused_lift_keeps_resources_and_recovers_to_alternate_zone(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        self.do('pause_unload', movement_id='M1', reason='hydraulic warning', at=at(3))
        self.do('inspect_mobile', unit_id='F1', at=at(3), expires=at(120),
                passed=False, evidence='leak observed')
        self.do('close_zone', zone_id='general', reason='receiving bay isolated')
        before = self.terminal.visit_status('V1')
        with self.assertRaises(ValueError):
            self.land(minute=4)
        self.assertEqual(self.terminal.visit_status('V1'), before)
        self.assertEqual(self.terminal.handling_status()['M1']['unit'], 'F1')
        self.do('redirect_unload', movement_id='M1', destination='overflow',
                evidence='alternate place confirmed clear', at=at(5))
        self.do('reassign_unload', movement_id='M1', unit_id='F2', operator_id='O2',
                evidence='rescue unit physically took load', at=at(6))
        self.land(minute=7)
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.zone_status('general')['incoming'], [])
        self.assertEqual(self.terminal.zone_status('overflow')['physical'], ['V1-A'])
        self.assertEqual(self.terminal.visit_status('V1')['movements'][0]['state'], 'landed')

    def test_returned_lift_releases_claim_without_erasing_physical_cargo(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        self.do('pause_unload', movement_id='M1', reason='blocked floor route', at=at(3))
        self.do('return_unload', movement_id='M1', evidence='cargo placed back in its marked position', at=at(4))
        state = self.terminal.visit_status('V1')
        self.assertEqual(state['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(state['movements'][0]['state'], 'returned_to_vehicle')
        self.assertEqual(self.terminal.zone_status('general')['mass_committed_kg'], 0)
        self.assertEqual(self.terminal.handling_status(), {})
        self.start(movement='M2', minute=5)
        self.land('M2', 6)

    def test_shared_physical_unit_and_operator_have_one_concurrent_winner(self):
        self.visit('V1', 'east')
        self.visit('V2', 'west')
        self.scan('V1', 'V1-A')
        self.scan('V2', 'V2-A')

        def attempt(visit):
            try:
                self.terminal.perform('start_unload', 'concurrent-' + visit,
                                      visit_id=visit, item_id=visit + '-A', movement_id='M-' + visit,
                                      destination='general', unit_id='F1', operator_id='O1', at=at(2))
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(attempt, ('V1', 'V2')))
        self.assertEqual(sum(outcomes), 1)
        self.assertEqual(len(self.terminal.handling_status()), 1)
        self.assertEqual(len(self.terminal.zone_status('general')['incoming']), 1)

    def test_capacity_and_hazard_refusal_are_atomic(self):
        self.visit(cargo=[Cargo('fuel', 1000, 4000, 'flammable'), Cargo('oxidizer', 1000, 6000, 'oxidizer')])
        for item in ('fuel', 'oxidizer'):
            self.scan('V1', item)
        self.start('fuel', zone='chemical')
        self.land()
        before = self.terminal.visit_status('V1')
        with self.assertRaises(ValueError):
            self.start('oxidizer', movement='M2', zone='chemical', minute=4)
        self.assertEqual(before, self.terminal.visit_status('V1'))
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.zone_status('chemical')['physical'], ['fuel'])
        self.do('close_zone', zone_id='general', reason='not safe')
        with self.assertRaises(ValueError):
            self.start('oxidizer', movement='M2', zone='general', minute=4)

    def test_operator_qualification_and_inspection_expiry(self):
        self.visit()
        self.scan('V1', 'V1-A')
        with self.assertRaises(ValueError):
            self.start(operator='trainee')
        self.do('inspect_mobile', unit_id='F1', at=at(1), expires=at(2), passed=True, evidence='limited check')
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(self.terminal.zone_status('general')['incoming'], [])
        self.do('inspect_mobile', unit_id='F1', at=at(2), expires=at(20), passed=True, evidence='renewed check')
        self.start(minute=3)

    def test_landed_cargo_still_consumes_capacity_for_next_lift(self):
        self.visit(cargo=[Cargo('A', 3000, 4000), Cargo('B', 3000, 6000)])
        for item in ('A', 'B'):
            self.scan('V1', item)
        self.start('A', movement='B')
        self.land('B')
        # Movement IDs and cargo IDs are independent namespaces. The new move
        # must not exclude A's existing physical placement when it lands.
        before = self.terminal.zone_status('general')
        with self.assertRaises(ValueError):
            self.start('B', movement='A', minute=4)
        self.assertEqual(self.terminal.zone_status('general'), before)
        self.assertEqual(self.terminal.handling_status(), {})
        self.start('B', movement='A', zone='overflow', minute=4)
        self.land('A', 5)
        self.assertEqual(self.terminal.zone_status('general')['mass_used_kg'], 3000)
        self.assertEqual(self.terminal.zone_status('overflow')['mass_used_kg'], 3000)

    def test_new_dock_failure_blocks_landing_without_completing_work(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        self.terminal.record_inspection(Inspection('east', 'restraint', Window(at(3), at(120)), False))
        with self.assertRaises(Rejected):
            self.land(minute=3)
        self.assertEqual(self.terminal.visit_status('V1')['cargo'][0]['state'], 'in_motion')
        self.terminal.record_inspection(Inspection('east', 'restraint', Window(at(4), at(120)), True))
        self.land(minute=4)

    def test_lost_response_replay_preserves_original_snapshot(self):
        self.visit()
        arguments = dict(visit_id='V1', item_id='V1-A', evidence='scan', at=at(1))
        original = self.terminal.perform('scan', 'scan-once', **arguments)
        self.start()
        self.land()
        replayed = self.terminal.perform('scan', 'scan-once', **arguments)
        self.assertEqual(original, replayed)
        replayed['state'] = 'tampered'
        self.assertEqual(self.terminal.perform('scan', 'scan-once', **arguments), original)
        with self.assertRaises(Rejected):
            self.terminal.perform('scan', 'scan-once', **(arguments | {'evidence': 'different'}))

    def test_vehicle_departure_requires_receipt_and_joint_differences(self):
        booking = self.visit(cargo=[Cargo('A', 1000, 4000), Cargo('B', 500, 6000)], observed='BROKEN')
        self.scan('V1', 'A')
        self.do('shortage', visit_id='V1', item_id='B', evidence='confirmed absent', at=at(2))
        self.start('A', minute=3)
        self.land(minute=4)
        self.inspect('A', passed=False, minute=5)
        with self.assertRaises(Rejected):
            self.terminal.complete(booking.id, at(6))
        with self.assertRaises(ValueError):
            self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1', receiver_id='receiver', at=at(6))
        for difference in ('seal', 'shortage:B', 'quality:A'):
            self.acknowledge(difference, 6)
        self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1', receiver_id='receiver', at=at(7))
        with self.assertRaises(Rejected):
            self.do('depart', visit_id='V1', at=at(8))
        self.assertEqual(self.terminal.get(booking.id).status, Status.OCCUPIED)
        self.do('clear_bay', visit_id='V1', witness='marshal', evidence='forks out and restraint released', at=at(8))
        self.do('depart', visit_id='V1', at=at(9))
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)
        self.assertEqual(self.terminal.visit_status('V1')['visit']['state'], 'departed')
        self.assertEqual(self.terminal.available_cargo(), [])
        self.assertEqual(self.terminal.zone_status('general')['mass_used_kg'], 1000)
        with self.assertRaises(ValueError):
            self.inspect('A', minute=10)

    def test_retained_cargo_remains_in_departing_vehicle_reactions(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.do('retain', visit_id='V1', item_id='V1-A', reason='receiver rejects delivery', at=at(2))
        self.assertEqual(self.terminal.visit_status('V1')['vehicle']['mass_kg'], 2000)
        self.acknowledge('retained:V1-A', 3)
        receipt = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1', receiver_id='receiver', at=at(4))
        self.assertEqual(receipt['cargo']['V1-A'], dict(state='retained', location='vehicle'))

    def test_reopened_handover_keeps_previous_signed_cargo_evidence(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        self.land()
        self.inspect()
        first = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1', receiver_id='receiver', at=at(5))
        self.do('reopen_handover', visit_id='V1', reason='damage found before release', at=at(6))
        self.inspect(passed=False, minute=7)
        self.acknowledge('quality:V1-A', 8)
        second = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1', receiver_id='receiver', at=at(9))
        history = self.terminal.visit_status('V1')['visit']['handovers']
        self.assertEqual(first['cargo']['V1-A']['state'], 'accepted')
        self.assertEqual(history[0]['cargo']['V1-A']['state'], 'accepted')
        self.assertIn('withdrawn', history[0])
        self.assertEqual(second['cargo']['V1-A']['state'], 'quarantined')

    def test_out_of_order_command_has_no_partial_changes(self):
        self.visit()
        self.scan('V1', 'V1-A')
        self.start()
        self.do('pause_unload', movement_id='M1', reason='check route', at=at(4))
        before = self.terminal.visit_status('V1')
        with self.assertRaises(Rejected):
            self.do('return_unload', movement_id='M1', evidence='old clock', at=at(3))
        self.assertEqual(before, self.terminal.visit_status('V1'))

    def test_value_validation_and_legacy_reservation_compatibility(self):
        with self.assertRaises(ValueError):
            Cargo('bad', True, 500)
        with self.assertRaises(ValueError):
            Zone('bad', 0, 2)
        with self.assertRaises(ValueError):
            VehicleProfile(1000, 100, 500, 800, 200, 100, 100)
        booking = self.terminal.reserve('east', self.load, Window(at(0), at(60)))
        self.terminal.arrive(booking.id, at(0))
        self.assertEqual(self.terminal.complete(booking.id, at(1)).status, Status.COMPLETED)


if __name__ == '__main__':
    unittest.main()
