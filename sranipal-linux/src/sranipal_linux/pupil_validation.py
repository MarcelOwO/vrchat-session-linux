"""Summarize per-eye pupil fields for bounded SDK comparison trials."""
import math
import statistics


class PupilObservation:
    def __init__(self):
        self.diameters = []
        self.positions = []
        self.diameter_flagged = 0
        self.position_flagged = 0

    def observe(self, eye):
        if eye.validity & 4:
            self.diameter_flagged += 1
            if math.isfinite(eye.pupil_diameter_mm):
                self.diameters.append(eye.pupil_diameter_mm)
        if eye.validity & 16:
            self.position_flagged += 1
            point = (eye.pupil_position.x, eye.pupil_position.y)
            if all(map(math.isfinite, point)):
                self.positions.append(point)

    def report(self):
        return {
            'diameter_validity_samples': self.diameter_flagged,
            'finite_diameter_samples': len(self.diameters),
            'median_diameter_mm': statistics.median(self.diameters) if self.diameters else None,
            'diameter_range_mm': [min(self.diameters), max(self.diameters)] if self.diameters else None,
            'nonpositive_diameter_samples': sum(d <= 0 for d in self.diameters),
            'position_validity_samples': self.position_flagged,
            'finite_position_samples': len(self.positions),
            'median_sensor_position_xy': [statistics.median(axis) for axis in zip(*self.positions)]
                                         if self.positions else None,
            'outside_unit_square_samples': sum(not (0 <= x <= 1 and 0 <= y <= 1) for x,y in self.positions),
        }
