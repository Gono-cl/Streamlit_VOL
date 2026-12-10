"""Interrupted initialization, pending-point recovery and legacy checkpoints."""
import copy
import json
from pathlib import Path
import shutil
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import dill as pickle
import pandas as pd

from core.optimization.campaign_progress import (
    complete_point, initialization_state, next_point, read_pending, restore_progress,
    save_checkpoint, write_pending,
)


VARIABLES=[('flow_rate',0.5,1.0,'mL/min','continuous'),('cell',['EC1','EC2','EC3'],None,'','categorical')]
POINTS=[[0.5+i*0.05,['EC1','EC2','EC3'][i%3]] for i in range(10)]


class CampaignProgressTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(__file__).parent/f'progress_{uuid.uuid4().hex}'
        self.root.mkdir()
        self.metadata={'variables':VARIABLES,'initial_experiments':10,'response':'Degradation',
                       'random_seed':42,'init_strategy':'LHS'}

    def tearDown(self):
        assert self.root.resolve().parent==Path(__file__).resolve().parent
        shutil.rmtree(self.root)

    def test_exact_queue_restored_and_bayesian_proposals_wait_for_all_initial_points(self):
        metadata={**self.metadata,'initialization_state':initialization_state(POINTS[4:],10,4)}
        restored=restore_progress(json.loads(json.dumps(metadata)),VARIABLES,POINTS[:4])
        queue=restored['initial_queue'];suggest=Mock(return_value=[0.99,'EC3']);selected=[]
        while queue:
            point,initial=next_point(queue,None,suggest)
            selected.append(point);self.assertTrue(initial)
            complete_point(queue,point,initial)
        self.assertEqual(selected,POINTS[4:]);suggest.assert_not_called()
        self.assertEqual(next_point(queue,None,suggest),([0.99,'EC3'],False))

    def test_pending_initial_point_runs_once_without_removing_it_before_success(self):
        metadata={**self.metadata,'initialization_state':initialization_state(POINTS[4:],10,4)}
        write_pending(self.root,POINTS[4],True,4)
        state=restore_progress(metadata,VARIABLES,POINTS[:4],read_pending(self.root))
        queue=state['initial_queue'];before=copy.deepcopy(queue)
        point,initial=next_point(queue,state['pending_next_params'],Mock())
        self.assertEqual(queue,before)  # A failed attempt can be retried.
        complete_point(queue,point,initial)
        self.assertEqual(next_point(queue,None,Mock())[0],POINTS[5])

    def test_first_experiment_checkpoint_is_loadable_with_zero_results(self):
        save_checkpoint(self.root,[],{'observations':[]},self.metadata,POINTS)
        df=pd.read_csv(self.root/'experiment_data.csv')
        self.assertTrue(df.empty);self.assertIn('cell',df)
        self.assertEqual(pickle.loads((self.root/'optimizer.pkl').read_bytes()),{'observations':[]})
        metadata=json.loads((self.root/'metadata.json').read_text())
        write_pending(self.root,POINTS[0],True,0)
        restored=restore_progress(metadata,VARIABLES,[],read_pending(self.root))
        self.assertEqual(restored['initial_queue'],POINTS)
        self.assertEqual(restored['pending_next_params'],POINTS[0])

    def test_last_initial_point_transitions_to_bayesian_once(self):
        metadata={**self.metadata,'initialization_state':initialization_state(POINTS[9:],10,9)}
        restored=restore_progress(metadata,VARIABLES,POINTS[:9])
        point,initial=next_point(restored['initial_queue'],None,Mock())
        complete_point(restored['initial_queue'],point,initial)
        suggest=Mock(return_value=[0.77,'EC2'])
        self.assertEqual(next_point(restored['initial_queue'],None,suggest),([0.77,'EC2'],False))
        suggest.assert_called_once()

    def test_old_single_run_keeps_pending_and_generates_only_missing_points(self):
        for method in ('LHS','Random'):
            metadata={**self.metadata,'init_strategy':method}
            state=restore_progress(metadata,VARIABLES,POINTS[:4],POINTS[4])
            self.assertTrue(state['recovered_initialization'])
            self.assertEqual(len(state['initial_queue']),6)
            self.assertEqual(state['initial_queue'][0],POINTS[4])
            self.assertEqual(sum(point==POINTS[4] for point in state['initial_queue']),1)
            for value,cell in state['initial_queue']:
                self.assertTrue(0.5<=value<=1);self.assertIn(cell,('EC1','EC2','EC3'))

    def test_old_multi_run_recovers_design_from_completed_results(self):
        state=restore_progress(self.metadata,VARIABLES,POINTS[:4])
        self.assertEqual(len(state['initial_queue']),6)
        again=restore_progress(self.metadata,VARIABLES,POINTS[:4])
        self.assertEqual(state,again)

    def test_legacy_completed_pending_initial_point_not_repeated(self):
        state=restore_progress(self.metadata,VARIABLES,POINTS[:4],POINTS[3])
        self.assertIsNone(state['pending_next_params'])
        self.assertEqual(len(state['initial_queue']),6)

    def test_completed_initialization_retains_pending_bayesian_point(self):
        metadata={**self.metadata,'initialization_state':initialization_state([],10,10)}
        write_pending(self.root,[0.81,'EC2'],False,10)
        state=restore_progress(metadata,VARIABLES,POINTS,read_pending(self.root))
        suggest=Mock()
        self.assertEqual(next_point([],state['pending_next_params'],suggest),([0.81,'EC2'],False))
        suggest.assert_not_called()

    def test_stale_pending_is_ignored_when_result_already_checkpointed(self):
        metadata={**self.metadata,'initialization_state':initialization_state(POINTS[5:],10,5)}
        write_pending(self.root,POINTS[4],True,4)
        state=restore_progress(metadata,VARIABLES,POINTS[:5],read_pending(self.root))
        self.assertIsNone(state['pending_next_params'])
        self.assertEqual(state['initial_queue'][0],POINTS[5])

    def test_result_written_before_metadata_consumes_matching_initial_point(self):
        metadata={**self.metadata,'initialization_state':initialization_state(POINTS[4:],10,4)}
        write_pending(self.root,POINTS[4],True,4)
        state=restore_progress(metadata,VARIABLES,POINTS[:5],read_pending(self.root))
        self.assertEqual(state['initial_queue'],POINTS[5:])
        self.assertIsNone(state['pending_next_params'])

    def test_reused_observations_count_toward_initialization(self):
        state=restore_progress(self.metadata,VARIABLES,POINTS[:7])
        self.assertEqual(len(state['initial_queue']),3)

    def test_invalid_or_mismatched_progress_is_rejected(self):
        good={**self.metadata,'initialization_state':initialization_state(POINTS[4:],10,4)}
        for change in ({'remaining_points':POINTS[5:]},{'checkpoint_observations':5},
                       {'remaining_points':[[99,'EC1']]+POINTS[5:]},{'version':2}):
            metadata=copy.deepcopy(good);metadata['initialization_state'].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):
                restore_progress(metadata,VARIABLES,POINTS[:4])
        with self.assertRaises(ValueError):
            restore_progress(good,VARIABLES,POINTS[:4],{'version':1,'phase':'optimization',
                'completed_experiments':4,'point':[0.7,'EC1']})

    def test_checkpoint_removes_only_completed_pending_and_handles_missing_qc_values(self):
        rows=[{'flow_rate':p[0],'cell':p[1],'Degradation':80} for p in POINTS[:4]]
        write_pending(self.root,POINTS[3],True,3)
        metadata={**self.metadata,'bo_qc_sentinel_history':[{'value':float('nan')}]}
        save_checkpoint(self.root,rows,{'observations':4},metadata,POINTS[4:],clear_pending=True)
        self.assertIsNone(read_pending(self.root))
        saved=json.loads((self.root/'metadata.json').read_text())
        self.assertEqual(saved['initialization_state']['completed_observations'],4)
        self.assertIsNone(saved['bo_qc_sentinel_history'][0]['value'])

    def test_pending_bayesian_proposal_saves_advanced_optimizer_state(self):
        write_pending(self.root,[0.81,'EC2'],False,10,optimizer={'observations':10,'ask_count':1})
        self.assertEqual(pickle.loads((self.root/'optimizer.pkl').read_bytes()),{'observations':10,'ask_count':1})
        self.assertEqual(read_pending(self.root)['phase'],'optimization')

    def test_untrained_real_optimizers_can_checkpoint_before_initialization(self):
        from core.campaigns.variables import optimizer_dimensions
        from core.optimization.bayesian_optimization import StepBayesianOptimizer
        from core.optimization.multiobjective import build_multiobjective_optimizer
        single=StepBayesianOptimizer(optimizer_dimensions(VARIABLES))
        multi=build_multiobjective_optimizer(dimensions=optimizer_dimensions(VARIABLES,backend='ProcessOptimizer'),
                                            n_initial_points=0,n_objectives=2,random_state=42)
        for name,model in [('single',single),('multi',multi)]:
            folder=self.root/name
            save_checkpoint(folder,[],model,self.metadata,POINTS)
            loaded=pickle.loads((folder/'optimizer.pkl').read_bytes())
            self.assertEqual(type(loaded),type(model))

    def test_incomplete_or_wrong_optimizer_checkpoint_is_rejected(self):
        for history in (POINTS[:3],POINTS[1:5]):
            with self.subTest(history=history),self.assertRaisesRegex(ValueError,'optimizer and experiment results disagree'):
                restore_progress(self.metadata,VARIABLES,POINTS[:4],saved_optimizer=SimpleNamespace(x_iters=history))

    def test_native_multiobjective_history_is_checked_without_losing_initialization(self):
        state=restore_progress(self.metadata,VARIABLES,POINTS[:4],saved_optimizer=SimpleNamespace(Xi=POINTS[:4]))
        self.assertEqual(len(state['initial_queue']),6)
