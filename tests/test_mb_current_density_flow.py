"""Current/flow protocol physics, sequencing, fail paths and electrical results."""
import contextlib
import io
import math
import os
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from running_protocols import MB_current_density_flow as protocol
from core.hardware.protocol_scripts import protocol_required_parameter_keys, list_protocol_scripts
from tests.test_spm_refill import make_runner
from tests import test_uvvis_dilution as dilution_helpers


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

    def test_dilution_wait_minimum_applies_to_new_and_saved_campaigns(self):
        runner=SimpleNamespace(simulation_mode='off',measurement_backend='uvvis',uvvis_config=dict(CONFIG),adapter_config={})
        self.assertEqual(protocol.uvvis_dilution_settings(runner,PARAMS)['settle_time_s'],20)
        runner.uvvis_config['auto_dilution']={'settle_time_s':10}
        self.assertEqual(protocol.uvvis_dilution_settings(runner,PARAMS)['settle_time_s'],20)
        runner.adapter_config={'uvvis_dilution_wait_s':10}
        self.assertEqual(protocol.uvvis_dilution_settings(runner,PARAMS)['settle_time_s'],20)
        runner.adapter_config={'uvvis_dilution_wait_s':30}
        self.assertEqual(protocol.uvvis_dilution_settings(runner,PARAMS)['settle_time_s'],30)
        runner.adapter_config={};runner.uvvis_config['auto_dilution']['settle_time_s']=30
        self.assertEqual(protocol.uvvis_dilution_settings(runner,PARAMS)['settle_time_s'],30)
        for value in (0,-1,None,True,math.nan,math.inf):
            with self.subTest(value=value),self.assertRaises(ValueError):
                runner.adapter_config={'uvvis_dilution_wait_s':value}
                protocol.uvvis_dilution_settings(runner,PARAMS)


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

    def test_cleaning_runs_one_180_second_water_rinse_through_cell_and_uvvis(self):
        protocol.prepare_hardware(self.runner,PARAMS)
        protocol.stop_pumps(self.runner,PARAMS);self.runner._experiment_completed=True
        self.sleep.reset_mock();self.runner.opc.write_value.reset_mock()
        original_write=self.runner.opc.write_value.side_effect
        def checked_write(tag,value,**kwargs):
            if tag==protocol.PUMP_WATER_TAG and value>0:
                values=self.runner.opc.values
                self.assertEqual([values[t] for t,_ in protocol.POWER_OFF_TAGS],[0,1])
                self.assertEqual(values[protocol.PUMP_CLEANING_TAG],0)
                self.assertEqual([values[t] for t,_ in protocol.VALVE_ELECTROLYSIS_TAGS],[0,0])
                self.assertEqual([values[t] for t,_ in protocol.UVVIS_MEASUREMENT_TAGS],[1,1])
                self.assertEqual(values[protocol.CELL_INLET_VALVE_TAG],1)
                self.assertEqual(self.runner.cell_valve.position,1)
            return original_write(tag,value,**kwargs)
        self.runner.opc.write_value.side_effect=checked_write
        protocol.cleanup(self.runner,PARAMS)
        self.assertEqual(self.sleep.call_args_list,[call(180)])
        commands=self.runner.opc.write_value.call_args_list
        self.assertEqual([c.args[1] for c in commands if c.args[0]==protocol.PUMP_WATER_TAG and c.args[1]>0],[2000])
        self.assertFalse(any(c.args[0]==protocol.PUMP_CLEANING_TAG and c.args[1]>0 for c in commands))
        self.assertFalse(any(c.args[0] in dict(protocol.VALVE_ELECTROLYSIS_TAGS) and c.args[1]==1 for c in commands))
        self.assertEqual(self.runner.opc.values[protocol.PUMP_WATER_TAG],0)
        self.assertEqual(self.runner.opc.values[protocol.PUMP_CLEANING_TAG],0)
        self.assertEqual([self.runner.opc.values[t] for t,_ in protocol.UVVIS_WASTE_TAGS],[0,0])

    def test_legacy_three_stage_settings_cannot_restore_ethanol_or_change_new_defaults(self):
        self.runner.adapter_config={'cleaning_flow_ml_min':9,'cleaning_duration_s':15,
            'cleaning_water_pre_duration_s':30,'cleaning_water_post_duration_s':30,
            'cleaning_ethanol_duration_s':120,'cleaning_ethanol_flow_ml_min':2}
        stages=protocol._cleaning_settings(self.runner)
        self.assertEqual(len(stages),1)
        self.assertEqual(stages[0]['tag'],protocol.PUMP_WATER_TAG)
        self.assertEqual(stages[0]['flow_ml_min'],2)
        self.assertEqual(stages[0]['duration_s'],180)

    def test_water_only_settings_have_separate_positive_numeric_overrides(self):
        self.runner.adapter_config={'cleaning_water_flow_ml_min':1.5,'cleaning_water_duration_s':240}
        stage=protocol._cleaning_settings(self.runner)[0]
        self.assertEqual((stage['command'],stage['duration_s']),(1500,240))
        for key in ('cleaning_water_flow_ml_min','cleaning_water_duration_s'):
            for value in (0,-1,True,None,math.inf,math.nan):
                with self.subTest(key=key,value=value),self.assertRaises(ValueError):
                    self.runner.adapter_config={key:value}
                    protocol._cleaning_settings(self.runner)

    def test_failed_water_start_attempts_both_stops_and_never_starts_ethanol(self):
        protocol.prepare_hardware(self.runner,PARAMS)
        protocol.stop_pumps(self.runner,PARAMS);self.runner._experiment_completed=True
        original_write=self.runner.opc.write_value.side_effect
        def lost_reply(tag,value,**kwargs):
            original_write(tag,value,**kwargs)
            return False if tag==protocol.PUMP_WATER_TAG and value>0 else True
        self.runner.opc.write_value.side_effect=lost_reply
        self.runner.opc.write_value.reset_mock();self.sleep.reset_mock()
        with self.assertRaisesRegex(RuntimeError,'Required OPC write failed'):
            protocol.cleanup(self.runner,PARAMS)
        self.assertEqual(self.runner.opc.values[protocol.PUMP_WATER_TAG],0)
        self.assertEqual(self.runner.opc.values[protocol.PUMP_CLEANING_TAG],0)
        self.assertFalse(any(c.args[0]==protocol.PUMP_CLEANING_TAG and c.args[1]>0
                             for c in self.runner.opc.write_value.call_args_list))

    def test_failed_experiment_or_unverified_shutdown_does_not_start_rinse(self):
        for completed,shutdown in ((False,True),(True,False)):
            self.runner._experiment_completed=completed
            self.runner._mb_feed_shutdown_confirmed=shutdown
            protocol.cleanup(self.runner,PARAMS)
        self.runner.opc.write_value.assert_not_called()

    def test_unverified_stop_blocks_water_start_and_valve_changes(self):
        protocol.prepare_hardware(self.runner,PARAMS)
        protocol.stop_pumps(self.runner,PARAMS);self.runner._experiment_completed=True
        original_write=self.runner.opc.write_value.side_effect
        self.runner.opc.write_value.side_effect=lambda tag,value,**kwargs: (
            False if tag==protocol.PUMP_WATER_TAG and value==0 else original_write(tag,value,**kwargs))
        self.runner.opc.write_value.reset_mock();self.sleep.reset_mock()
        with self.assertRaisesRegex(RuntimeError,'Cleaning-pump shutdown is uncertain'):
            protocol.cleanup(self.runner,PARAMS)
        commands=self.runner.opc.write_value.call_args_list
        self.assertFalse(any(c.args[0]==protocol.PUMP_WATER_TAG and c.args[1]>0 for c in commands))
        self.assertFalse(any(c.args[0] in dict(protocol.UVVIS_MEASUREMENT_TAGS) or
                             c.args[0] in dict(protocol.VALVE_ELECTROLYSIS_TAGS) for c in commands))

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


class AreaFlowSpectra(dilution_helpers.FlowSpectra):
    """Export area-calibrated spectra continuously, including during flow waits."""
    def sleep(self,seconds):
        self.delays.append(seconds)
        self.now+=seconds
        while self.next_export<=self.now:
            self.index+=1
            concentration=self.concentration/(1+self.water_flow/self.reaction_flow)
            path=self.folder/f'my_acquired_spectra_{self.index:05d}.csv'
            path.write_text('Simulated flow spectrum\nWavelength [nm],Absorbance\n'+
                            ''.join(f'{wave},{concentration*0.01:.12g}\n' for wave in (450,500,630,760,800)),encoding='utf-8')
            timestamp=1700000000.0+self.next_export
            os.utime(path,(timestamp,timestamp))
            self.next_export+=0.5


class DilutionWaitIntegrationTests(unittest.TestCase):
    def test_saved_10_second_wait_becomes_20_and_wait_spectra_are_not_used(self):
        fixture=dilution_helpers.AutoDilutionTests()
        fixture.setUp();self.addCleanup(fixture.tearDown)
        fixture.model.pop('wavelength',None)
        fixture.model.update({'signal_mode':'integrated_area','signal_unit':'AU*nm',
            'wavelength_min_nm':500.0,'wavelength_max_nm':760.0,'integration_method':'trapezoid',
            'baseline_correction':'none','slope':2.6,'intercept':0.0,'range_max':50.0})
        fixture.write_model()
        fixture.runner.uvvis_config.update(CONFIG,area_trend_threshold=0.5,auto_dilution={'settle_time_s':10})
        fixture.runner.protocol_uvvis_dilution_fn=protocol.uvvis_dilution_settings
        fixture.runner.protocol_uvvis_set_flow_fn=protocol.set_uvvis_dilution_flow
        fixture.runner.protocol_uvvis_acquisition_metadata_fn=None
        fixture.env=AreaFlowSpectra(fixture.root,0.8,concentration=80)
        with fixture.env.running():
            result=fixture.runner.run_experiment(PARAMS,objectives=['Concentration'])
        self.assertAlmostEqual(result['Concentration'],80)
        water_started=next(time for time,flow in fixture.env.events if flow>0)
        diluted=[row for row in fixture.runner.full_measurement_log if row['Dilution Attempt']==2]
        self.assertEqual(len(diluted),3)
        self.assertTrue(all(datetime.fromisoformat(row['Timestamp']).timestamp()-1700000000.0+1e-6>=water_started+20
                            for row in diluted))
        self.assertTrue(all(row['Dilution Wait (s)']==20 for row in fixture.runner.full_measurement_log))
        self.assertEqual(fixture.env.delays.count(20.0),3)
        self.assertEqual(fixture.runner.uvvis_config['auto_dilution']['settle_time_s'],20)
