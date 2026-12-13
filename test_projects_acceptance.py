from pathlib import Path
import sqlite3
import tempfile
import unittest

from board import Store
from projects import ProjectSetup


class ProjectAcceptance(unittest.TestCase):
    def test_store_reopens_after_extension_table_without_projects_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();database=root/'state.sqlite'
            setup=ProjectSetup(Store(database))
            setup.configure('fixture',root,False,[],{},'manual')
            # A fresh standalone Store must validate the known extension without monkeypatch state.
            self.assertEqual(Store(database).schema['version'],1)

    def test_malformed_extension_schema_is_rejected_on_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();database=root/'state.sqlite'
            db=sqlite3.connect(database)
            try:
                db.execute('CREATE TABLE project_plans(key TEXT PRIMARY KEY, fingerprint TEXT)')
                db.execute('PRAGMA user_version=1');db.commit()
            finally:db.close()
            with self.assertRaises(ValueError):Store(database)

    def test_bool_effort_is_not_a_valid_route(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();setup=ProjectSetup(Store(root/'state.sqlite'))
            with self.assertRaises(ValueError):
                setup.configure('fixture',root,True,[{'id':'code','responsibility':'code','paths':['src']}],
                                {'code':{'provider':'antigravity','model':'example-antigravity-model','effort':True}},'manual')


if __name__=='__main__':unittest.main()
