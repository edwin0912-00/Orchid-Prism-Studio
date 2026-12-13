from pathlib import Path
import tempfile
import unittest
from board import Store
from review import Reviews


class ReviewAcceptance(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.workspace=self.root/'project';self.workspace.mkdir()
        (self.workspace/'.gitignore').write_text('cache/\n')
        self.store=Store(self.root/'db')
        self.job=self.store.submit('fixture','review fixture',str(self.workspace))
        token=self.store.claim(self.job,'worker')
        self.store.mark_running(self.job,token,'antigravity','fixture-run')
        self.store.transition(self.job,token,'awaiting_review')
        self.version=self.store.list()[0]['version']
        self.secret='reviewer-separate-secret-at-least-32-characters'
        self.reviews=Reviews(self.store,self.secret)
        self.checks=[{'name':'root check','passed':True,'evidence':'root receipt'}]

    def capture(self):
        return self.reviews.capture(self.job,self.secret,self.version,['.gitignore'],self.checks)

    def test_gitignore_is_source_not_git_metadata(self):
        self.assertIn('.gitignore',self.capture()['manifest'])

    def test_workspace_replaced_with_symlink_is_rejected(self):
        outside=self.root/'outside';self.workspace.rename(outside)
        self.workspace.symlink_to(outside,target_is_directory=True)
        with self.assertRaises((ValueError,OSError)):self.capture()

    def test_changed_job_version_invalidates_accepted_record(self):
        captured=self.capture()
        self.reviews.decide(self.job,self.secret,self.version,['.gitignore'],self.checks,captured['fingerprint'],'accepted')
        with self.store.connect() as db:db.execute('UPDATE jobs SET version=version+1 WHERE id=?',(self.job,))
        self.assertFalse(self.reviews.review_status(self.job)['valid'])


if __name__=='__main__':unittest.main()
