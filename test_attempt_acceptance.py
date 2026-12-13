from pathlib import Path
import tempfile
import unittest
from board import Store
from attempts import Attempts


class AttemptAcceptance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'ledger.sqlite'
        self.store = Store(self.path)
        self.job = self.store.submit('task', 'fixture only', self.temp.name)
        self.token = self.store.claim(self.job, 'owner')
        self.attempts = Attempts(self.store)

    def prepare(self):
        return self.attempts.prepare(self.job, self.token, 'dispatch-one', 'hash-one', 'antigravity', 'flash-high')

    def test_crash_window_preserved_without_second_dispatch(self):
        original = self.prepare()
        self.assertTrue(original['dispatch_allowed'])
        reopened = Attempts(Store(self.path))
        pending = reopened.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['state'], 'dispatching')
        replay = reopened.prepare(self.job, self.token, 'dispatch-one', 'hash-one', 'antigravity', 'flash-high')
        self.assertEqual(replay['id'], original['id'])
        self.assertFalse(replay['dispatch_allowed'])
        with self.assertRaises(ValueError):
            reopened.prepare(self.job, self.token, 'dispatch-two', 'hash-one', 'antigravity', 'flash-high')
        self.assertEqual(len(reopened.pending()), 1)

    def test_late_owner_cannot_overwrite(self):
        attempt = self.prepare()
        with self.store.connect() as db:
            db.execute('UPDATE jobs SET token=? WHERE id=?', ('replacement-owner-token', self.job))
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(attempt['id'], self.token, 'native-1')
        with self.assertRaises(ValueError):
            self.attempts.observe(attempt['id'], self.token, 'cancelled')

    def test_acknowledgement_and_review_boundary(self):
        attempt = self.prepare()
        first = self.attempts.acknowledge(attempt['id'], self.token, 'native-1')
        replay = self.attempts.acknowledge(attempt['id'], self.token, 'native-1')
        self.assertEqual(first['native_id'], replay['native_id'])
        self.assertNotIn('owner_token', first)
        self.assertEqual(self.store.list()[0]['state'], 'running')
        self.attempts.observe(attempt['id'], self.token, 'awaiting_review')
        with self.assertRaises(ValueError):
            self.attempts.observe(attempt['id'], self.token, 'accepted')
        self.assertEqual(self.store.list()[0]['state'], 'awaiting_review')

    def test_late_result_cannot_revive_cancelled_job(self):
        attempt = self.prepare()
        self.attempts.acknowledge(attempt['id'], self.token, 'native-1')
        self.store.transition(self.job, self.token, 'cancelled')
        with self.assertRaises(ValueError):
            self.attempts.observe(attempt['id'], self.token, 'awaiting_review')
        self.assertEqual(self.store.list()[0]['state'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
