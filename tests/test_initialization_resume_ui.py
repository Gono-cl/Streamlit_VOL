"""Stop and resume the real Streamlit workflows with simulated experiment I/O."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import unittest
import uuid
from unittest.mock import patch

import dill as pickle
import pandas as pd
from streamlit.testing.v1 import AppTest


SOURCE=Path(__file__).resolve().parents[1]
VARIABLES=[('flow_rate',0.5,1.0,'mL/min','continuous'),('cell',['EC1','EC2','EC3'],None,'','categorical')]


class FakeOptimizer:
    def __init__(self,variables=None,dimensions=None,**kwargs):
        self.dimensions=variables if variables is not None else dimensions
        self.x_iters=[];self.y_iters=[];self.ask_observation_counts=[]

    def observe(self,x,y):
        self.x_iters.append(list(x));self.y_iters.append(y)

    tell=observe

    def suggest(self):
        self.ask_observation_counts.append(len(self.x_iters))
        return [(dimension.categories[0] if hasattr(dimension,'categories') else
                 (dimension.low+dimension.high)/2) for dimension in self.dimensions]

    ask=suggest


class FakeRunner:
    def __init__(self,successes,stop_cleanly=False):
        self.remaining=successes;self.calls=[];self.simulation_mode='full';self.measurement_backend='opc'
        self.uvvis_config={};self.closed=False
        self.stop_cleanly=stop_cleanly

    def run_experiment(self,parameters,**kwargs):
        self.calls.append(dict(parameters))
        if self.remaining==0:
            raise RuntimeError('Simulated interruption')
        self.remaining-=1
        if self.stop_cleanly and self.remaining==0:
            import streamlit as st
            st.session_state.optimization_running=False
        return {objective:80.0 for objective in kwargs['objectives']}

    def measurement_result_fields(self):return {}
    def save_full_measurements_to_csv(self,name):return 'mock_raw.csv'
    def close(self):self.closed=True


class InitializationResumeUITests(unittest.TestCase):
    def setUp(self):
        self.root=SOURCE/'tests'/f'resume_ui_{uuid.uuid4().hex}'
        self.root.mkdir();self.previous_cwd=Path.cwd();os.chdir(self.root)
        self.stack=ExitStack();self.runners=[];self.successes=3;self.stop_cleanly=False
        def runner_factory(*args,**kwargs):
            runner=FakeRunner(self.successes,self.stop_cleanly);self.runners.append(runner);return runner
        self.stack.enter_context(patch('core.hardware.experimental_run.replace_experiment_runner',side_effect=runner_factory))
        self.stack.enter_context(patch('core.hardware.experimental_run.MultiportValve',side_effect=AssertionError('Unexpected USB access')))
        self.stack.enter_context(patch('core.hardware.experimental_run.SPMPump',side_effect=AssertionError('Unexpected USB access')))
        self.stack.enter_context(patch('core.optimization.bayesian_optimization.StepBayesianOptimizer',FakeOptimizer))
        self.stack.enter_context(patch('core.optimization.multiobjective.build_multiobjective_optimizer',side_effect=lambda **kw:FakeOptimizer(**kw)))
        self.stack.enter_context(patch('core.utils.db_handler.save_experiment'))
        self.stack.enter_context(patch('requests.get',side_effect=AssertionError('Unexpected network request')))

    def tearDown(self):
        self.stack.close();os.chdir(self.previous_cwd)
        assert self.root.resolve().parent==SOURCE/'tests'
        shutil.rmtree(self.root)

    def check(self,app):
        self.assertEqual([item.message for item in app.exception],[])

    def app(self,mode,name,*,fresh=False):
        filename='Single_Objective.py' if mode=='single' else 'Multi_Objective.py'
        app=AppTest.from_file(str(SOURCE/filename),default_timeout=90)
        app.session_state['simulation_mode']='full'
        if not fresh:
            for key,value in {'variables':VARIABLES,'run_name':name,'initial_experiments':6,'total_iterations':8,
                              'response_to_optimize':'Degradation','objectives':['Degradation','Concentration'],
                              'init_strategy':'LHS','random_seed':42,'running_protocol_script':None,
                              f'{mode}_bo_qc_enabled':False,f'{mode}_repro_enabled':False}.items():
                app.session_state[key]=value
        app.run();self.check(app);return app

    def start(self,app):
        next(button for button in app.button if 'Start Optimization' in button.label).click().run()
        # st.exception intentionally displays the caught interruption as an
        # exception element; this is the expected stop point for these tests.
        self.assertEqual([item.message for item in app.exception],[] if self.stop_cleanly else ['Simulated interruption'])

    def load(self,app,name):
        selector=next(box for box in app.selectbox if 'Resume from Previous' in box.label)
        selector.select(name).run();self.check(app)
        next(button for button in app.button if button.label=='Load Previous Run').click().run()
        self.check(app)

    def folder(self,mode,name):
        return self.root/('resumable_runs' if mode=='single' else 'resumable_multiobjective_runs')/name

    def roundtrip(self,mode,*,legacy=False,fail_before_first=False,fail_after_initialization=False,stop_cleanly=False):
        name=f'{mode} resumed'
        self.stop_cleanly=stop_cleanly
        if fail_before_first:self.successes=0
        if fail_after_initialization:self.successes=7
        app=self.app(mode,name);self.start(app)
        count=0 if fail_before_first else (7 if fail_after_initialization else 3)
        folder=self.folder(mode,name)
        metadata=json.loads((folder/'metadata.json').read_text())
        self.assertEqual(metadata['initialization_state']['completed_observations'],min(6,count))
        saved_queue=metadata['initialization_state']['remaining_points']
        remaining=max(0,6-count)
        self.assertEqual(len(saved_queue),remaining)
        self.assertEqual(len(pd.read_csv(folder/'experiment_data.csv')),count)
        pending=({'point':saved_queue[0],'phase':'initialization'} if stop_cleanly else
                 json.loads((folder/'pending_next_params.json').read_text()))
        if stop_cleanly:self.assertFalse((folder/'pending_next_params.json').exists())
        expected_next=saved_queue[0] if saved_queue else pending['point']
        self.assertEqual(pending['point'],expected_next)
        self.assertEqual(pending['phase'],'initialization' if remaining else 'optimization')
        self.assertTrue(self.runners[-1].closed)
        if legacy:
            metadata.pop('initialization_state')
            (folder/'metadata.json').write_text(json.dumps(metadata))
            if mode=='single':
                (folder/'pending_next_params.json').write_text(json.dumps(saved_queue[0]))
            else:
                (folder/'pending_next_params.json').unlink()
        self.successes=8
        self.stop_cleanly=False
        restarted=self.app(mode,name,fresh=True)
        # Stale session data from another run must never override the disk queue.
        restarted.session_state['initial_queue']=[[0.999,'EC3']]
        self.load(restarted,name)
        if legacy:
            self.assertTrue(any('Recovered the remaining initialization' in item.value for item in restarted.info))
        df=pd.read_csv(folder/'experiment_data.csv')
        self.assertEqual(len(df),8)
        self.assertEqual(list(df['Phase']),['Initialization']*6+['Optimization']*2)
        model=pickle.loads((folder/'optimizer.pkl').read_bytes())
        self.assertEqual(model.ask_observation_counts,[6,7])
        first_call=self.runners[-1].calls[0]
        if not legacy or mode=='single':
            self.assertEqual([first_call['flow_rate'],first_call['cell']],expected_next)
        if not legacy:
            self.assertEqual([[row['flow_rate'],row['cell']] for row in self.runners[-1].calls[:remaining]],saved_queue)
        final=json.loads((folder/'metadata.json').read_text())
        self.assertEqual(final['initialization_state']['remaining_points'],[])
        self.assertFalse((folder/'pending_next_params.json').exists())

    def test_single_resumes_remaining_initialization_in_fresh_session(self):self.roundtrip('single')
    def test_multi_resumes_remaining_initialization_in_fresh_session(self):self.roundtrip('multi')
    def test_single_legacy_checkpoint_recovers_missing_initialization(self):self.roundtrip('single',legacy=True)
    def test_multi_legacy_checkpoint_recovers_missing_initialization(self):self.roundtrip('multi',legacy=True)
    def test_single_first_experiment_failure_keeps_entire_design(self):self.roundtrip('single',fail_before_first=True)
    def test_multi_first_experiment_failure_keeps_entire_design(self):self.roundtrip('multi',fail_before_first=True)
    def test_single_pending_bayesian_point_resumes_without_another_proposal(self):self.roundtrip('single',fail_after_initialization=True)
    def test_multi_pending_bayesian_point_resumes_without_another_proposal(self):self.roundtrip('multi',fail_after_initialization=True)
    def test_single_normal_stop_resumes_the_remaining_initial_points(self):self.roundtrip('single',stop_cleanly=True)
    def test_multi_normal_stop_resumes_the_remaining_initial_points(self):self.roundtrip('multi',stop_cleanly=True)

    def qc_checkpoint(self,mode):
        self.successes=100
        name=f'{mode} with qc'
        app=self.app(mode,name)
        app.checkbox(key=f'{mode}_bo_qc_enabled').check().run();self.check(app)
        app.number_input(key=f'{mode}_bo_qc_every_n_runs').set_value(2).run();self.check(app)
        next(button for button in app.button if 'Start Optimization' in button.label).click().run();self.check(app)
        folder=self.folder(mode,name)
        metadata=json.loads((folder/'metadata.json').read_text())
        self.assertEqual(metadata['initialization_state']['completed_observations'],6)
        self.assertEqual(metadata['initialization_state']['checkpoint_observations'],8)
        self.assertEqual(metadata['bo_qc_sentinel_count'],4)
        self.assertEqual(len(pd.read_csv(folder/'experiment_data.csv')),8)
        self.assertEqual(len(self.runners[-1].calls),12)

    def test_single_qc_does_not_consume_initialization_or_overwrite_progress(self):self.qc_checkpoint('single')
    def test_multi_qc_does_not_consume_initialization_or_overwrite_progress(self):self.qc_checkpoint('multi')
