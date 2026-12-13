import time
import threading
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from provider_health import collect, HealthCache


class ProviderHealthTests(unittest.TestCase):
    def test_native_probe_reports_credential_conflict_without_values(self):
        with patch.dict('os.environ',{'ANTHROPIC_API_KEY':'private-value'}):
            value=collect('claude')
        self.assertEqual(value['state'],'unavailable')
        self.assertIn('ANTHROPIC_API_KEY',value['conflicting_variables'])
        self.assertNotIn('private-value',str(value))

    def test_exact_claude_profile_and_percentage_semantics(self):
        doctor = {'config_dir':'/fixture/.config/orchid/provider-profiles/claude','secure_dir':'/fixture/.config/orchid/provider-profiles/claude-secure',
                  'identity':{'loggedIn':True,'authMethod':'claude.ai','apiProvider':'firstParty'}}
        usage = {'weekly_percent':66,'weekly_percent_kind':'left','source':'Claude Code /usage',
                 'checked_at':datetime.now(timezone.utc).isoformat()}
        calls=[]; responses = iter([doctor,usage])
        with patch.dict('os.environ', {
            'PRISM_CLAUDE_HEALTH_BRIDGE': '/fixture/health-bridge',
            'PRISM_CLAUDE_PROFILE': '/fixture/.config/orchid/provider-profiles/claude',
            'PRISM_CLAUDE_SECURE_PROFILE': '/fixture/.config/orchid/provider-profiles/claude-secure',
        }, clear=False):
            value = collect('claude','/fixture',read=lambda argv:(calls.append(argv),next(responses))[1])
        self.assertEqual(value['state'],'ready')
        self.assertEqual(value['quota']['used_percent'],34)
        self.assertTrue(all(call[0].endswith('python3') or 'python' in call[0] for call in calls))
        doctor['config_dir'] = '/other-profile'
        with patch.dict('os.environ', {
            'PRISM_CLAUDE_HEALTH_BRIDGE': '/fixture/health-bridge',
            'PRISM_CLAUDE_PROFILE': '/fixture/.config/orchid/provider-profiles/claude',
            'PRISM_CLAUDE_SECURE_PROFILE': '/fixture/.config/orchid/provider-profiles/claude-secure',
        }, clear=False):
            self.assertIsNone(collect('claude','/fixture',read=lambda argv:doctor)['quota'])

    def test_agy_auth_does_not_invent_quota(self):
        value = collect('antigravity','/fixture',native_probe=lambda provider: {
            'checked_at': datetime.now(timezone.utc).isoformat(),
            'identity_verified': True, 'availability': 'available',
        })
        self.assertTrue(value['identity_verified'])
        self.assertEqual(value['state'],'unknown')
        self.assertIsNone(value['quota'])

    def test_agy_legacy_probe_requires_explicit_native_probe(self):
        value = collect('antigravity','/fixture',read=lambda argv:self.fail('unexpected local probe'))
        self.assertEqual(value['availability'], 'unknown')
        self.assertEqual(value['source'], 'configured native probe required')

    def test_failure_is_redacted_and_other_provider_still_works(self):
        def fail(argv): raise ValueError('secret-should-not-leak')
        self.assertNotIn('secret',str(collect('claude','/fixture',read=fail)))
        self.assertEqual(collect('antigravity','/fixture',native_probe=lambda provider: {
            'checked_at': datetime.now(timezone.utc).isoformat(),
            'identity_verified': True, 'availability': 'available',
        })['availability'],'available')

    def test_failure_exposes_type_not_message(self):
        value=collect('antigravity','/fixture',native_probe=lambda provider:(_ for _ in ()).throw(ValueError('PRIVATE_FAILURE')))
        self.assertEqual(value['probe_error_kind'],'ValueError')
        self.assertNotIn('PRIVATE_FAILURE',str(value))

    def test_cache_does_not_refresh_timestamps_or_share_mutable_policy(self):
        calls=[]
        def probe(provider):
            calls.append(provider)
            return {'checked_at':time.time(),'quota':None,'availability':'unknown'}
        cache=HealthCache(probe)
        first=cache.get('claude'); first['availability']='available'
        second=cache.get('claude')
        self.assertEqual(second['availability'],'unknown')
        self.assertEqual(first['checked_at'],second['checked_at'])
        self.assertEqual(calls,['claude'])
        cache.ttl=0
        cache.get('claude')
        self.assertEqual(len(calls),2)

    def test_slow_route_does_not_block_other_provider(self):
        entered = threading.Event()
        release = threading.Event()
        other_done = threading.Event()

        def probe(provider):
            if provider == 'codex':
                entered.set()
                release.wait(5)
            return {'checked_at': time.time(), 'quota': None, 'availability': 'unknown'}

        cache = HealthCache(probe)
        slow = threading.Thread(target=lambda: cache.get('codex'))
        other = threading.Thread(target=lambda: (cache.get('claude'), other_done.set()))
        slow.start()
        try:
            self.assertTrue(entered.wait(2))
            other.start()
            self.assertTrue(other_done.wait(2), 'an unrelated provider waited for Codex')
        finally:
            release.set()
            slow.join(5)
            if other.ident is not None:
                other.join(5)

    def test_concurrent_reads_share_one_probe_for_same_route(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def probe(provider):
            calls.append(provider)
            entered.set()
            release.wait(5)
            return {'checked_at': time.time(), 'quota': None, 'availability': 'unknown'}

        cache = HealthCache(probe)
        first = threading.Thread(target=lambda: cache.get('codex'))
        second = threading.Thread(target=lambda: cache.get('codex'))
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            second.start()
        finally:
            release.set()
            first.join(5)
            if second.ident is not None:
                second.join(5)
        self.assertEqual(calls, ['codex'])


if __name__ == '__main__': unittest.main()
