import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nepen.metrics import (
    MissingMetricDependency,
    available_metrics,
    clean_prediction,
    corpus_bleu,
    corpus_chrf,
    rouge_scores,
    score_summaries,
    score_translations,
)

try:
    import sacrebleu  # noqa: F401

    HAS_SACREBLEU = True
except ImportError:
    HAS_SACREBLEU = False

try:
    import rouge_score  # noqa: F401

    HAS_ROUGE = True
except ImportError:
    HAS_ROUGE = False


class TestCleanPrediction(unittest.TestCase):
    def test_normalizes_digits_and_spacing(self):
        self.assertEqual(clean_prediction("  Rates fell २०८१ .  "), "Rates fell 2081 .")
        self.assertEqual(clean_prediction("उनले भने ।"), "उनले भने।")

    def test_alignment_is_validated(self):
        with self.assertRaises(ValueError):
            corpus_chrf(["a"], ["b", "c"])
        with self.assertRaises(ValueError):
            corpus_bleu([], [])


@unittest.skipUnless(HAS_SACREBLEU, "sacrebleu not installed")
class TestTranslationMetrics(unittest.TestCase):
    def test_identical_text_scores_maximum(self):
        references = ["The Prime Minister addressed parliament today."]
        self.assertAlmostEqual(corpus_bleu(references, references), 100.0)
        self.assertAlmostEqual(corpus_chrf(references, references), 100.0)

    def test_different_text_scores_lower_than_identical(self):
        references = ["The finance minister is preparing to unveil the budget."]
        close = ["The finance minister is preparing the budget."]
        far = ["Nepal Rastra Bank lowered its policy rate."]
        self.assertGreater(corpus_chrf(close, references), corpus_chrf(far, references))

    def test_score_translations_reports_both_metrics(self):
        scores = score_translations(["Nepal"], ["Nepal"])
        self.assertEqual(set(scores), {"bleu", "chrf", "n"})
        self.assertEqual(scores["n"], 1)


@unittest.skipUnless(HAS_ROUGE, "rouge-score not installed")
class TestSummaryMetrics(unittest.TestCase):
    def test_partial_overlap_produces_rouge(self):
        scores = rouge_scores(
            ["The minister unveiled the budget in parliament."],
            ["The finance minister unveiled the budget in parliament on Sunday."],
        )
        self.assertGreater(scores["rouge1"], 50.0)
        self.assertGreater(scores["rougeL"], 0.0)

    def test_score_summaries_includes_count(self):
        scores = score_summaries(["The budget was unveiled."], ["The budget was unveiled."])
        self.assertEqual(scores["n"], 1)
        self.assertAlmostEqual(scores["rouge1"], 100.0)


class TestMetricAvailability(unittest.TestCase):
    def test_available_metrics_reports_installed_families(self):
        found = available_metrics()
        self.assertIsInstance(found, list)
        if HAS_SACREBLEU:
            self.assertIn("chrf", found)

    def test_missing_dependency_error_is_specific(self):
        self.assertTrue(issubclass(MissingMetricDependency, RuntimeError))
        with self.assertRaises(MissingMetricDependency):
            from nepen.metrics import _require

            _require("module_that_does_not_exist_ne pen", "nothing")


if __name__ == "__main__":
    unittest.main()
