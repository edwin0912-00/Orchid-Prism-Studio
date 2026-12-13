from pathlib import Path
import tempfile
import unittest
from orchid_mcp import BackendClient, BackendError


class McpAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()/'state';self.root.mkdir(mode=0o700)
        self.token=self.root/'access-token';self.token.write_text('a'*64);self.token.chmod(0o600)

    def test_header_unsafe_token_never_reaches_transport(self):
        calls=[]
        client=BackendClient(self.root,connection_factory=lambda *a,**k:calls.append(a))
        self.token.write_text('a'*32+'\r\nSECRET_HEADER_VALUE')
        with self.assertRaises(BackendError) as error:client.request('GET','/health')
        self.assertEqual(calls,[])
        self.assertNotIn('SECRET_HEADER_VALUE',str(error.exception))

    def test_factory_error_does_not_expose_raw_details(self):
        def factory(*args,**kwargs):raise ValueError('SECRET_TRANSPORT_VALUE')
        client=BackendClient(self.root,connection_factory=factory)
        with self.assertRaises(BackendError) as error:client.request('GET','/health')
        self.assertNotIn('SECRET_TRANSPORT_VALUE',str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)

    def test_root_symlink_swap_is_rejected_after_client_creation(self):
        calls=[]
        client=BackendClient(self.root,connection_factory=lambda *a,**k:calls.append(a))
        outside=self.root.with_name('other');self.root.rename(outside)
        self.root.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(BackendError):client.request('GET','/health')
        self.assertEqual(calls,[])

    def test_response_header_failure_is_sanitized_and_closed(self):
        class Response:
            status=200
            def getheader(self,name):raise RuntimeError('SECRET_RESPONSE_HEADER')
        class Connection:
            closed=False
            def request(self,*args,**kwargs):pass
            def getresponse(self):return Response()
            def close(self):self.closed=True
        connection=Connection()
        client=BackendClient(self.root,connection_factory=lambda *args,**kwargs:connection)
        with self.assertRaises(BackendError) as error:client.request('GET','/health')
        self.assertEqual(str(error.exception),'invalid body')
        self.assertNotIn('SECRET_RESPONSE_HEADER',str(error.exception))
        self.assertTrue(connection.closed)


if __name__=='__main__':unittest.main()
