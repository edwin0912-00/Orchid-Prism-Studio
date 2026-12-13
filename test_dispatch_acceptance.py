import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from board import Store
from dispatcher import Dispatcher
from health import normalize_quota


class DispatchAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root/'db.sqlite')
        self.job = self.store.submit('task', 'fixture', str(self.root))
        now = time.time()
        self.policy = {'enabled': True, 'executable': '/bin/echo', 'model': 'example-antigravity-model',
                       'health': {'identity_verified': True, 'availability': 'available', 'checked_at': now,
                                  'quota': normalize_quota(20,10080,now+3600,now,'fixture')}}

    def dispatcher(self, replies):
        replies = iter(replies)
        return Dispatcher(self.store, self.root, self.policy,
            runner=lambda argv,**kw: subprocess.CompletedProcess(argv,0,json.dumps(next(replies)),''))

    def test_result_must_be_terminal_too(self):
        dispatch = self.dispatcher([{'run_id':'r','status':'running'}, {'run_id':'r','status':'completed'},
                                    {'run_id':'r','status':'running','result':'partial'}])
        attempt = dispatch.start(self.job)
        self.assertNotEqual(dispatch.observe(attempt['id'])['state'], 'awaiting_review')

    def test_wrong_workspace_ack_requires_reconciliation(self):
        dispatch = self.dispatcher([{'run_id':'r','status':'running','workspace':'/wrong-project'}])
        self.assertEqual(dispatch.start(self.job)['state'], 'needs_reconcile')

    def test_malformed_workspace_ack_requires_reconciliation(self):
        dispatch = self.dispatcher([{'run_id':'r','status':'running','workspace':None}])
        self.assertEqual(dispatch.start(self.job)['state'], 'needs_reconcile')

    def test_running_with_error_is_not_acknowledged(self):
        dispatch = self.dispatcher([{'run_id':'r','status':'running','error':'dispatch failed'}])
        self.assertEqual(dispatch.start(self.job)['state'], 'needs_reconcile')

    def test_recovers_after_approval_and_uncertain_status_without_restart(self):
        dispatch = self.dispatcher([
            {'run_id':'r','status':'running'},
            {'run_id':'r','status':'waiting_on_approval'},
            {'run_id':'r','status':'running'},
            {},
            {'run_id':'r','status':'waiting_on_approval'},
            {'run_id':'r','status':'running'},
        ])
        attempt = dispatch.start(self.job)
        for state in ['waiting_on_approval','running','needs_reconcile','waiting_on_approval','running']:
            self.assertEqual(dispatch.observe(attempt['id'])['state'], state)

    def test_prompt_symlink_does_not_chmod_external_directory(self):
        outside = self.root/'external'; outside.mkdir(mode=0o755); outside.chmod(0o755)
        (self.root/'prompts').symlink_to(outside)
        dispatch = self.dispatcher([])
        self.assertEqual(dispatch.start(self.job)['state'], 'failed')
        self.assertEqual(outside.stat().st_mode & 0o777, 0o755)

    def test_unknown_quota_opt_in_is_not_invalid_quota_opt_in(self):
        self.policy['allow_unknown_quota'] = True
        self.policy['health']['quota']['remaining_percent'] = 200
        with self.assertRaises(ValueError):
            self.dispatcher([]).start(self.job)

    def test_native_health_overrides_forged_static_ready_snapshot(self):
        self.policy['health_source'] = 'native'
        calls=[]
        dispatch = Dispatcher(self.store,self.root,self.policy,
            runner=lambda *a,**kw:calls.append(a),
            health_probe=lambda provider:{'checked_at':time.time(),'identity_verified':True,
                                          'availability':'available','quota':None})
        with self.assertRaises(ValueError): dispatch.start(self.job)
        self.assertEqual(calls,[])
        self.assertEqual(self.store.list()[0]['state'],'queued')


if __name__ == '__main__': unittest.main()
