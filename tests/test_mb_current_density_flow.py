"""Current/flow protocol physics, sequencing, fail paths and electrical results."""
import contextlib
import io
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from running_protocols import MB_current_density_flow as protocol
from core.hardware.protocol_scripts import protocol_required_parameter_keys, list_protocol_scripts
from tests.test_spm_refill import make_runner


PARAMS={'current_density':20.0,'flow_rate':0.8,'substrate_concentration':100.0,
        'electrolyte_concentration':0.15,'cell':'EC1'}
CONFIG={'signal_mode':'integrated_area','wavelength_min_nm':500.0,'wavelength_max_nm':760.0}


class OperatingPointTests(unittest.TestCase):
    def test_exact_five_inputs_discovered(self):
        self.assertIn('MB_current_density_flow.py',list_protocol_scripts())
        self.assertEqual(set(protocol_required_parameter_keys('MB_current_density_flow.py')),set(PARAMS))

    def test_each_cell_area_sets_current_while_reactor_flow_is_independent(self):
        for cell,area in (('EC1',4.74),('EC2',6.31),('EC3',4.85)):
            op=protocol._compute_operating_point({**PARAMS,'cell':cell})
            self.assertAlmostEqual(op['total_current_A'],20*area/1000)
            self.assertAlmostEqual(op['total_flow_ml_min'],0.8)
            self.assertAlmostEqual(op['flow_mb_ml_min'],0.2)
            self.assertAlmostEqual(op['flow_electrolyte_ml_min'],0.3)
            self.assertAlmostEqual(op['flow_water_ml_min'],0.3)
            self.assertEqual(op['electrolyte'],'Na2SO4')
            self.assertEqual(op['electrolyte_spm_port'],2)

    def test_charge_varies_with_current_and_inverse_concentration_and_flow(self):
        op=protocol._compute_operating_point(PARAMS)
        molar_flow=(100/1000/319.85)*(0.8/1000/60)
        self.assertAlmostEqual(op['applied_charge_F_mol'],0.0948/(96485.33212*molar_flow))
        for delta,ratio in (({'current_density':40},2),({'flow_rate':1.6},0.5),({'substrate_concentration':200},0.5)):
            changed=protocol._compute_operating_point({**PARAMS,**delta})
            self.assertAlmostEqual(changed['applied_charge_F_mol'],ratio*op['applied_charge_F_mol'])

    def test_invalid_inputs_and_old_campaign_parameters_rejected(self):
        for key in ('current_density','flow_rate','substrate_concentration','electrolyte_concentration'):
            for value in (True,0,-1,None,math.inf,math.nan):
                with self.subTest(key=key,value=value),self.assertRaises((ValueError,TypeError)):
                    protocol._compute_operating_point({**PARAMS,key:value})
        for delta in ({'applied_charge':10},{'Voltage':4},{'electrolyte':'NaCl'},
                      {'cell':'bad'},{'flow_rate':0.4},{'electrolyte_concentration':0.39}):
            with self.subTest(delta=delta),self.assertRaises(ValueError):
                protocol._compute_operating_point({**PARAMS,**delta})

    def test_current_cap_uses_selected_area_and_optional_charge_cap(self):
        runner=SimpleNamespace(adapter_config={})
        settings=protocol._current_settings(runner)
        protocol._validate_limits(protocol._compute_operating_point(PARAMS),settings)
        with self.assertRaisesRegex(ValueError,'selected cell area'):
            protocol._validate_limits(protocol._compute_operating_point({**PARAMS,'cell':'EC2','current_density':40}),settings)
        runner.adapter_config={'mb_max_charge_f_mol':10}
        with self.assertRaisesRegex(ValueError,'applied charge'):
            protocol._validate_limits(protocol._compute_operating_point(PARAMS),protocol._current_settings(runner))

    def test_planned_boundaries_with_400_stock_include_zero_water_corner(self):
        import itertools
        for cell, j, flow, mb, salt in itertools.product(
                ('EC1','EC2','EC3'), (3,6), (0.5,1.0), (100,200), (0.05,0.2)):
            op=protocol._compute_operating_point({'current_density':j,'flow_rate':flow,
                'substrate_concentration':mb,'electrolyte_concentration':salt,'cell':cell})
            self.assertAlmostEqual(op['flow_mb_ml_min']*400/flow,mb)
            self.assertAlmostEqual(op['flow_electrolyte_ml_min']*0.4/flow,salt)
            self.assertGreaterEqual(op['flow_water_ml_min'],0)
            self.assertGreaterEqual(op['flow_electrolyte_uL_min'],50)
            if mb==200 and salt==0.2:
                self.assertEqual(op['flow_water_ml_min'],0)

    def test_stock_change_preserves_charge_at_same_final_inlet_conditions(self):
        op=protocol._compute_operating_point(PARAMS)
        with patch.object(protocol,'MB_STOCK_CONCENTRATION_MG_L',2000):
            old=protocol._compute_operating_point(PARAMS)
        self.assertAlmostEqual(op['applied_charge_F_mol'],old['applied_charge_F_mol'])
        self.assertAlmostEqual(op['flow_mb_ml_min'],old['flow_mb_ml_min']*5)


class HardwareTests(unittest.TestCase):
    def setUp(self):
        stack=contextlib.ExitStack();self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(protocol,'_log_operating_point'))
        self.sleep=stack.enter_context(patch.object(protocol.time,'sleep'))
        self.runner,self.sdk=make_runner(5000,initialized=False)
        self.runner.simulation_mode='off';self.runner.measurement_backend='uvvis';self.runner.uvvis_config=dict(CONFIG)
        self.runner.opc.values[protocol.BKK_VOLTAGE_SET_TAG]=4.0
        self.current=0.0948
        self.original_read=self.runner.opc.read_value.side_effect
        def read(tag,**kwargs):
            if tag.endswith(':BKK_P.CURR'):return self.current
            if tag.endswith(':BKK_P.VOLT'):return 3.2
            if ':BKK_P.SET' in tag:tag=tag.replace('->E_CHEM:','-%3EE_CHEM%3A')
            return self.original_read(tag,**kwargs)
        self.runner.opc.read_value.side_effect=read

    def test_selects_both_routes_and_exclusive_channel_before_feeds_and_power(self):
        def on():
            values=self.runner.opc.values
            self.assertEqual(values[protocol.BKK_CURRENT_SET_TAG],0.0948)
            self.assertEqual(values[protocol.BKK_CHANNEL_TAGS[1]],1)
            self.assertEqual(values[protocol.BKK_CHANNEL_TAGS[2]],0)
            self.assertEqual(values[protocol.CELL_INLET_VALVE_TAG],1)
            self.assertEqual(self.runner.cell_valve.position,1)
            self.assertIn(call(3.0),self.sleep.call_args_list)
            values.update({tag:1-value for tag,value in protocol.POWER_OFF_TAGS})
        self.runner.turn_on_power_supply.side_effect=on
        op=protocol.prepare_hardware(self.runner,PARAMS)
        self.assertEqual(op['total_flow_ml_min'],0.8)
        self.assertEqual(self.runner.opc.values[protocol.BKK_VOLTAGE_SET_TAG],4.0)
        self.assertFalse(any(c.args[0]==protocol.BKK_VOLTAGE_SET_TAG for c in self.runner.opc.write_value.call_args_list))
        self.assertEqual(self.sdk.valve,5)

    def test_optional_voltage_ceiling_is_written_with_power_off(self):
        self.runner.adapter_config={'mb_voltage_ceiling_v':5.0}
        protocol.prepare_hardware(self.runner,PARAMS)
        self.assertEqual(self.runner.opc.values[protocol.BKK_VOLTAGE_SET_TAG],5.0)

    def test_inadequate_actual_current_causes_shutdown_before_uvvis_switch(self):
        self.current=0.01
        with self.assertRaisesRegex(RuntimeError,'Output current'):
            protocol.prepare_hardware(self.runner,PARAMS)
        self.assertEqual(self.runner.opc.values[protocol.PUMP_MB_TAG],0)
        self.assertEqual([self.runner.opc.values[t] for t,_ in protocol.POWER_OFF_TAGS],[0,1])
        self.assertFalse(any(c.args[0] in dict(protocol.UVVIS_MEASUREMENT_TAGS) and c.args[1]==1
                             for c in self.runner.opc.write_value.call_args_list))

    def test_wrong_analytical_mode_or_limits_block_hardware(self):
        self.runner.uvvis_config['signal_mode']='single_wavelength'
        with self.assertRaisesRegex(ValueError,'integrated-area'):
            protocol.prepare_hardware(self.runner,PARAMS)
        self.runner.opc.write_value.assert_not_called()
        self.runner.uvvis_config=dict(CONFIG);self.runner.adapter_config={'mb_max_current_a':0.05}
        with self.assertRaisesRegex(ValueError,'maximum total current'):
            protocol.prepare_hardware(self.runner,PARAMS)
        self.runner.opc.write_value.assert_not_called()

    def test_full_simulation_skips_hardware_and_preserves_no_measured_current(self):
        self.runner.simulation_mode='full'
        protocol.prepare_hardware(self.runner,PARAMS)
        self.runner.opc.write_value.assert_not_called();self.runner.opc.read_value.assert_not_called()
        self.assertEqual(protocol.uvvis_acquisition_metadata(self.runner,PARAMS),{})

    def test_cleaning_keeps_water_ethanol_water_and_pressure_settle(self):
        protocol.prepare_hardware(self.runner,PARAMS)
        protocol.stop_pumps(self.runner,PARAMS);self.runner._experiment_completed=True
        self.sleep.reset_mock();protocol.cleanup(self.runner,PARAMS)
        self.assertEqual(self.sleep.call_args_list,[call(90),call(120),call(5),call(90)])

    def test_final_window_summary_uses_measured_current_and_missing_values_fail(self):
        self.runner.opc.values[protocol.BKK_CURRENT_SET_TAG]=0.0948
        self.runner.process_adapter=Mock()
        self.runner.process_adapter.calculate_real_result.return_value={'Degradation':90}
        metadata=protocol.uvvis_acquisition_metadata(self.runner,PARAMS)
        provider=SimpleNamespace(config={'n_replicates':3},reader=SimpleNamespace(acquisitions=[
            {'metadata':{**metadata,'BKK Read Current (A)':0.01}}]+[{'metadata':dict(metadata)} for _ in range(3)]))
        self.runner._get_uvvis_measurement=lambda:provider
        result=protocol.calculate_real_result(self.runner,40,PARAMS,['Degradation'],{})
        self.assertEqual(result,{'Degradation':90})
        fields=self.runner.last_protocol_result_fields
        self.assertTrue(fields['Electrical Accepted'])
        self.assertAlmostEqual(fields['Measured Current Density (mA/cm2)'],20)
        self.assertAlmostEqual(fields['Estimated Applied Charge (F/mol)'],protocol._compute_operating_point(PARAMS)['applied_charge_F_mol'])
        provider.reader.acquisitions[-1]['metadata']['BKK Read Current (A)']=None
        with self.assertRaisesRegex(RuntimeError,'electrical validation failed'):
            protocol.calculate_real_result(self.runner,40,PARAMS,['Degradation'],{})
        self.assertIsNone(self.runner.last_protocol_result_fields['Estimated Applied Charge (F/mol)'])
