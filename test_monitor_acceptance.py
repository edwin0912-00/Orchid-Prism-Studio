import threading
import time
import unittest
from monitor import Monitor


class Pending:
    def pending(self):
        return [{'id':'fixture','runtime':'antigravity','native_id':'fixture-native','created_at':1}]


class MonitorAcceptance(unittest.TestCase):
    def test_long_outage_cooldown_is_finite_and_respects_configured_interval(self):
        class Observer:
            def observe(self,attempt):raise RuntimeError('fixture outage')
        monitor=Monitor(Pending(),Observer(),interval=120,max_parallel=1)
        monitor._tracking['fixture']={'fail_count':2000}
        before=time.monotonic()
        monitor._probe('fixture')
        self.assertGreaterEqual(monitor._tracking['fixture']['next_due'],before+120)

    def wait_for(self,condition):
        end=time.monotonic()+3
        while time.monotonic()<end:
            if condition():return
            time.sleep(0.01)
        self.fail('monitor condition timed out')

    def test_reconciliation_response_counts_as_failed_observation(self):
        class Observer:
            def observe(self,attempt):return {'state':'needs_reconcile'}
        monitor=Monitor(Pending(),Observer(),interval=0.02,max_parallel=1)
        monitor.start()
        try:
            self.wait_for(lambda:monitor.snapshot()['error_count']>0)
            self.assertEqual(monitor.snapshot()['observed_count'],0)
        finally:self.assertTrue(monitor.stop())

    def test_database_failure_is_visible_without_raw_exception(self):
        class Broken:
            def pending(self):raise RuntimeError('private fixture content must not leak')
        monitor=Monitor(Broken(),object(),interval=0.02,max_parallel=1)
        monitor.start()
        try:
            self.wait_for(lambda:monitor.snapshot()['error_count']>0)
            self.assertNotIn('private fixture',str(monitor.snapshot()))
        finally:self.assertTrue(monitor.stop())

    def test_start_during_timed_out_stop_cannot_revive_polling(self):
        started=threading.Event();release=threading.Event();calls=[]
        class Observer:
            def observe(self,attempt):
                calls.append(attempt);started.set();release.wait(3)
        monitor=Monitor(Pending(),Observer(),interval=0.02,max_parallel=1)
        monitor.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertFalse(monitor.stop(timeout=0.01))
            monitor.start()
            release.set()
            time.sleep(0.2)
            self.assertEqual(calls,['fixture'])
        finally:release.set();self.assertTrue(monitor.stop())


if __name__=='__main__':unittest.main()
