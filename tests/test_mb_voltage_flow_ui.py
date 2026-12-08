"""Current-ceiling UI edits survive reruns and saved campaign setups."""
import json
from pathlib import Path
import unittest

from streamlit.testing.v1 import AppTest
from tests import test_campaign_setup_ui as setup_helpers


class VoltageProtocolUITests(unittest.TestCase):
    setUp = setup_helpers.CampaignSetupUITests.setUp
    tearDown = setup_helpers.CampaignSetupUITests.tearDown
    check = setup_helpers.CampaignSetupUITests.check
    make_app = setup_helpers.CampaignSetupUITests.make_app

    def test_current_ceiling_is_saved_and_loaded_in_both_optimization_pages(self):
        for mode in ('single', 'multi'):
            with self.subTest(mode=mode):
                app = self.make_app(mode, {'running_protocol_script': 'MB_voltage_flow.py'})
                key = f'{mode}_mb_voltage_current_limit_a'
                self.assertEqual(app.number_input(key=key).value, 0.2)
                app.number_input(key=key).set_value(0.175).run()
                self.check(app)
                self.assertEqual(app.session_state['process_adapter_config']['bkk_current_limit_a'], 0.175)
                app.run()
                self.assertEqual(app.number_input(key=key).value, 0.175)
                name = f'{mode} voltage saved'
                app.text_input(key=f'{mode}_setup_name').set_value(name)
                app.button(key=f'{mode}_save_setup').click().run()
                self.check(app)
                payload = json.loads((self.root / f'{name}.json').read_text())
                self.assertEqual(payload['hardware']['process_adapter_config']['bkk_current_limit_a'], 0.175)
                # Loading must replace a current ceiling already edited in this session.
                app.number_input(key=key).set_value(0.15).run()
                app.selectbox(key=f'{mode}_saved_setup_select').select(name).run()
                app.button(key=f'{mode}_load_setup').click().run()
                self.check(app)
                self.assertEqual(app.number_input(key=key).value, 0.175)
                self.runner_factory.assert_not_called()

    def test_current_controlled_protocol_has_no_voltage_ceiling_widget(self):
        app = self.make_app('single', {'running_protocol_script': 'MB_6_variables.py'})
        self.assertFalse(any(item.label == 'MB current ceiling (A)' for item in app.number_input))

    def test_doe_executor_exposes_current_ceiling_without_connecting_hardware(self):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'DOE_executor.py'), default_timeout=30)
        app.session_state['simulation_mode'] = 'full'
        app.session_state['running_protocol_script'] = 'MB_voltage_flow.py'
        app.run()
        self.check(app)
        self.assertEqual(app.number_input(key='doe_exec_mb_voltage_current_limit_a').value, 0.2)
        app.number_input(key='doe_exec_mb_voltage_current_limit_a').set_value(0.15).run()
        self.check(app)
        self.assertEqual(app.session_state['process_adapter_config']['bkk_current_limit_a'], 0.15)
        self.runner_factory.assert_not_called()
