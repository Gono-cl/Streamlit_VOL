"""Area selection, independent QC thresholds, and saved campaign restoration."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from tests import test_campaign_setup_ui as helpers
from tests import test_uvvis_area as area_helpers
from core.hardware.uvvis_measurement import UVVisMeasurement


class AreaUITests(unittest.TestCase):
    setUp=helpers.CampaignSetupUITests.setUp
    tearDown=helpers.CampaignSetupUITests.tearDown
    check=helpers.CampaignSetupUITests.check
    make_app=helpers.CampaignSetupUITests.make_app

    def test_selecting_area_does_not_inherit_peak_limits_and_reverts_cleanly(self):
        script=self.root/'ui.py'
        script.write_text("import streamlit as st\nfrom core.hardware.measurement_ui import render_measurement_settings\nst.session_state.setdefault('measurement_backend','uvvis')\nrender_measurement_settings()\n")
        app=AppTest.from_file(str(script)).run();self.check(app)
        app.number_input(key='uvvis_trend_threshold').set_value(0.02).run();self.check(app)
        app.selectbox(key='uvvis_signal_mode').select('integrated_area').run();self.check(app)
        self.assertEqual(app.number_input(key='uvvis_wavelength_min_nm').value,500)
        self.assertEqual(app.number_input(key='uvvis_wavelength_max_nm').value,760)
        self.assertIsNone(app.number_input(key='uvvis_area_trend_threshold').value)
        app.number_input(key='uvvis_area_trend_threshold').set_value(1.0).run();self.check(app)
        app.number_input(key='uvvis_area_sd_threshold').set_value(0.3).run();self.check(app)
        self.assertEqual(app.session_state['uvvis_config']['area_trend_threshold'],1)
        app.selectbox(key='uvvis_signal_mode').select('single_wavelength').run();self.check(app)
        self.assertEqual(app.session_state['uvvis_config']['area_trend_threshold'],1,'saved area threshold lost on peak switch')
        self.assertEqual(app.number_input(key='uvvis_trend_threshold').value,0.02)
        app.selectbox(key='uvvis_signal_mode').select('integrated_area').run();self.check(app)
        self.assertEqual(app.session_state['uvvis_config']['area_trend_threshold'],1,'saved area threshold lost on area switch')
        self.assertEqual(app.number_input(key='uvvis_area_trend_threshold').value,1)

    def test_five_variable_protocol_limits_and_area_settings_save_before_experiments(self):
        for mode in ('single','multi'):
            state={'running_protocol_script':'MB_current_density_flow.py','measurement_backend':'uvvis',
                   'uvvis_config':{'signal_mode':'integrated_area','concentration_unit':'mg/L',
                                   'area_trend_threshold':1.0,'area_sd_threshold':0.3}}
            app=self.make_app(mode,state)
            self.assertEqual(app.number_input(key=f'{mode}_mb_max_current_a').value,0.2)
            app.number_input(key=f'{mode}_mb_max_current_a').set_value(0.15).run();self.check(app)
            app.number_input(key=f'{mode}_mb_voltage_ceiling_v').set_value(5.0).run();self.check(app)
            app.number_input(key=f'{mode}_mb_max_charge_f_mol').set_value(200.0).run();self.check(app)
            name=f'{mode} area saved'
            app.text_input(key=f'{mode}_setup_name').set_value(name)
            app.button(key=f'{mode}_save_setup').click().run();self.check(app)
            payload=json.loads((self.root/f'{name}.json').read_text())
            self.assertEqual(payload['hardware']['process_adapter_config']['mb_max_current_a'],0.15)
            app.number_input(key='uvvis_area_trend_threshold').set_value(2.0).run();self.check(app)
            app.selectbox(key=f'{mode}_saved_setup_select').select(name).run()
            app.button(key=f'{mode}_load_setup').click().run();self.check(app)
            self.assertEqual(app.number_input(key='uvvis_area_trend_threshold').value,1)
            self.assertEqual(app.number_input(key=f'{mode}_mb_voltage_ceiling_v').value,5)
            self.runner_factory.assert_not_called()

    def test_area_test_button_displays_area_and_range(self):
        fixture=area_helpers.AreaMeasurementTests();fixture.setUp();self.addCleanup(fixture.tearDown)
        fixture.configure()
        provider=UVVisMeasurement(fixture.config)
        with area_helpers.AreaClock(fixture.root,[0.2]*3).running():
            result=provider.measure()
        script=self.root/'test_display.py'
        script.write_text("import streamlit as st\nfrom core.hardware.measurement_ui import render_measurement_settings\nst.session_state.setdefault('measurement_backend','uvvis')\nrender_measurement_settings()\n")
        app=AppTest.from_file(str(script));app.session_state['uvvis_config']=fixture.config
        app.run();self.check(app)
        with patch('core.hardware.measurement_ui.UVVisMeasurement') as factory:
            factory.return_value.measure.return_value=result
            app.button(key='uvvis_test_measurement').click().run()
        self.check(app)
        captions=[item.value for item in app.caption]
        self.assertTrue(any('Integrated area:' in text and 'AU*nm' in text and '500-760 nm' in text for text in captions))
