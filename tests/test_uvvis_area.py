"""Area physics, calibration provenance, fresh acquisition and downstream dilution."""
import contextlib
import csv
import io
import math
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from InlineAnalytics.Spectrometer.spectral_signal import SpectralSignal
from InlineAnalytics.build_area_calibration import fit_area_calibration
from core.hardware.uvvis_measurement import UVVisMeasurement, MeasurementValidationError, measurement_session_updates
from core.hardware.uvvis_dilution import collect_with_dilution
from tests import test_uvvis_integration as helpers


AREA = {"signal_mode": "integrated_area", "signal_unit": "AU*nm", "wavelength_min_nm": 500.0,
        "wavelength_max_nm": 760.0, "integration_method": "trapezoid", "baseline_correction": "none"}


class AreaClock(helpers.ExportClock):
    def sleep(self, seconds):
        self.now += seconds
        while self.index < len(self.values) and self.now >= 0.1 + self.index * self.spacing:
            value = self.values[self.index]
            self.index += 1
            path = self.folder / f"my_acquired_spectra_{self.index:03d}.csv"
            path.write_text("Synthetic spectrum\nWavelength [nm],Absorbance\n" +
                            ''.join(f"{w},{value}\n" for w in (450, 510, 610, 700, 780)), encoding="utf-8")
            timestamp = 1700000000.0 + self.index * self.spacing
            os.utime(path, (timestamp, timestamp))


class IntegrationMathTests(unittest.TestCase):
    def setUp(self):
        self.signal = SpectralSignal.from_model(AREA)

    def test_constant_band_exact_edges_and_descending_grid(self):
        for x in ([450, 510, 610, 700, 780], [780, 700, 610, 510, 450]):
            wavelength, area = self.signal.extract(x, [0.2] * len(x))
            self.assertIsNone(wavelength)
            self.assertAlmostEqual(area, 52.0)

    def test_linear_band_nonuniform_spacing_and_boundary_interpolation(self):
        x = np.array([450, 503, 620, 725, 800])
        _, area = self.signal.extract(x, 0.001*x + 0.1)
        expected = 0.0005*(760**2 - 500**2) + 0.1*260
        self.assertAlmostEqual(area, expected)

    def test_signed_signal_not_clipped_and_outside_band_excluded(self):
        _, area = self.signal.extract([400, 500, 600, 760, 800], [999, -0.1, -0.1, -0.1, 999])
        self.assertAlmostEqual(area, -26)

    def test_invalid_spectra_rejected(self):
        for x, y in (([501, 760], [1, 1]), ([500, 759], [1, 1]), ([500, 500, 760], [1]*3),
                     ([500, 700, 600, 760], [1]*4), ([500], [1]), ([500, 760], [1, math.nan]),
                     ([500, math.inf], [1, 1]), ([], []), ([500,760], [1])):
            with self.subTest(x=x), self.assertRaises(ValueError):
                self.signal.extract(x,y)

    def test_area_model_requires_explicit_processing_and_units(self):
        for key in ('integration_method','baseline_correction','signal_unit'):
            model = dict(AREA); model.pop(key)
            with self.subTest(key=key), self.assertRaises(ValueError):
                SpectralSignal.from_model(model)


class AreaMeasurementTests(unittest.TestCase):
    setUp = helpers.UVVisIntegrationTests.setUp
    tearDown = helpers.UVVisIntegrationTests.tearDown
    write_model = helpers.UVVisIntegrationTests.write_model
    runner = helpers.UVVisIntegrationTests.runner

    def configure(self, **overrides):
        self.model.pop('wavelength',None)
        self.model.update(AREA, slope=2.6, intercept=0.0, range_max=50.0, concentration_unit='mg/L')
        self.write_model()
        self.config.update({'signal_mode':'integrated_area', 'wavelength_min_nm':500.0, 'wavelength_max_nm':760.0,
                            'concentration_unit':'mg/L', **overrides})

    def test_area_concentration_uses_fresh_spectra_and_true_units(self):
        self.configure()
        provider = UVVisMeasurement(self.config)
        clock = AreaClock(self.root,[0.2]*3)
        with clock.running():
            result = provider.measure()
        self.assertAlmostEqual(provider.require_valid(result),20)
        self.assertAlmostEqual(result['absorbance'],52)
        self.assertEqual(result['signal_unit'],'AU*nm')
        self.assertIsNone(result['wavelength'])
        self.assertEqual(len(result['acquisitions']),3)

    def test_peak_model_and_wrong_window_rejected(self):
        self.config.update(signal_mode='integrated_area')
        with self.assertRaisesRegex(ValueError,'does not match'):
            UVVisMeasurement(self.config)
        self.configure(wavelength_max_nm=750.0)
        with self.assertRaisesRegex(ValueError,'range does not match'):
            UVVisMeasurement(self.config)

    def test_peak_tolerances_are_not_reused_for_area(self):
        self.configure(stability_mode='sd', sd_threshold=1.0)
        with self.assertRaisesRegex(ValueError,'area SD'):
            UVVisMeasurement(self.config)
        self.config.update(area_sd_threshold=0.1,trend_enabled=True,trend_threshold=10.0)
        with self.assertRaisesRegex(ValueError,'area drift'):
            UVVisMeasurement(self.config)

    def test_area_drift_uses_area_units_and_rejects_monotonic_change(self):
        self.configure(trend_enabled=True,area_trend_threshold=0.5,max_extra_measurements=0)
        provider = UVVisMeasurement(self.config)
        with AreaClock(self.root,[0.2,0.205,0.210]).running():
            result=provider.measure()
        self.assertFalse(result['trend_accepted'])
        self.assertEqual(result['signal_unit'],'AU*nm')
        self.assertAlmostEqual(result['trend_fitted_change_au'],2.6)
        with self.assertRaisesRegex(MeasurementValidationError,r'AU\*nm'):
            provider.require_valid(result)

    def test_area_sd_limit_uses_au_nm(self):
        self.configure(stability_mode='sd',area_sd_threshold=0.3)
        provider=UVVisMeasurement(self.config)
        with AreaClock(self.root,[0.200,0.201,0.199]).running():
            result=provider.measure()
        self.assertTrue(result['accepted'])
        self.assertEqual(result['stability_units'],'AU*nm')
        self.assertAlmostEqual(result['absorbance_sd'],0.26)

    def test_runner_raw_and_campaign_fields_never_label_area_as_au(self):
        self.configure()
        runner=self.runner()
        with AreaClock(self.root,[0.2]*3).running():
            result=runner.run_experiment({'substrate_concentration':100},objectives=['Degradation'])
        self.assertAlmostEqual(result['Degradation'],80)
        row=runner.full_measurement_log[0]
        fields=runner.measurement_result_fields()
        self.assertAlmostEqual(row['Integrated Area (AU*nm)'],52)
        self.assertEqual(row['Integration Lower Wavelength (nm)'],500)
        self.assertNotIn('Absorbance',row)
        self.assertNotIn('Wavelength (nm)',row)
        self.assertIn('Integrated Area SD (AU*nm)',row)
        self.assertIn('Drift Limit (AU*nm)',row)
        self.assertIn('UV/VIS Integrated Area (AU*nm)',fields)
        self.assertIn('UV/VIS Trend Slope (AU*nm/min)',fields)
        from core.utils.log_units import unit_labeled_dataframe
        import pandas as pd
        frame=unit_labeled_dataframe(pd.DataFrame([row]),protocol_script='MB_current_density_flow.py')
        self.assertIn('Value (mg/L)',frame)
        self.assertNotIn('Integrated Area (AU*nm) (AU)',frame)

    def test_area_auto_dilution_returns_corrected_concentration(self):
        self.configure()
        provider=UVVisMeasurement(self.config)
        log=[]
        config={'reaction_flow_ml_min':0.8,'inlet_concentration_mg_L':100,'max_water_flow_ml_min':3.33,
                'settle_time_s':0.01,'max_attempts':3}
        with AreaClock(self.root,[0.8]*3+[0.2]*3).running():
            result=collect_with_dilution(provider,config,lambda flow:flow,lambda *args: log.append(args))
        self.assertEqual(result['attempt'],2)
        self.assertAlmostEqual(result['dilution_factor'],4)
        self.assertAlmostEqual(result['corrected_concentration'],80)
        self.assertTrue(result['dilution_stop_verified'])

    def test_saved_settings_restore_separate_area_limits(self):
        self.configure(area_sd_threshold=0.3,area_trend_threshold=0.5)
        restored=measurement_session_updates({'uvvis_config':self.config})
        self.assertEqual(restored['uvvis_signal_mode'],'integrated_area')
        self.assertEqual(restored['uvvis_area_sd_threshold'],0.3)

    def test_calibration_tool_fits_saved_spectra_with_free_intercept(self):
        manifest=self.root/'standards.csv'
        with manifest.open('w',newline='') as stream:
            writer=csv.writer(stream);writer.writerow(['concentration_mg_L','spectrum_file'])
            for index,c in enumerate([0,5,20,50]):
                path=self.root/f'std{index}.csv'
                # Integrated area = 2.6*C + 0.52, with a genuine nonzero baseline.
                height=0.01*c+0.002
                path.write_text('Standard\nWavelength,Absorbance\n'+''.join(f'{x},{height}\n' for x in (450,550,700,780)))
                writer.writerow([c,path.name])
        model=fit_area_calibration(manifest)
        self.assertAlmostEqual(model['slope'],2.6)
        self.assertAlmostEqual(model['intercept'],0.52)
        self.assertAlmostEqual(model['r2'],1)
        self.assertEqual(model['range_max'],50)
        self.assertEqual(len(model['spectra']),4)
        self.assertEqual(model['signal_unit'],'AU*nm')
        for item in model['spectra']:
            self.assertEqual(len(item['sha256']),64)
