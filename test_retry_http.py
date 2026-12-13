import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest

from attempts import Attempts
from board import Store
from health import normalize_quota
from service import Connection, make_server


class RetryHttpTests(unittest.TestCase):
    def test_explicit_retry_rotates_ownership_and_respects_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            store=Store(root/'state.sqlite');attempts=Attempts(store)
            job=store.submit('fixture','retry fixture',str(root))
            old_token=store.claim(job,'orchid-service')
            first=attempts.prepare(job,old_token,'legacy-request','fixture-hash','antigravity','antigravity-configured')
            attempts.acknowledge(first['id'],old_token,'old-native')
            attempts.observe(first['id'],old_token,'failed')
            version=store.list()[0]['version']
            now=time.time();calls=[]
            def runner(argv,**kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv,0,json.dumps({'run_id':'new-native','status':'running'}),'')
            policy={'enabled':True,'monitor_enabled':False,'executable':'/bin/echo','model':'example-antigravity-model','max_attempts':2,
                    'health':{'identity_verified':True,'availability':'available','checked_at':now,
                              'quota':normalize_quota(20,10080,now+3600,now,'fixture')}}
            server=make_server(root,policy,runner);thread=threading.Thread(target=server.serve_forever);thread.start()
            access=(root/'access-token').read_text();reviewer=(root/'reviewer-token').read_text()
            def post(path,credential,data):
                connection=Connection(root/'orchid.sock')
                try:
                    connection.request('POST',path,json.dumps(data),{'Authorization':'Bearer '+credential})
                    response=connection.getresponse();return response.status,json.loads(response.read())
                finally:connection.close()
            try:
                retry=f'/jobs/{job}/retry';packet={'expected_version':version}
                self.assertEqual(post(retry,access,packet)[0],403)
                self.assertEqual(post(retry,reviewer,{**packet,'max_attempts':100})[0],400)
                status,result=post(retry,reviewer,packet)
                self.assertEqual(status,200);self.assertFalse(result['execution_started'])
                self.assertEqual(calls,[])
                self.assertEqual(post(retry,reviewer,packet)[0],400)
                with self.assertRaises(ValueError):attempts.observe(first['id'],old_token,'awaiting_review')
                status,result=post(f'/jobs/{job}/start',access,{})
                self.assertEqual(status,200)
                second=result['attempt'];self.assertNotEqual(second['id'],first['id'])
                self.assertEqual(second['native_id'],'new-native')
                self.assertEqual(post(f'/jobs/{job}/start',access,{})[0],200)
                self.assertEqual(len(calls),1)
                with store.connect() as db:new_token=db.execute('SELECT token FROM jobs WHERE id=?',(job,)).fetchone()[0]
                self.assertNotEqual(new_token,old_token);self.assertNotIn(new_token,str(second))
                attempts.observe(second['id'],new_token,'failed')
                self.assertEqual(post(retry,reviewer,{'expected_version':store.list()[0]['version']})[0],400)
                self.assertEqual(attempts.get(first['id'])['native_id'],'old-native')
                self.assertEqual(attempts.get(first['id'])['state'],'failed')
            finally:server.shutdown();thread.join();server.server_close()


if __name__=='__main__':unittest.main()
