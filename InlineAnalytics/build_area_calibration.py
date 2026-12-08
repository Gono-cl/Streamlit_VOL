"""Fit an area calibration from saved standards; this tool never commands hardware.

python -m InlineAnalytics.build_area_calibration standards.csv --output area_model.json
Manifest columns: concentration_mg_L,spectrum_file (paths relative to manifest).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import statistics

import numpy as np

from InlineAnalytics.Spectrometer.spectral_signal import SpectralSignal
from InlineAnalytics.Spectrometer.spectragryph_reader import SpectragryphReader


def fit_area_calibration(manifest, lower=500.0, upper=760.0):
    manifest = Path(manifest).resolve()
    signal = SpectralSignal.from_model({
        "signal_mode": "integrated_area", "signal_unit": "AU*nm",
        "wavelength_min_nm": lower, "wavelength_max_nm": upper,
        "integration_method": "trapezoid", "baseline_correction": "none",
    })
    reader = SpectragryphReader(manifest.parent)
    spectra, grouped, seen = [], {}, set()
    with manifest.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        if not {"concentration_mg_L", "spectrum_file"}.issubset(rows.fieldnames or ()):
            raise ValueError("Manifest requires concentration_mg_L and spectrum_file columns.")
        for row in rows:
            concentration = float(row["concentration_mg_L"])
            if not math.isfinite(concentration) or concentration < 0:
                raise ValueError("Standard concentrations must be finite and nonnegative.")
            filename = row["spectrum_file"].strip()
            if not filename:
                raise ValueError("Every standard needs a spectrum_file.")
            path = Path(filename)
            path = (manifest.parent / path).resolve() if not path.is_absolute() else path.resolve()
            if path in seen:
                raise ValueError("A saved spectrum cannot be reused as a separate calibration replicate.")
            seen.add(path)
            _, area = signal.extract(*reader.read_spectrum(path))
            grouped.setdefault(concentration, []).append(area)
            spectra.append({"concentration_mg_L": concentration, "integrated_area_AU_nm": area,
                            "spectrum_file": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    if len(grouped) < 3:
        raise ValueError("Use at least three distinct concentration levels to fit and inspect the calibration.")
    levels = sorted(grouped)
    x = np.asarray(levels, dtype=float)
    y = np.asarray([statistics.mean(grouped[level]) for level in levels])
    centered = x - x.mean()
    slope = float(np.sum(centered * (y - y.mean())) / np.sum(centered ** 2))
    intercept = float(y.mean() - slope * x.mean())
    residuals = y - (slope * x + intercept)
    total = float(np.sum((y - y.mean()) ** 2))
    if not math.isfinite(slope) or slope <= 0 or not math.isfinite(intercept) or total <= 0:
        raise ValueError("Area calibration must have a finite positive slope and varying standard response.")
    r2 = max(0.0, min(1.0, 1.0 - float(np.sum(residuals ** 2)) / total))
    return {
        **signal.metadata(), "slope": slope, "intercept": intercept, "r2": r2,
        "range_min": float(x.min()), "range_max": float(x.max()), "concentration_unit": "mg/L",
        "regression": "Free intercept; equal weight per concentration-level mean",
        "validation_note": "Fit only. Validate independent recovery, matrix, dilution, low range and stability limits before a campaign.",
        "standard_levels": [{"concentration_mg_L": level, "mean_area_AU_nm": float(mean),
                             "replicates": len(grouped[level]), "residual_AU_nm": float(residual)}
                            for level, mean, residual in zip(levels, y, residuals)],
        "spectra": spectra,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lower", type=float, default=500.0)
    parser.add_argument("--upper", type=float, default=760.0)
    args = parser.parse_args()
    model = fit_area_calibration(args.manifest, args.lower, args.upper)
    # Existing calibration files are deliberately never overwritten.
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(model, stream, indent=2, allow_nan=False)
    print(f"Area = {model['slope']:.8g} C + {model['intercept']:.8g}; R2={model['r2']:.6g}")
    print(f"Saved {args.output}. Review residuals and independent checks before use.")


if __name__ == "__main__":
    main()
