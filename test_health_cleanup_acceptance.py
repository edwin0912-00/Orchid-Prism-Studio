"""Root-owned scenarios independent of worker-authored tests."""
import itertools
from pathlib import Path
import tempfile
import unittest

from health import normalize_quota, eligible_routes, route_health
from cleanup import register_file, cleanup_files


class StageAcceptance(unittest.TestCase):
    def test_all_eight_provider_combinations(self):
        for flags in itertools.product((False, True), repeat=3):
            routes = []
            for index, (provider, ready) in enumerate(zip(('codex', 'claude', 'antigravity'), flags)):
                quota = normalize_quota(20, 10080, 1000, 100, provider)
                routes.append({'id': provider, 'provider': provider,
                    'model': 'example-antigravity-model' if provider == 'antigravity' else 'test-model',
                    'priority': index, 'capabilities': ['code'], 'quota_scope_id': provider,
                    'health': {'identity_verified': True, 'availability': 'available' if ready else 'unavailable',
                               'checked_at': 100, 'quota': quota}})
            selected = eligible_routes(routes, set(('codex', 'claude', 'antigravity')), 'code', 110)
            self.assertEqual({r['id'] for r in selected}, {r['id'] for r, ready in zip(routes, flags) if ready})

    def test_unknown_stale_and_shared_quota(self):
        unknown = {'identity_verified': True, 'availability': 'available', 'checked_at': 100, 'quota': None}
        self.assertNotEqual(route_health(unknown, 110), 'ready')
        quota = normalize_quota(20, 10080, 1000, 100, 'shared')
        stale = {**unknown, 'quota': quota}
        self.assertNotEqual(route_health(stale, 200), 'ready')
        routes = [{'id': str(i), 'provider': 'codex', 'model': 'fixture', 'capabilities': ['code'],
                   'priority': i, 'quota_scope_id': 'shared', 'health': {**unknown,
                   'quota': normalize_quota(100 if i else 20, 10080, 1000, 100, 'shared')}} for i in range(2)]
        self.assertEqual(eligible_routes(routes, {'0', '1'}, 'code', 110), [])

    def test_cleanup_preserves_changed_and_final_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            paths = [root / name for name in ('scratch.txt', 'final.txt', 'changed.txt', 'foreign.txt')]
            for path in paths:
                path.write_text('original')
            receipts = [register_file(root, 'run-a', paths[0]),
                        register_file(root, 'run-a', paths[1], retention='final'),
                        register_file(root, 'run-a', paths[2])]
            paths[2].write_text('user changes')
            preview = cleanup_files(root, 'run-a', receipts, terminal=True, accepted=True, dry_run=True)
            self.assertEqual(preview['removed'], [])
            self.assertTrue(all(p.exists() for p in paths))
            report = cleanup_files(root, 'run-a', receipts, terminal=True, accepted=True, dry_run=False)
            self.assertFalse(paths[0].exists())
            self.assertTrue(all(p.exists() for p in paths[1:]))
            self.assertEqual(report['removed_bytes'], len('original'))

    def test_quota_has_its_own_clock_and_reset(self):
        for checked, reset in ((1, 1000), (100, 105), (120, 1000)):
            snapshot = {'identity_verified': True, 'availability': 'available', 'checked_at': 100,
                        'quota': normalize_quota(20, 10080, reset, checked, 'scope')}
            self.assertNotEqual(route_health(snapshot, 110), 'ready')
        route = {'id': 'x', 'provider': 'codex', 'model': 'test', 'capabilities': ['code'],
                 'quota_scope_id': 'scope', 'health': 'ready'}
        self.assertEqual(eligible_routes([route], {'x'}, 'code', 110), [])

    def test_cleanup_refuses_symlink_and_active_run(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / 'run'; root.mkdir()
            target = root / 'scratch'; target.write_text('fixture')
            receipt = register_file(root, 'r', target)
            outside = base / 'outside'; outside.write_text('retain')
            target.unlink(); target.symlink_to(outside)
            cleanup_files(root, 'r', [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertEqual(outside.read_text(), 'retain')
            self.assertTrue(target.is_symlink())
            other = root / 'other'; other.write_text('active')
            receipt = register_file(root, 'r', other)
            cleanup_files(root, 'r', [receipt], terminal=False, accepted=True, dry_run=False)
            self.assertTrue(other.exists())

    def test_git_root_and_missing_root_identity_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            git = root / '.git'; git.mkdir()
            index = git / 'index'; index.write_text('preserve')
            with self.assertRaises(ValueError):
                register_file(git, 'r', index)
            file = root / 'scratch'; file.write_text('owned')
            receipt = register_file(root, 'r', file)
            receipt.pop('root_inode')
            cleanup_files(root, 'r', [receipt], terminal=True, accepted=True, dry_run=False)
            self.assertTrue(file.exists())


if __name__ == '__main__':
    unittest.main()
