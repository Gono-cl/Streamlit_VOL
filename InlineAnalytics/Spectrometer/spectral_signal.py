"""One spectral definition shared by calibration and campaign acquisition."""
from __future__ import annotations

from dataclasses import dataclass
import math
import numpy as np


@dataclass(frozen=True)
class SpectralSignal:
    mode: str = "single_wavelength"
    wavelength: float | None = None
    lower: float | None = None
    upper: float | None = None

    @property
    def unit(self):
        return "AU*nm" if self.mode == "integrated_area" else "AU"

    @classmethod
    def from_model(cls, model):
        mode = model.get("signal_mode", "single_wavelength")
        if mode not in ("single_wavelength", "integrated_area"):
            raise ValueError("Calibration signal_mode must be single_wavelength or integrated_area.")
        def number(key):
            value = model.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"Calibration '{key}' must be a finite positive number.")
            return float(value)
        if mode == "single_wavelength":
            return cls(mode=mode, wavelength=number("wavelength"))
        lower, upper = number("wavelength_min_nm"), number("wavelength_max_nm")
        if lower >= upper:
            raise ValueError("Calibration integration wavelength limits must be ordered.")
        if model.get("integration_method") != "trapezoid" or model.get("baseline_correction") != "none":
            raise ValueError("Area calibration must specify integration_method=trapezoid and baseline_correction=none.")
        if model.get("signal_unit") != "AU*nm":
            raise ValueError("Integrated-area calibration signal_unit must be AU*nm.")
        return cls(mode=mode, lower=lower, upper=upper)

    def metadata(self):
        data = {"signal_mode": self.mode, "signal_unit": self.unit}
        if self.mode == "integrated_area":
            data.update(wavelength_min_nm=self.lower, wavelength_max_nm=self.upper,
                        integration_method="trapezoid", baseline_correction="none")
        return data

    def extract(self, wavelength, absorbance):
        x, y = np.asarray(wavelength, dtype=float), np.asarray(absorbance, dtype=float)
        if x.ndim != 1 or y.ndim != 1 or not len(x) or len(x) != len(y):
            raise ValueError("Spectrum must contain matching, nonempty wavelength and absorbance arrays.")
        if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
            raise ValueError("Spectrum contains non-finite data.")
        if self.mode == "single_wavelength":
            if not x.min() <= self.wavelength <= x.max():
                raise ValueError(f"Spectrum does not cover {self.wavelength:g} nm.")
            index = int(np.argmin(np.abs(x - self.wavelength)))
            return float(x[index]), float(y[index])
        if len(x) < 2:
            raise ValueError("At least two spectral points are needed for integration.")
        delta = np.diff(x)
        if np.all(delta < 0):
            x, y = x[::-1], y[::-1]
        elif not np.all(delta > 0):
            raise ValueError("Integration requires strictly monotonic wavelengths without duplicates.")
        if x[0] > self.lower or x[-1] < self.upper:
            raise ValueError(f"Spectrum must cover the full {self.lower:g}-{self.upper:g} nm integration range.")
        inside = (x > self.lower) & (x < self.upper)
        edges = np.array([self.lower, self.upper])
        edge_values = np.interp(edges, x, y)
        band_x = np.concatenate(([self.lower], x[inside], [self.upper]))
        band_y = np.concatenate(([edge_values[0]], y[inside], [edge_values[1]]))
        # Signed integral of exported absorbance: no clipping, baseline removal,
        # smoothing, peak selection or grid-spacing assumption.
        area = float(np.sum(np.diff(band_x) * (band_y[:-1] + band_y[1:]) / 2.0))
        if not math.isfinite(area):
            raise ValueError("Integrated spectral area is not finite.")
        return None, area


def signal_column_labels(fields, unit="AU"):
    """Keep old CSV schemas for peak mode; label area and its QC in AU*nm."""
    if unit == "AU":
        return fields
    result = {}
    for key, value in fields.items():
        key = key.replace("Absorbance", "Integrated Area").replace("(AU", "(AU*nm")
        if key in ("Integrated Area", "UV/VIS Integrated Area"):
            key += " (AU*nm)"
        result[key] = value
    return result
