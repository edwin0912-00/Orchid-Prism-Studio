from pathlib import Path
import tempfile
import unittest
from attempts import Attempts
from board import Store
from review import Reviews


class RetryAcceptance(unittest.TestCase):
    def test_prior_rejection_does_not_block_later_failed_attempt_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();(root/'file.txt').write_text('fixture')
            store=Store(root/'db');attempts=Attempts(store)
            secret='reviewer-secret-distinct-from-worker-123'
            reviews=Reviews(store,secret)
            job=store.submit('fixture','test only',str(root))
            token=store.claim(job,'orchid-service')
            first=attempts.prepare(job,token,'first','hash','antigravity','antigravity-configured')
            attempts.acknowledge(first['id'],token,'first-native')
            attempts.observe(first['id'],token,'awaiting_review')
            version=store.list()[0]['version']
            checks=[{'name':'root check','passed':False,'evidence':'fixture failed'}]
            captured=reviews.capture(job,secret,version,['file.txt'],checks)
            reviews.decide(job,secret,version,['file.txt'],checks,captured['fingerprint'],'rejected')
            reviews.retry(job,secret,store.list()[0]['version'])
            token=store.claim(job,'orchid-service')
            second=attempts.prepare(job,token,'second','hash','antigravity','antigravity-configured')
            attempts.acknowledge(second['id'],token,'second-native')
            attempts.observe(second['id'],token,'failed')
            # Ownership tokens, not wall-clock ordering, identify the current generation.
            with store.connect() as db:
                db.execute('UPDATE attempts SET created_at=created_at+3600 WHERE id=?',(first['id'],))
            reviews.retry(job,secret,store.list()[0]['version'])
            self.assertEqual(store.list()[0]['state'],'queued')
            self.assertEqual(attempts.get(first['id'])['state'],'awaiting_review')
            self.assertEqual(attempts.get(second['id'])['state'],'failed')


if __name__=='__main__':unittest.main()
