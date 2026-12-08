"""Voltage/flow physics, sequencing, telemetry and export checks without hardware."""
import contextlib
import csv
import io
import math
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from core.hardware.protocol_scripts import list_protocol_scripts, load_protocol_module
from core.hardware.mixins.measurement_mixin import MeasurementMixin
from core.utils.log_units import unit_labeled_dataframe, variable_units
from running_protocols import MB_voltage_flow as protocol
from running_protocols import MB_6_variables as original
from tests.test_spm_refill import make_runner
from tests import test_uvvis_dilution as dilution_helpers


PARAMS = {'Voltage': 4.0, 'flow_rate': 0.8, 'substrate_concentration': 400.0,
          'electrolyte_concentration': 0.15, 'cell': 'EC1', 'electrolyte': 'Na2SO4'}


def snapshot(current=0.12, voltage=4.0):
    return {'BKK Read Current (A)': current, 'BKK Read Voltage (V)': voltage,
            'BKK Set Voltage (V)': 4.0, 'BKK Set Current (A)': 0.2}


class OperatingPointTests(unittest.TestCase):
    def test_new_protocol_is_discovered_and_requires_existing_ui_names(self):
        self.assertIn('MB_voltage_flow.py', list_protocol_scripts())
        self.assertEqual(set(load_protocol_module('MB_voltage_flow.py').required_parameter_keys()), set(PARAMS))
        self.assertIn('MB_6_variables.py', list_protocol_scripts())

    def test_flow_is_independent_of_voltage_and_cell_area(self):
        for cell in ('EC1', 'EC2', 'EC3'):
            for voltage in (2.0, 5.0, 10.0):
                op = protocol._compute_operating_point({**PARAMS, 'cell': cell, 'Voltage': voltage})
                self.assertAlmostEqual(op['total_flow_ml_min'], 0.8)
                self.assertAlmostEqual(op['flow_mb_ml_min'], 0.16)
                self.assertAlmostEqual(op['flow_electrolyte_ml_min'], 0.3)
                self.assertAlmostEqual(op['flow_water_ml_min'], 0.34)
                self.assertAlmostEqual(op['flow_electrolyte_uL_min'], 300)
                self.assertNotIn('current_density_mA_cm2', op)
                self.assertNotIn('applied_charge_F_mol', op)

    def test_residence_and_dead_volume_waits_follow_selected_flow(self):
        op = protocol._compute_operating_point(PARAMS)
        self.assertAlmostEqual(op['residence_time_cell_s'], 9.0405)
        self.assertAlmostEqual(op['pre_echem_flush_time_s'], (1 + 2 * 0.12054) / 0.8 * 60)
        self.assertAlmostEqual(op['measurement_ready_time_s'], (1 + 3 * 0.12054) / 0.8 * 60)

    def test_invalid_numeric_inputs_fail_including_nan_inf_and_bool(self):
        for key in ('Voltage', 'flow_rate', 'substrate_concentration', 'electrolyte_concentration'):
            for value in (0, -1, math.nan, math.inf, -math.inf, True, None, 'bad'):
                with self.subTest(key=key, value=value), self.assertRaises((ValueError, TypeError)):
                    protocol._compute_operating_point({**PARAMS, key: value})
        with self.assertRaises(ValueError):
            protocol._compute_operating_point({**PARAMS, 'Voltage': 32.01})
        with self.assertRaises(ValueError):
            protocol._compute_operating_point({**PARAMS, 'Voltage': 0.0001})

    def test_existing_formulation_and_spm_constraints_remain(self):
        for params in ({'flow_rate': 0.44}, {'substrate_concentration': 2000},
                       {'electrolyte_concentration': 0.4}, {'electrolyte_concentration': 0.39},
                       {'flow_rate': 0.45, 'electrolyte_concentration': 0.001},
                       {'cell': 'unknown'}, {'electrolyte': 'unknown'}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                protocol._compute_operating_point({**PARAMS, **params})

    def test_uvvis_and_collection_use_reactor_flow_without_pump3(self):
        runner = SimpleNamespace(uvvis_config={}, adapter_config={})
        config = protocol.uvvis_dilution_settings(runner, PARAMS)
        self.assertEqual(config['reaction_flow_ml_min'], 0.8)
        self.assertEqual(protocol.autosampler_flow_rate(runner, PARAMS), 0.8)

    def test_copy_retains_current_routing_stock_and_cleaning_constants(self):
        for name in ('CELL_METADATA', 'ELECTROLYTE_METADATA', 'SPM_WASTE_PORT', 'SPM_DELIVERY_PORT',
                     'UPSTREAM_DEAD_VOLUME_ML', 'DOWNSTREAM_DEAD_VOLUME_ML', 'UVVIS_FLUSH_VOLUME_ML',
                     'CLEANING_FLOW_ML_MIN', 'CLEANING_WATER_PRE_DURATION_S',
                     'CLEANING_ETHANOL_DURATION_S', 'CLEANING_WATER_POST_DURATION_S',
                     'CLEANING_PUMP_STOP_SETTLE_S', 'VALVE_ELECTROLYSIS_TAGS',
                     'VALVE_CLEANING_TAGS', 'UVVIS_MEASUREMENT_TAGS', 'UVVIS_WASTE_TAGS'):
            self.assertEqual(getattr(protocol, name), getattr(original, name), name)
        self.assertNotEqual(protocol.LOG_FILE, original.LOG_FILE)


class VoltagePreparationTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(protocol, '_log_operating_point'))
        self.sleep = stack.enter_context(patch.object(protocol.time, 'sleep'))
        self.runner, self.sdk = make_runner(5000, initialized=False)
        self.runner.measurement_backend = 'uvvis'
        self.original_read = self.runner.opc.read_value.side_effect
        self.runner.opc.read_value.side_effect = self.read
        self.actual_voltage = 4.0
        self.actual_current = 0.12

    def read(self, tag, **kwargs):
        if tag.endswith(':BKK_P.VOLT'):
            return self.actual_voltage
        if tag.endswith(':BKK_P.CURR'):
            return self.actual_current
        # OPC encoded write and decoded read address the same item.
        return self.original_read(tag.replace('->E_CHEM:', '-%3EE_CHEM%3A'), **kwargs) if ':BKK_P.SET' in tag else self.original_read(tag, **kwargs)

    def test_voltage_and_current_ceiling_are_written_off_then_delayed(self):
        def on():
            values = self.runner.opc.values
            self.assertEqual(values[protocol.BKK_CURRENT_SET_TAG], 0.2)
            self.assertEqual(values[protocol.BKK_VOLTAGE_SET_TAG], 4.0)
            self.assertEqual([values[t] for t, _ in protocol.POWER_OFF_TAGS], [0, 1])
            self.assertEqual(values[protocol.BKK_CHANNEL_TAGS[1]], 1)
            self.assertIn(unittest.mock.call(3.0), self.sleep.call_args_list)
            values.update({tag: 1 - value for tag, value in protocol.POWER_OFF_TAGS})
        self.runner.turn_on_power_supply.side_effect = on
        op = protocol.prepare_hardware(self.runner, PARAMS)
        self.assertEqual(op['total_flow_ml_min'], 0.8)
        self.runner.turn_on_power_supply.assert_called_once()
        self.assertEqual(self.runner.opc.values[protocol.PUMP_MB_TAG], 160)
        self.assertEqual(self.runner.opc.values[protocol.PUMP_WATER_TAG], 340)

    def test_current_ceiling_is_configurable(self):
        self.runner.adapter_config = {'bkk_current_limit_a': 0.15}
        protocol.prepare_hardware(self.runner, PARAMS)
        self.assertEqual(self.runner.opc.values[protocol.BKK_CURRENT_SET_TAG], 0.15)

    def test_invalid_current_ceiling_blocks_power(self):
        for value in (0, -0.1, math.nan, math.inf, True, 8.1, 0.0001, 0.2005):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.runner.adapter_config = {'bkk_current_limit_a': value}
                protocol.prepare_hardware(self.runner, PARAMS)
        self.runner.turn_on_power_supply.assert_not_called()

    def test_failed_voltage_write_never_enables_power(self):
        original_write = self.runner.opc.write_value.side_effect
        self.runner.opc.write_value.side_effect = lambda tag, value, **kw: False if tag == protocol.BKK_VOLTAGE_SET_TAG else original_write(tag, value, **kw)
        with self.assertRaisesRegex(RuntimeError, 'Required OPC write failed'):
            protocol.prepare_hardware(self.runner, PARAMS)
        self.runner.turn_on_power_supply.assert_not_called()
        self.assertEqual(self.runner.opc.values[protocol.PUMP_MB_TAG], 0)

    def test_voltage_mismatch_stops_and_does_not_send_flow_to_uvvis(self):
        self.actual_voltage = 2.0
        with self.assertRaisesRegex(RuntimeError, 'Output voltage'):
            protocol.prepare_hardware(self.runner, PARAMS)
        self.assertEqual([self.runner.opc.values[t] for t, _ in protocol.POWER_OFF_TAGS], [0, 1])
        self.assertEqual(self.runner.opc.values[protocol.PUMP_MB_TAG], 0)
        self.assertFalse(any(c.args[0] in dict(protocol.UVVIS_MEASUREMENT_TAGS) and c.args[1] == 1
                             for c in self.runner.opc.write_value.call_args_list))

    def test_current_above_ceiling_is_rejected(self):
        self.actual_current = 0.3
        with self.assertRaisesRegex(RuntimeError, 'exceeds the configured ceiling'):
            protocol.prepare_hardware(self.runner, PARAMS)

    def test_full_simulation_does_not_command_or_read_hardware(self):
        self.runner.simulation_mode = 'full'
        protocol.prepare_hardware(self.runner, PARAMS)
        self.runner.opc.read_value.assert_not_called()
        self.runner.opc.write_value.assert_not_called()

    def test_cleaning_sequence_and_ethanol_hold_execute_in_new_copy(self):
        protocol.prepare_hardware(self.runner, PARAMS)
        protocol.stop_pumps(self.runner, PARAMS)
        self.runner._experiment_completed = True
        self.sleep.reset_mock()
        protocol.cleanup(self.runner, PARAMS)
        self.assertEqual(self.sleep.call_args_list, [unittest.mock.call(90), unittest.mock.call(120),
                                                    unittest.mock.call(5), unittest.mock.call(90)])


class ElectricalLoggingTests(unittest.TestCase):
    def setUp(self):
        self.op = protocol._compute_operating_point(PARAMS)
        self.runner = SimpleNamespace(simulation_mode='off', adapter_config={}, measurement_backend='uvvis',
                                      opc=Mock(), process_adapter=Mock())
        self.runner.process_adapter.calculate_real_result.return_value = {'Degradation': 95.0}
        self.settings = protocol._voltage_settings(self.runner)

    def test_charge_and_density_are_derived_from_actual_current_not_ceiling(self):
        fields = protocol._derived_electrical_fields(snapshot(), self.op, self.settings)
        self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'], 120 / 4.74)
        mol_per_second = (400 / 1000 / 319.85) * (0.8 / 1000 / 60)
        self.assertAlmostEqual(fields['Estimated Applied Charge (F/mol)'], 0.12 / (96485.33212 * mol_per_second))
        self.assertTrue(fields['Electrical Accepted'])

    def test_missing_or_invalid_current_never_uses_limit_as_fallback(self):
        for current in (None, math.nan, -0.01, True):
            with self.subTest(current=current):
                fields = protocol._derived_electrical_fields(snapshot(current), self.op, self.settings)
                self.assertIsNone(fields['Measured Current Density (mA/cm2)'])
                self.assertIsNone(fields['Estimated Applied Charge (F/mol)'])
                self.assertFalse(fields['Electrical Accepted'])
        fields = protocol._derived_electrical_fields(snapshot(0), self.op, self.settings)
        self.assertEqual(fields['Measured Current Density (mA/cm2)'], 0)

    def test_all_cell_areas_are_used_and_flow_sets_charge_independently(self):
        for cell, area in (('EC1', 4.74), ('EC2', 6.31), ('EC3', 4.85)):
            op = protocol._compute_operating_point({**PARAMS, 'cell': cell})
            fields = protocol._derived_electrical_fields(snapshot(), op, self.settings)
            self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'], 120 / area)
        doubled_flow = protocol._compute_operating_point({**PARAMS, 'flow_rate': 1.6})
        q1 = protocol._derived_electrical_fields(snapshot(), self.op, self.settings)['Estimated Applied Charge (F/mol)']
        q2 = protocol._derived_electrical_fields(snapshot(), doubled_flow, self.settings)['Estimated Applied Charge (F/mol)']
        self.assertAlmostEqual(q1, 2 * q2)

    def test_raw_snapshot_uses_full_opc_tags_and_preserves_missing_data(self):
        tags = dict(protocol.BKK_TELEMETRY_TAGS)
        self.runner.opc.read_value.side_effect = lambda tag, **kw: next(
            snapshot()[key] for key, value in tags.items() if value == tag)
        fields = protocol.uvvis_acquisition_metadata(self.runner, PARAMS)
        self.assertTrue(fields['Electrical Accepted'])
        self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'], 120 / 4.74)
        self.assertEqual(self.runner.opc.read_value.call_count, 4)
        self.runner.opc.write_value.assert_not_called()

    def configure_window(self, currents, n=3):
        self.provider = SimpleNamespace(config={'n_replicates': n}, reader=SimpleNamespace(
            acquisitions=[{'metadata': snapshot(current)} for current in currents]))
        self.runner._get_uvvis_measurement = lambda: self.provider

    def test_summary_only_uses_final_stability_window_and_reaches_campaign_fields(self):
        self.configure_window([0.19, 0.10, 0.11, 0.12])
        with patch.object(protocol, '_log_operating_point'):
            result = protocol.calculate_real_result(self.runner, 20, PARAMS, ['Degradation'], {})
        self.assertEqual(result, {'Degradation': 95})
        fields = self.runner.last_protocol_result_fields
        self.assertAlmostEqual(fields['Measured Current (A)'], 0.11)
        self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'], 110 / 4.74)
        self.assertEqual(fields['Electrical Snapshot Count'], 3)
        self.runner.last_measurement_result = None
        self.assertEqual(MeasurementMixin.measurement_result_fields(self.runner), fields)

    def test_missing_snapshot_rejects_complete_experiment_and_keeps_summary_blank(self):
        self.configure_window([0.1, None, 0.12])
        with patch.object(protocol, '_log_operating_point'), self.assertRaisesRegex(RuntimeError, 'electrical validation failed'):
            protocol.calculate_real_result(self.runner, 20, PARAMS, ['Degradation'], {})
        self.assertIsNone(self.runner.last_protocol_result_fields['Measured Current (A)'])
        self.runner.process_adapter.calculate_real_result.assert_not_called()

    def test_changed_voltage_during_final_window_blocks_optimization_result(self):
        self.configure_window([0.1, 0.11, 0.12])
        self.provider.reader.acquisitions[-1]['metadata']['BKK Read Voltage (V)'] = 2.0
        with patch.object(protocol, '_log_operating_point'), self.assertRaises(RuntimeError):
            protocol.calculate_real_result(self.runner, 20, PARAMS, ['Degradation'], {})
        self.assertFalse(self.runner.last_protocol_result_fields['Electrical Accepted'])

    def test_simulation_has_no_electrical_snapshot_or_fabricated_current(self):
        for mode in ('hybrid', 'full'):
            self.runner.simulation_mode = mode
            self.assertEqual(protocol.uvvis_acquisition_metadata(self.runner, PARAMS), {})
            protocol.calculate_real_result(self.runner, 20, PARAMS, ['Degradation'], {})
        self.runner.opc.read_value.assert_not_called()

    def test_unit_labels_in_campaign_exports(self):
        import pandas as pd
        units = variable_units(protocol_script='MB_voltage_flow.py')
        self.assertEqual(units['Voltage'], 'V')
        self.assertEqual(units['flow_rate'], 'mL/min')
        fields = protocol._derived_electrical_fields(snapshot(), self.op, self.settings)
        exported = unit_labeled_dataframe(pd.DataFrame([{**PARAMS, **fields}]), protocol_script='MB_voltage_flow.py')
        self.assertIn('Voltage (V)', exported)
        self.assertIn('flow_rate (mL/min)', exported)
        self.assertIn('Measured Current Density (mA/cm2)', exported)
        self.assertIn('Estimated Applied Charge (F/mol)', exported)
        self.assertNotIn('Measured Current Density (mA/cm2) (mA/cm2)', exported)


class VoltageMeasurementIntegrationTests(unittest.TestCase):
    tearDown = dilution_helpers.AutoDilutionTests.tearDown
    write_model = dilution_helpers.AutoDilutionTests.write_model

    def setUp(self):
        from core.hardware.process_adapters import create_process_adapter
        dilution_helpers.AutoDilutionTests.setUp(self)
        self.model['range_max'] = 50
        self.write_model()
        self.env.reaction_flow = PARAMS['flow_rate']
        self.env.concentration = 80
        self.runner.running_protocol_script = 'MB_voltage_flow.py'
        self.runner.logging_variable_units = variable_units(protocol_script='MB_voltage_flow.py')
        self.runner.process_adapter = create_process_adapter('echem_4pump')
        self.runner.protocol_calculate_fn = protocol.calculate_real_result
        self.runner.protocol_uvvis_dilution_fn = protocol.uvvis_dilution_settings
        self.runner.protocol_uvvis_set_flow_fn = protocol.set_uvvis_dilution_flow
        self.runner.protocol_uvvis_acquisition_metadata_fn = protocol.uvvis_acquisition_metadata
        self.current = lambda: 0.12 if self.env.water_flow > 0 else 0.18
        original_read = self.runner.opc.read_value.side_effect
        def read(tag, **kwargs):
            if tag.endswith(':BKK_P.SETVOLT') or tag.endswith(':BKK_P.VOLT'):
                return 4.0
            if tag.endswith(':BKK_P.SETCURR'):
                return 0.2
            if tag.endswith(':BKK_P.CURR'):
                return self.current()
            return original_read(tag, **kwargs)
        self.runner.opc.read_value.side_effect = read
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(protocol, '_log_operating_point'))

    def test_dilution_raw_csv_and_summary_use_final_window_current_without_dilution_factor(self):
        import os
        with self.env.running():
            result = self.runner.run_experiment(PARAMS, objectives=['Degradation'])
        self.assertAlmostEqual(result['Degradation'], 80, places=6)
        rows = self.runner.full_measurement_log
        self.assertEqual(len(rows), 6)
        self.assertFalse(rows[0]['Attempt Used for Result'])
        self.assertTrue(rows[-1]['Attempt Used for Result'])
        fields = self.runner.measurement_result_fields()
        self.assertAlmostEqual(fields['Measured Current (A)'], 0.12)
        self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'], 120 / 4.74)
        expected_q = 0.12 * 60 * 1e6 / (protocol.FARADAY_CONSTANT * (400 / 319.85) * 0.8)
        self.assertAlmostEqual(fields['Estimated Applied Charge (F/mol)'], expected_q)
        self.assertAlmostEqual(rows[-1]['Estimated Applied Charge (F/mol)'], expected_q)
        self.assertGreater(fields['UV/VIS Dilution Factor'], 1)
        self.assertEqual(fields['Electrical Snapshot Count'], 3)
        self.assertEqual(self.env.water_flow, 0)
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            filename = self.runner.save_full_measurements_to_csv('Voltage test')
            with open(filename, newline='', encoding='utf-8') as stream:
                exported = list(csv.DictReader(stream))
            self.assertEqual(len(exported), 6)
            self.assertIn('Voltage (V)', exported[0])
            self.assertIn('flow_rate (mL/min)', exported[0])
            self.assertAlmostEqual(float(exported[-1]['Estimated Applied Charge (F/mol)']), expected_q)
        finally:
            os.chdir(previous)

    def test_missing_current_in_final_attempt_fails_experiment_and_runs_cleanup(self):
        self.current = lambda: None if self.env.water_flow > 0 else 0.18
        with self.env.running(), self.assertRaisesRegex(RuntimeError, 'electrical validation failed'):
            self.runner.run_experiment(PARAMS, objectives=['Degradation'])
        self.runner.protocol_cleanup_fn.assert_called_once()
        self.assertFalse(self.runner._experiment_completed)
        self.assertTrue(self.runner.full_measurement_log)
        self.assertIsNone(self.runner.full_measurement_log[-1]['Estimated Applied Charge (F/mol)'])
        self.assertEqual(self.env.water_flow, 0)

    def test_previous_electrical_summary_is_cleared_before_failed_measurement(self):
        self.runner.last_protocol_result_fields = {'Measured Current (A)': 9.0}
        self.env.enabled = False
        with self.env.running(), self.assertRaises(TimeoutError):
            self.runner.run_experiment(PARAMS, objectives=['Degradation'])
        self.assertEqual(self.runner.last_protocol_result_fields, {})
