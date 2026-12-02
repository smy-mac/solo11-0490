"""A fictional unload with a damaged pallet and a signed departure receipt."""

from datetime import datetime, timedelta, timezone

from .cargo import Cargo
from .fleet import MobileUnit, Operator
from .lifting import VehicleProfile
from .models import Dock, Envelope, Inspection, Window
from .storage import Zone
from .terminal import Terminal


def demo():
    start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    def at(minutes):
        return start + timedelta(minutes=minutes)
    window = Window(at(0), at(60))
    envelope = Envelope(10, 3, 4, 10000)
    terminal = Terminal([Dock('east', envelope, {'restraint'})],
                        [Zone('receiving', 5000, 5)], [MobileUnit('F1', 3000, 'lift')],
                        [Operator('O1', {'lift'}, window)])
    terminal.record_inspection(Inspection('east', 'restraint', window, True))
    booking = terminal.reserve('east', envelope, window)
    terminal.arrive(booking.id, at(0))
    sequence = 0
    def do(action, **arguments):
        nonlocal sequence
        sequence += 1
        return terminal.perform(action, f'demo-{sequence}', **arguments)
    do('inspect_mobile', unit_id='F1', at=at(0), expires=at(60), passed=True, evidence='daily check')
    do('open_visit', reservation_id=booking.id, visit_id='V1', vehicle_id='TRUCK-17',
       driver_id='driver', expected_seal='SEAL-1', observed_seal='SEAL-1',
       profile=VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000),
       cargo=[Cargo('PALLET-1', 1000, 4000)], at=at(0))
    do('scan', visit_id='V1', item_id='PALLET-1', evidence='number seen on vehicle', at=at(1))
    do('start_unload', visit_id='V1', item_id='PALLET-1', movement_id='MOVE-1',
       destination='receiving', unit_id='F1', operator_id='O1', at=at(2))
    do('finish_unload', movement_id='MOVE-1', evidence='landed and forks clear', at=at(3))
    do('inspect_cargo', visit_id='V1', item_id='PALLET-1', passed=False,
       observation='packaging damaged; keep in terminal quarantine', at=at(4))
    do('acknowledge', visit_id='V1', difference='quality:PALLET-1', driver_id='driver',
       receiver_id='receiver', explanation='driver and receiver jointly recorded packaging damage', at=at(5))
    do('sign_handover', visit_id='V1', driver_id='driver', receiver_id='receiver', at=at(6))
    do('clear_bay', visit_id='V1', witness='marshal', evidence='forks out, walkway clear, restraint released', at=at(7))
    departure = do('depart', visit_id='V1', at=at(8))
    return dict(departure=departure, floor=terminal.zone_status('receiving'),
                allocatable=terminal.available_cargo(), visit=terminal.visit_status('V1'))
