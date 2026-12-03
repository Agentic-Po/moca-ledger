import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

source=Path(__file__).with_name('request_enrichment.py')
if not source.exists(): source=Path(__file__).resolve().parent.parent/'notify'/'request_enrichment.py'
SPEC=importlib.util.spec_from_file_location('campaign_request_enrichment',source)
mod=importlib.util.module_from_spec(SPEC)
quiet=types.ModuleType('privlog');quiet.private_print=lambda *a,**kw:None
with patch.dict(sys.modules,{'privlog':quiet}):SPEC.loader.exec_module(mod)

def setup_modules(pushed=True):
    notify=types.ModuleType('notify');notify.__path__=[]
    triage=types.ModuleType('notify.triage');triage.stamp=lambda value:float(value or 0)
    sync=types.ModuleType('notify.state_sync');sync.push=lambda:pushed
    return {'notify':notify,'notify.triage':triage,'notify.state_sync':sync}

class EnrichmentCadenceTests(unittest.TestCase):
    def run_state(self,state,now=100000,pat='x',ok=True,pushed=True):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json';path.write_text(json.dumps(state))
            with patch.object(mod,'STATE',path),patch.dict(os.environ,{'PRIVATE_REPO_PAT':pat}),patch.dict(sys.modules,setup_modules(pushed)),patch.object(mod.time,'time',return_value=now),patch.object(mod,'dispatch',return_value=(ok,'stub')) as send:
                rc=mod.main();saved=json.loads(path.read_text())
                return rc,send.call_count,saved

    def test_empty_queue_fires_at_one_hour_not_before(self):
        for elapsed,want in [(2999,0),(3599,0),(3600,1),(21600,1)]:
            with self.subTest(elapsed=elapsed):
                rc,n,state=self.run_state({'triage_version':1,'private_dispatch_at':100000-elapsed})
                self.assertEqual((rc,n),(0,want))
                if want:self.assertEqual(state['private_dispatch_at'],100000)

    def test_urgent_bypasses_existing_50_minute_cooldown(self):
        state={'triage_version':1,'private_dispatch_at':99990,'open':{'f':{'id':'f','needs_triage':True,'signal':'S-X'}}}
        rc,n,out=self.run_state(state)
        self.assertEqual((rc,n),(0,1));self.assertTrue(out['open']['f']['triage_requested'])

    def test_nonurgent_respects_existing_50_minute_cooldown(self):
        state={'triage_version':1,'private_dispatch_at':99990,'open':{'f':{'id':'f','needs_triage':True}}}
        rc,n,out=self.run_state(state)
        self.assertEqual((rc,n),(0,0));self.assertNotIn('triage_requested',out['open']['f'])

    def test_failed_dispatch_or_state_push_is_error_and_not_reported_success(self):
        state={'triage_version':1,'private_dispatch_at':90000}
        rc,n,out=self.run_state(state,ok=False)
        self.assertEqual((rc,n),(1,1));self.assertEqual(out['private_dispatch_at'],90000)
        rc,n,out=self.run_state(state,pushed=False)
        self.assertEqual((rc,n),(1,1));self.assertEqual(out['private_dispatch_at'],100000)

    def test_no_pat_and_non_triage_state_remain_unchanged(self):
        rc,n,_=self.run_state({'triage_version':1,'private_dispatch_at':90000},pat='')
        self.assertEqual((rc,n),(0,0))
        rc,n,_=self.run_state({'private_dispatch_at':90000})
        self.assertEqual((rc,n),(0,0))

if __name__=='__main__':unittest.main()
