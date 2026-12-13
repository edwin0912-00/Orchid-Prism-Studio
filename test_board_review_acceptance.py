from pathlib import Path
import sqlite3
import tempfile
import unittest

from board import Store
from board_review import Board


class BoardReviewAcceptance(unittest.TestCase):
    def test_board_is_atomic_extension_of_store_not_companion_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();database=root/'state.sqlite'
            store=Store(database);board=Board(store)
            opened=board.open('fixture','hash','chair')
            board.record_advice(opened['id'],'chair','chair','evidence','recommendation',.5)
            board.record_advice(opened['id'],'peer','peer','evidence','recommendation',.5)
            self.assertTrue(board.summarize(opened['id'],1)['requires_root_review'])
            self.assertFalse((root/'state.sqlite.board.sqlite').exists())
            db=sqlite3.connect(database)
            try:
                self.assertEqual({row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'") if row[0] in {'boards','advice'}},{'boards','advice'})
            finally:db.close()
            self.assertEqual(Board(Store(database)).get(opened['id'])['id'],opened['id'])

    def test_malformed_board_extension_is_rejected_on_store_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'state.sqlite';db=sqlite3.connect(database)
            try:
                db.execute('CREATE TABLE boards(id TEXT PRIMARY KEY, key TEXT)');db.execute('PRAGMA user_version=1');db.commit()
            finally:db.close()
            with self.assertRaises(ValueError):Store(database)


if __name__=='__main__':unittest.main()
