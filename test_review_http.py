import json
from pathlib import Path
import tempfile
import threading
import unittest

from board import Store
from service import Connection, make_server


class ReviewHttpTests(unittest.TestCase):
    def test_reviewer_separation_fingerprint_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            state=root/'state'; state.mkdir(mode=0o700)
            workspace=root/'project';workspace.mkdir()
            source=workspace/'code.txt';source.write_text('checked result')
            store=Store(state/'state.sqlite')
            job=store.submit('review-fixture','fixture only',str(workspace))
            worker=store.claim(job,'fixture-worker')
            store.mark_running(job,worker,'antigravity','fixture-native')
            store.transition(job,worker,'awaiting_review')
            version=store.list()[0]['version']
            packet={'expected_version':version,'paths':['code.txt'],
                    'checks':[{'name':'root check','passed':True,'evidence':'fixture check receipt'}]}
            def request(method,path,credential,data=None):
                connection=Connection(state/'orchid.sock')
                try:
                    connection.request(method,path,json.dumps(data) if data is not None else None,
                                       {'Authorization':'Bearer '+credential})
                    response=connection.getresponse()
                    return response.status,json.loads(response.read())
                finally:connection.close()
            def start():
                server=make_server(state)
                thread=threading.Thread(target=server.serve_forever);thread.start()
                return server,thread
            server,thread=start()
            access=(state/'access-token').read_text();reviewer=(state/'reviewer-token').read_text()
            try:
                path=f'/jobs/{job}/review/'
                for _ in range(10):
                    self.assertEqual(request('POST',path+'capture',access,packet)[0],403)
                self.assertEqual(request('POST',path+'capture',worker,packet)[0],403)
                status,body=request('POST',path+'capture',reviewer,packet)
                self.assertEqual(status,200)
                decision={**packet,'fingerprint':body['review']['fingerprint'],'decision':'accepted'}
                source.write_text('changed since review')
                self.assertEqual(request('POST',path+'decide',reviewer,decision)[0],400)
                source.write_text('checked result')
                self.assertEqual(request('POST',path+'decide',reviewer,decision)[0],200)
                self.assertEqual(request('POST',path+'decide',reviewer,decision)[0],400)
                self.assertNotIn(reviewer,str(request('GET','/jobs',access)[1]))
            finally:server.shutdown();thread.join();server.server_close()
            server,thread=start()
            try:
                self.assertEqual((state/'reviewer-token').read_text(),reviewer)
                self.assertTrue(request('GET',f'/reviews/{job}',access)[1]['review']['valid'])
                source.write_text('post-accept edit')
                self.assertFalse(request('GET',f'/reviews/{job}',access)[1]['review']['valid'])
            finally:server.shutdown();thread.join();server.server_close()


if __name__=='__main__':unittest.main()
