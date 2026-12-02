from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import Dock, Envelope, Facility, Inspection, Rejected, Status, Window


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


def window(start, end):
    return Window(at(start), at(end))


class FacilityTests(unittest.TestCase):
    def setUp(self):
        self.load = Envelope(10, 3, 4, 5000)
        self.facility = Facility([
            Dock('east', self.load, {'lift', 'restraint'}),
            Dock('west', self.load, {'lift'}),
        ])

    def inspect(self, start, end, passed=True, equipment='lift', dock='east'):
        self.facility.record_inspection(Inspection(dock, equipment, window(start, end), passed))

    def prepare(self):
        self.inspect(0, 60)
        self.inspect(0, 60, equipment='restraint')

    def reserve(self, start, end, dock='east'):
        return self.facility.reserve(dock, self.load, window(start, end))

    def assert_rejected(self, issue, operation, *args):
        with self.assertRaises(Rejected) as caught:
            operation(*args)
        self.assertIn(issue, caught.exception.issues)

    def test_facility_limits_and_unknown_evidence(self):
        result = self.facility.assess('east', Envelope(11, 4, 5, 6000), window(0, 10))
        self.assertEqual(result.issues, (
            'limit_exceeded:length', 'limit_exceeded:width', 'limit_exceeded:height',
            'limit_exceeded:mass', 'inspection_unknown:lift', 'inspection_unknown:restraint',
        ))
        self.prepare()
        self.assertTrue(self.facility.assess('east', self.load, window(0, 60)).ready)

    def test_full_window_requires_gapless_evidence_for_each_item(self):
        self.inspect(0, 10)
        self.inspect(11, 30)
        self.inspect(0, 30, equipment='restraint')
        self.assert_rejected('inspection_expired:lift', self.reserve, 5, 20)
        self.inspect(10, 11)
        self.assertEqual(self.reserve(5, 20).status, Status.RESERVED)

    def test_newer_unknown_or_failed_evidence_supersedes_older_pass(self):
        self.prepare()
        self.inspect(15, 20, None)
        self.assert_rejected('inspection_unknown:lift', self.reserve, 10, 25)
        self.inspect(21, 40, False)
        self.assert_rejected('inspection_failed:lift', self.reserve, 22, 25)
        self.assert_rejected('inspection_expired:lift', self.reserve, 45, 55)

    def test_overlap_adjacency_dock_scope_and_cancel_release(self):
        self.prepare()
        self.inspect(0, 60, dock='west')
        first = self.reserve(0, 20)
        self.reserve(20, 40)
        self.reserve(0, 20, dock='west')
        self.assert_rejected('window_conflict', self.reserve, 10, 30)
        self.assertEqual(self.facility.cancel(first.id).status, Status.CANCELLED)
        self.assertNotEqual(self.reserve(0, 20).id, first.id)
        self.assert_rejected('not_reserved', self.facility.arrive, first.id, at(10))

    def test_arrival_uses_actual_occupancy_and_latest_inspections(self):
        self.prepare()
        first = self.reserve(0, 20)
        second = self.reserve(20, 40)
        self.facility.arrive(first.id, at(0))
        self.assert_rejected('dock_occupied', self.facility.arrive, second.id, at(20))
        self.facility.complete(first.id, at(21))
        self.assert_rejected('arrival_before_last_completion', self.facility.arrive, second.id, at(20))
        self.inspect(10, 21)
        self.inspect(22, 35)
        self.assert_rejected('inspection_expired:lift', self.facility.arrive, second.id, at(21))
        self.assert_rejected('inspection_expired:lift', self.facility.arrive, second.id, at(22))
        self.inspect(23, 40)
        self.assertEqual(self.facility.get(second.id).status, Status.RESERVED)
        self.assertEqual(self.facility.arrive(second.id, at(23)).status, Status.OCCUPIED)

    def test_arrival_rechecks_failure_and_enforces_window(self):
        self.prepare()
        booking = self.reserve(10, 30)
        self.inspect(10, 40, False)
        self.assert_rejected('outside_window', self.facility.arrive, booking.id, at(9))
        self.assert_rejected('inspection_failed:lift', self.facility.arrive, booking.id, at(10))
        self.assert_rejected('outside_window', self.facility.arrive, booking.id, at(30))

    def test_concurrent_conflicting_reservations_have_one_winner(self):
        self.prepare()

        def attempt(_):
            try:
                return self.reserve(0, 15).id
            except Rejected as exc:
                self.assertEqual(exc.issues, ('window_conflict',))
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(result is not None for result in pool.map(attempt, range(24))), 1)
