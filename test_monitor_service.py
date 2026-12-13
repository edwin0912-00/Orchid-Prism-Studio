import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from attempts import Attempts
from board import Store


class MonitorServiceTests(unittest.TestCase):
    def test_process_restart_resumes_observation_without_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();state=root/'state';state.mkdir(mode=0o700)
            control=root/'provider-state';control.write_text('running')
            log=root/'calls.jsonl';runtime=root/'native-fixture'
            runtime.write_text('#!'+sys.executable+'\n'+
                'import json,sys\nfrom pathlib import Path\n'+
                f'root=Path({str(root)!r})\n'+
                "assert sys.argv[1] in ('status','result')\n"+
                "assert sys.argv[2]=='existing-native'\n"+
                "with (root/'calls.jsonl').open('a') as f:f.write(json.dumps(sys.argv[1:])+'\\n')\n"+
                "payload={'run_id':sys.argv[2],'status':(root/'provider-state').read_text()}\n"+
                "if sys.argv[1]=='result':payload['result']='fixture completion evidence'\n"+
                "print(json.dumps(payload))\n")
            runtime.chmod(0o700)
            store=Store(state/'state.sqlite');attempts=Attempts(store)
            job=store.submit('fixture','no model task',str(root));token=store.claim(job,'orchid-service')
            attempt=attempts.prepare(job,token,'fixture-request','hash','antigravity','antigravity-configured')
            attempts.acknowledge(attempt['id'],token,'existing-native')
            policy=root/'policy.json'
            policy.write_text(json.dumps({'enabled':True,'executable':str(runtime),'model':'example-antigravity-model',
                                          'monitor_interval':0.1,'monitor_parallel':2}))
            policy.chmod(0o600)
            argv=[sys.executable,str(Path(__file__).with_name('service.py')),'--state-dir',str(state),'--policy-file',str(policy)]
            def wait_for(condition,child):
                deadline=time.monotonic()+12
                while time.monotonic()<deadline:
                    if child.poll() is not None:
                        self.fail('service exited: '+child.communicate()[1].decode()[:500])
                    if condition():return
                    time.sleep(0.05)
                self.fail('monitor did not reach expected state')
            child=subprocess.Popen(argv,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            try:
                wait_for(lambda:log.exists() and log.stat().st_size>0,child)
            finally:child.kill();child.communicate(timeout=5)
            control.write_text('completed')
            child=subprocess.Popen(argv,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            try:
                wait_for(lambda:store.list()[0]['state']=='awaiting_review',child)
            finally:
                child.send_signal(__import__('signal').SIGINT)
                try:
                    _,stderr=child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
            self.assertEqual(child.returncode,0,stderr.decode()[:500])
            self.assertEqual(len(store.list()),1)
            self.assertEqual(attempts.get(attempt['id'])['native_id'],'existing-native')
            self.assertEqual(attempts.get(attempt['id'])['state'],'awaiting_review')
            calls=[json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue(all(command[0] in ('status','result') for command in calls))
            self.assertTrue(any(command[0]=='result' for command in calls))
            self.assertFalse((state/'orchid.sock').exists())


if __name__=='__main__':unittest.main()
