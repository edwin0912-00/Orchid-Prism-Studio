"""Optional integration tests for a configured Codex quota module."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import math
import os
from pathlib import Path
import unittest

QUOTA_MODULE_PATH = os.environ.get("PRISM_CODEX_QUOTA_TEST_MODULE", "").strip()
if not QUOTA_MODULE_PATH:
    raise unittest.SkipTest("Set PRISM_CODEX_QUOTA_TEST_MODULE to run the optional integration tests")
QUOTA_MODULE_PATH = Path(QUOTA_MODULE_PATH).expanduser()
if not QUOTA_MODULE_PATH.is_absolute() or not QUOTA_MODULE_PATH.is_file():
    raise unittest.SkipTest("PRISM_CODEX_QUOTA_TEST_MODULE must name an existing absolute file")
loader = importlib.machinery.SourceFileLoader("quota_test_module", str(QUOTA_MODULE_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
quota_module = importlib.util.module_from_spec(spec)
loader.exec_module(quota_module)

quota_from_snapshot = quota_module.quota_from_snapshot
BridgeError = quota_module.BridgeError


class TestQuotaFromSnapshotSuccess(unittest.TestCase):
    """Tests for successful quota extraction and field population."""

    def test_primary_weekly_window(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 25,
                        "resetsAt": 1700000000,
                    },
                    "secondary": {
                        "windowDurationMins": 60,
                        "usedPercent": 10,
                        "resetsAt": 1700000000,
                    },
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "primary")
        self.assertEqual(result["weekly_percent_left"], 75)
        self.assertEqual(result["weekly_used_percent"], 25)
        self.assertEqual(result["weekly_window_minutes"], 10080)
        self.assertEqual(result["weekly_resets_at"], 1700000000)
        self.assertIsInstance(result["weekly_reset"], str)
        self.assertTrue(len(result["weekly_reset"]) > 0)
        self.assertIsInstance(result["checked_at"], str)
        self.assertTrue(len(result["checked_at"]) > 0)

    def test_secondary_weekly_window(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 60,
                        "usedPercent": 5,
                        "resetsAt": 1700000000,
                    },
                    "secondary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 40,
                        "resetsAt": 1700000000,
                    },
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "secondary")
        self.assertEqual(result["weekly_percent_left"], 60)
        self.assertEqual(result["weekly_used_percent"], 40)
        self.assertEqual(result["weekly_window_minutes"], 10080)
        self.assertEqual(result["weekly_resets_at"], 1700000000)
        self.assertIsInstance(result["weekly_reset"], str)
        self.assertTrue(len(result["weekly_reset"]) > 0)
        self.assertIsInstance(result["checked_at"], str)
        self.assertTrue(len(result["checked_at"]) > 0)

    def test_float_used_percent(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 28.5,
                        "resetsAt": 1700000000,
                    }
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "primary")
        self.assertEqual(result["weekly_used_percent"], 28.5)
        self.assertAlmostEqual(result["weekly_percent_left"], 71.5, places=5)
        self.assertEqual(result["weekly_window_minutes"], 10080)

    def test_boundary_used_percent_zero_and_hundred(self):
        for used, expected_left in [(0, 100), (100, 0), (0.0, 100.0), (100.0, 0.0)]:
            with self.subTest(used=used):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": used,
                            "resetsAt": 1700000000,
                        }
                    }
                }
                result = quota_from_snapshot(snapshot)
                self.assertEqual(result["weekly_used_percent"], used)
                self.assertEqual(result["weekly_percent_left"], expected_left)

    def test_null_resets_at(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 15,
                        "resetsAt": None,
                    }
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertIsNone(result["weekly_resets_at"])
        self.assertIsNone(result["weekly_reset"])
        self.assertEqual(result["weekly_percent_left"], 85)
        self.assertEqual(result["weekly_used_percent"], 15)

    def test_omitted_resets_at(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "secondary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 20,
                    }
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertIsNone(result["weekly_resets_at"])
        self.assertIsNone(result["weekly_reset"])
        self.assertEqual(result["weekly_percent_left"], 80)
        self.assertEqual(result["weekly_used_percent"], 20)

    def test_epoch_zero_resets_at(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 30,
                        "resetsAt": 0,
                    }
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["weekly_resets_at"], 0)
        self.assertIsInstance(result["weekly_reset"], str)
        self.assertTrue(len(result["weekly_reset"]) > 0)

    def test_float_resets_at(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 30,
                        "resetsAt": 1700000000.5,
                    }
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["weekly_resets_at"], 1700000000.5)
        self.assertIsInstance(result["weekly_reset"], str)
        self.assertTrue(len(result["weekly_reset"]) > 0)

    def test_fallback_when_rate_limits_by_limit_id_absent(self):
        snapshot = {
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 12,
                    "resetsAt": 1700000000,
                }
            }
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "primary")
        self.assertEqual(result["weekly_used_percent"], 12)
        self.assertEqual(result["weekly_percent_left"], 88)

    def test_fallback_when_rate_limits_by_limit_id_empty(self):
        snapshot = {
            "rateLimitsByLimitId": {},
            "rateLimits": {
                "secondary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 45,
                    "resetsAt": 1700000000,
                }
            },
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "secondary")
        self.assertEqual(result["weekly_used_percent"], 45)
        self.assertEqual(result["weekly_percent_left"], 55)

    def test_fallback_when_codex_key_absent(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "other_tool": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 99,
                    }
                }
            },
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 18,
                    "resetsAt": 1700000000,
                }
            },
        }
        result = quota_from_snapshot(snapshot)
        self.assertEqual(result["source"], "primary")
        self.assertEqual(result["weekly_used_percent"], 18)
        self.assertEqual(result["weekly_percent_left"], 82)


class TestQuotaFromSnapshotWindowSelection(unittest.TestCase):
    """Tests for window duration filtering and duplicate window rejection."""

    def test_wrong_duration_raises(self):
        for durations in [(60, 300), (60, None), (300, 720), (1440, 60)]:
            with self.subTest(durations=durations):
                d1, d2 = durations
                snapshot = {
                    "rateLimitsByLimitId": {
                        "codex": {
                            "primary": {"windowDurationMins": d1, "usedPercent": 10},
                            "secondary": {"windowDurationMins": d2, "usedPercent": 20} if d2 else None,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_single_window_wrong_duration_raises(self):
        snapshot = {
            "rateLimits": {
                "primary": {"windowDurationMins": 60, "usedPercent": 10}
            }
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_missing_window_duration_raises(self):
        snapshot = {
            "rateLimits": {
                "primary": {"usedPercent": 10}
            }
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_duplicate_windows_raise(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"windowDurationMins": 10080, "usedPercent": 10},
                    "secondary": {"windowDurationMins": 10080, "usedPercent": 20},
                }
            }
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_neither_primary_nor_secondary_is_valid_dict(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": None,
                    "secondary": "invalid",
                }
            }
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)


class TestQuotaFromSnapshotValueValidation(unittest.TestCase):
    """Tests for usedPercent and resetsAt value validation."""

    def test_bool_used_percent_raises(self):
        for bool_val in [True, False]:
            with self.subTest(bool_val=bool_val):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": bool_val,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_numeric_bounds_used_percent_raises(self):
        for invalid_val in [-1, -0.01, -100, 101, 100.01, 150]:
            with self.subTest(invalid_val=invalid_val):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": invalid_val,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_nan_and_inf_used_percent_raises(self):
        for invalid_float in [float("nan"), float("inf"), float("-inf"), math.nan, math.inf]:
            with self.subTest(invalid_float=invalid_float):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": invalid_float,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_non_numeric_used_percent_raises(self):
        for invalid_type_val in ["50", [50], {"percent": 50}, None]:
            with self.subTest(invalid_type_val=invalid_type_val):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": invalid_type_val,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_invalid_resets_at_raises(self):
        for invalid_reset in [
            True,
            False,
            -1,
            -1000,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            "2026-09-20T00:00:00Z",
            "1700000000",
            [1700000000],
            {"time": 1700000000},
        ]:
            with self.subTest(invalid_reset=invalid_reset):
                snapshot = {
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": 20,
                            "resetsAt": invalid_reset,
                        }
                    }
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)


class TestQuotaFromSnapshotMalformedPreferredBucket(unittest.TestCase):
    """Tests asserting no fallback occurs when rateLimitsByLimitId.codex is explicitly present but malformed."""

    def test_malformed_codex_none_no_fallback(self):
        snapshot = {
            "rateLimitsByLimitId": {"codex": None},
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 10,
                }
            },
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_malformed_codex_not_a_dict_no_fallback(self):
        for invalid_codex in ["not_a_dict", 123, [10080], True]:
            with self.subTest(invalid_codex=invalid_codex):
                snapshot = {
                    "rateLimitsByLimitId": {"codex": invalid_codex},
                    "rateLimits": {
                        "primary": {
                            "windowDurationMins": 10080,
                            "usedPercent": 10,
                        }
                    },
                }
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(snapshot)

    def test_malformed_codex_empty_dict_no_fallback(self):
        snapshot = {
            "rateLimitsByLimitId": {"codex": {}},
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 10,
                }
            },
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_malformed_codex_missing_10080_window_no_fallback(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 60,
                        "usedPercent": 10,
                    }
                }
            },
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 10,
                }
            },
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_malformed_codex_invalid_used_percent_no_fallback(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 10080,
                        "usedPercent": -5,
                    }
                }
            },
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 10,
                }
            },
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_malformed_codex_duplicate_10080_no_fallback(self):
        snapshot = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"windowDurationMins": 10080, "usedPercent": 10},
                    "secondary": {"windowDurationMins": 10080, "usedPercent": 20},
                }
            },
            "rateLimits": {
                "primary": {
                    "windowDurationMins": 10080,
                    "usedPercent": 10,
                }
            },
        }
        with self.assertRaises(BridgeError):
            quota_from_snapshot(snapshot)

    def test_empty_snapshot_raises(self):
        with self.assertRaises(BridgeError):
            quota_from_snapshot({})

    def test_non_dict_snapshot_raises(self):
        for invalid_snapshot in [None, "invalid", 123, []]:
            with self.subTest(invalid_snapshot=invalid_snapshot):
                with self.assertRaises(BridgeError):
                    quota_from_snapshot(invalid_snapshot)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
