"""Physical floor occupancy, including unaccepted and quarantined freight."""

from dataclasses import asdict, dataclass

from .cargo import positive, text


@dataclass(frozen=True)
class Zone:
    id: str
    mass_limit_kg: int
    pallet_spaces: int
    hazards: frozenset[str] = frozenset({'general'})

    def __post_init__(self):
        text(self.id)
        positive(self.mass_limit_kg, 'zone mass limit')
        positive(self.pallet_spaces, 'zone pallet spaces')
        hazards = frozenset(self.hazards)
        if not hazards or not hazards <= {'general', 'flammable', 'oxidizer'}:
            raise ValueError('invalid permitted zone hazards')
        object.__setattr__(self, 'hazards', hazards)


class Floor:
    def __init__(self, zones):
        self.zones = {}
        self.placements = {}
        self.claims = {}
        self.closed = {}
        for zone in zones:
            if zone.id in self.zones:
                raise ValueError('duplicate storage zone')
            self.zones[zone.id] = zone

    def _check(self, zone_id, cargo, ignore_placement=None, ignore_claim=None):
        zone = self.zones[zone_id]
        if zone_id in self.closed:
            raise ValueError('storage zone is closed')
        if cargo.hazard not in zone.hazards:
            raise ValueError('cargo hazard is not permitted in the zone')
        loads = [entry['cargo'] for key, entry in self.placements.items()
                 if key != ignore_placement and entry['zone'] == zone_id]
        loads += [entry['cargo'] for key, entry in self.claims.items()
                  if key != ignore_claim and entry['zone'] == zone_id]
        if sum(item.mass_kg for item in loads) + cargo.mass_kg > zone.mass_limit_kg:
            raise ValueError('storage mass capacity exceeded')
        if sum(item.pallet_spaces for item in loads) + cargo.pallet_spaces > zone.pallet_spaces:
            raise ValueError('storage pallet capacity exceeded')
        hazards = {item.hazard for item in loads} | {cargo.hazard}
        if {'flammable', 'oxidizer'} <= hazards:
            raise ValueError('incompatible freight would share a storage zone')

    def claim(self, movement_id, zone_id, cargo):
        if movement_id in self.claims or cargo.id in self.placements:
            raise ValueError('cargo already has a floor allocation')
        if any(entry['cargo'].id == cargo.id for entry in self.claims.values()):
            raise ValueError('cargo already has an active destination claim')
        self._check(zone_id, cargo)
        self.claims[movement_id] = dict(zone=zone_id, cargo=cargo)

    def land(self, movement_id):
        entry = self.claims[movement_id]
        # A closure after lifting does not erase the cargo or silently admit it.
        self._check(entry['zone'], entry['cargo'], ignore_claim=movement_id)
        del self.claims[movement_id]
        self.placements[entry['cargo'].id] = entry
        return entry['zone']

    def release_claim(self, movement_id):
        del self.claims[movement_id]

    def relocate(self, cargo_id, zone_id):
        entry = self.placements[cargo_id]
        self._check(zone_id, entry['cargo'], ignore_placement=cargo_id)
        entry['zone'] = zone_id

    def close_zone(self, zone_id, reason):
        self.zones[zone_id]
        self.closed[zone_id] = text(reason)

    def reopen_zone(self, zone_id, evidence):
        self.zones[zone_id]
        text(evidence)
        self.closed.pop(zone_id, None)

    def snapshot(self, zone_id):
        zone = self.zones[zone_id]
        actual = [entry['cargo'] for entry in self.placements.values() if entry['zone'] == zone_id]
        pending = [entry['cargo'] for entry in self.claims.values() if entry['zone'] == zone_id]
        return dict(zone=asdict(zone) | {'hazards': sorted(zone.hazards)},
                    closed=self.closed.get(zone_id), physical=[item.id for item in actual],
                    incoming=[item.id for item in pending],
                    mass_used_kg=sum(item.mass_kg for item in actual),
                    mass_committed_kg=sum(item.mass_kg for item in actual + pending),
                    spaces_committed=sum(item.pallet_spaces for item in actual + pending))
