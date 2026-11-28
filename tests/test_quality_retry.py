import unittest

from scan_core.models import FORCED_DISABLED_OPTIONS
from scan_core.quality_retry import (
    is_better_quality, quality_rank, repetition_retry_payload, should_retry_repetition,
)


class QualityRetryTests(unittest.TestCase):
    def test_retry_requires_rejection_repetition_and_enabled(self):
        report = {"passed": False, "issues": [{"code": "REPETITION_LOOP_DETECTED"}]}
        self.assertTrue(should_retry_repetition(report))
        self.assertFalse(should_retry_repetition(report, enabled=False))
        self.assertFalse(should_retry_repetition({**report, "passed": True}))
        self.assertFalse(should_retry_repetition({"passed": False, "issues": []}))
        self.assertFalse(should_retry_repetition({}))

    def test_remedy_is_fresh_and_enforces_disabled_options(self):
        original = {"minPixels": 100, "temperature": 0.9, "useChartRecognition": True}
        retry = repetition_retry_payload(original)
        self.assertEqual(original["temperature"], 0.9)
        self.assertTrue(original["useChartRecognition"])
        self.assertEqual(retry["minPixels"], 100)
        self.assertEqual(retry["repetitionPenalty"], 1.2)
        self.assertEqual(retry["temperature"], 0.1)
        for key, value in FORCED_DISABLED_OPTIONS.items():
            self.assertEqual(retry[key], value)
        self.assertEqual(repetition_retry_payload(None)["repetitionPenalty"], 1.2)

    def test_passed_dominates_score_and_ties_keep_first(self):
        first = {"passed": False, "score": 95}
        better = {"passed": True, "score": 60}
        self.assertTrue(is_better_quality(better, first))
        self.assertFalse(is_better_quality(first, better))
        self.assertFalse(is_better_quality(better, better))
        self.assertTrue(is_better_quality({"passed": False, "score": 96}, first))
        self.assertEqual(quality_rank({"score": None}), (False, 0))


if __name__ == "__main__":
    unittest.main()
