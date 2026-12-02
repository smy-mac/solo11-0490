"""Atomic reservation and arrival decisions for a single facility."""

from dataclasses import replace
from datetime import datetime
from threading import RLock
from typing import Iterable
from uuid import uuid4

from .models import Assessment, Dock, Envelope, Inspection, Reservation, Status, Window, utc


class Rejected(ValueError):
    def __init__(self, *issues: str):
        self.issues = issues
        super().__init__(', '.join(issues))


class Facility:
    def __init__(self, docks: Iterable[Dock]):
        self._docks: dict[str, Dock] = {}
        for dock in docks:
            if dock.id in self._docks:
                raise ValueError(f"duplicate dock: {dock.id}")
            self._docks[dock.id] = dock
        self._inspections: dict[tuple[str, str], dict[datetime, Inspection]] = {}
        self._reservations: dict[str, Reservation] = {}
        self._occupied: dict[str, str] = {}
        self._last_completion: dict[str, datetime] = {}
        self._lock = RLock()

    def record_inspection(self, inspection: Inspection) -> None:
        with self._lock:
            dock = self._docks[inspection.dock_id]
            if inspection.equipment_id not in dock.equipment:
                raise ValueError("equipment is not registered at the dock")
            history = self._inspections.setdefault((dock.id, inspection.equipment_id), {})
            checked_at = inspection.validity.start
            if checked_at in history and history[checked_at] != inspection:
                raise ValueError("conflicting inspections at the same time")
            history[checked_at] = inspection

    def _equipment_issue(self, dock_id, equipment_id, window, observed_at):
        history = self._inspections.get((dock_id, equipment_id), {})
        changes = sorted(
            time for time in history if time < window.end
            and (observed_at is None or time <= observed_at)
        )
        # Check the opening segment and every point where newer evidence takes over.
        preceding = [time for time in changes if time <= window.start]
        segments = ([preceding[-1]] if preceding else [None]) + [
            time for time in changes if time > window.start
        ]
        ends = segments[1:] + [window.end]
        for time, end in zip(segments, ends):
            if time is None or history[time].passed is None:
                return f'inspection_unknown:{equipment_id}'
            inspection = history[time]
            if inspection.validity.end <= max(time, window.start):
                return f'inspection_expired:{equipment_id}'
            if not inspection.passed:
                return f'inspection_failed:{equipment_id}'
            if inspection.validity.end < end:
                return f'inspection_expired:{equipment_id}'
        return None

    def _assess(self, dock_id, task, window, observed_at=None) -> Assessment:
        dock = self._docks[dock_id]
        issues = [f'limit_exceeded:{field}' for field in ('length', 'width', 'height', 'mass')
                  if getattr(task, field) > getattr(dock.limits, field)]
        for equipment_id in sorted(dock.equipment):
            issue = self._equipment_issue(dock_id, equipment_id, window, observed_at)
            if issue:
                issues.append(issue)
        return Assessment(tuple(issues))

    def assess(self, dock_id: str, task: Envelope, window: Window) -> Assessment:
        with self._lock:
            return self._assess(dock_id, task, window)

    def reserve(self, dock_id: str, task: Envelope, window: Window) -> Reservation:
        with self._lock:
            assessment = self._assess(dock_id, task, window)
            if not assessment.ready:
                raise Rejected(*assessment.issues)
            for existing in self._reservations.values():
                if (existing.dock_id == dock_id and existing.status is not Status.CANCELLED
                        and existing.window.overlaps(window)):
                    raise Rejected('window_conflict')
            booking = Reservation(str(uuid4()), dock_id, window, task)
            self._reservations[booking.id] = booking
            return booking

    def get(self, reservation_id: str) -> Reservation:
        with self._lock:
            return self._reservations[reservation_id]

    def cancel(self, reservation_id: str) -> Reservation:
        with self._lock:
            booking = self.get(reservation_id)
            if booking.status is Status.CANCELLED:
                return booking
            if booking.status is not Status.RESERVED:
                raise Rejected('not_reserved')
            booking = replace(booking, status=Status.CANCELLED)
            self._reservations[booking.id] = booking
            return booking

    def arrive(self, reservation_id: str, at: datetime) -> Reservation:
        at = utc(at)
        with self._lock:
            booking = self.get(reservation_id)
            if booking.status is not Status.RESERVED:
                raise Rejected('not_reserved')
            if not booking.window.start <= at < booking.window.end:
                raise Rejected('outside_window')
            if booking.dock_id in self._occupied:
                raise Rejected('dock_occupied')
            last_completion = self._last_completion.get(booking.dock_id)
            if last_completion is not None and at < last_completion:
                raise Rejected('arrival_before_last_completion')
            remaining = Window(at, booking.window.end)
            assessment = self._assess(booking.dock_id, booking.task, remaining, at)
            if not assessment.ready:
                raise Rejected(*assessment.issues)
            booking = replace(booking, status=Status.OCCUPIED, arrived_at=at)
            self._reservations[booking.id] = booking
            self._occupied[booking.dock_id] = booking.id
            return booking

    def complete(self, reservation_id: str, at: datetime) -> Reservation:
        at = utc(at)
        with self._lock:
            booking = self.get(reservation_id)
            if booking.status is not Status.OCCUPIED:
                raise Rejected('not_occupied')
            if at < booking.arrived_at:
                raise Rejected('completion_before_arrival')
            booking = replace(booking, status=Status.COMPLETED, completed_at=at)
            self._reservations[booking.id] = booking
            self._last_completion[booking.dock_id] = at
            del self._occupied[booking.dock_id]
            return booking
