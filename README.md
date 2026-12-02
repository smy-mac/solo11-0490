# Facility Dock Readiness

A Python 3.10+ library for assessing unloads, reserving dock time, and controlling arrival and completion. It uses the standard library and stores state in a `Facility` instance for its lifetime. Share that instance among callers managing the same facility.

```python
from datetime import datetime, timezone
from dock_readiness import Dock, Envelope, Facility, Inspection, Window

limits = Envelope(length=16, width=3, height=5, mass=18000)
facility = Facility([Dock('A', limits, {'lift'})])
start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
end = start.replace(hour=10)
slot = Window(start, end)
facility.record_inspection(Inspection('A', 'lift', slot, passed=True))
booking = facility.reserve('A', Envelope(12, 2.5, 4, 12000), slot)
facility.arrive(booking.id, start)
facility.complete(booking.id, end)
```

Dimensions are measured in metres and mass in kilograms. Limits are inclusive. Time windows use timezone-aware timestamps and include their start while excluding their end. Each inspection starts at the check time and applies until expiry or until a newer check for that equipment takes over. Missing results and explicit `None` outcomes represent unknown readiness. All configured equipment needs continuous passing evidence for the appointment. At arrival, checks known as of the arrival time must cover the remaining window.

`assess` returns readiness issues without changing state. `reserve`, `arrive`, `cancel`, and `complete` return immutable reservation snapshots and raise `Rejected` on a business rule violation. `get` fetches the current snapshot. Cancelling a pending reservation releases its slot. Arrival occupies the dock until completion, including when the booked end has passed. Arrival timestamps must follow the dock’s recorded completion history. A rejected arrival leaves the reservation pending and can be retried during its window.

Run the baseline with `python -m unittest`.
