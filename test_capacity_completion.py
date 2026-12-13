import unittest

from capacity import useful_wave


class CapacityCompletionTests(unittest.TestCase):
    def test_useful_wave_respects_paths_pools_and_host_slots(self):
        tasks = [
            {"id": "one", "paths": ["src/one"], "account_pool_id": "p1"},
            {"id": "overlap", "paths": ["src/one"], "account_pool_id": "p1"},
            {"id": "two", "paths": ["src/two"], "account_pool_id": "p1"},
            {"id": "three", "paths": ["src/three"], "account_pool_id": "p2"},
        ]
        plan = useful_wave(tasks, host_resources={"cpu": 2},
                           account_pool_limits={"p1": 1, "p2": 1})
        self.assertEqual(plan["useful_tasks"], ["one", "three"])
        reasons = {item["task_id"]: item["reason"] for item in plan["blockers"]}
        self.assertEqual(reasons["overlap"], "path_overlap")
        self.assertEqual(reasons["two"], "account_pool_limit")
        self.assertFalse(plan["claim_real_worker_census"])


if __name__ == "__main__":
    unittest.main()
