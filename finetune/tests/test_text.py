import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nepen.text import (
    chunk_text,
    devanagari_ratio,
    has_devanagari,
    latin_ratio,
    normalize_devanagari_digits,
    normalize_text,
    sentence_split,
    truncate_words,
)


class TestNormalizeText(unittest.TestCase):
    def test_strips_zero_width_controls_and_collapses_whitespace(self):
        raw = "  प्रधानमन्त्रीले\u200b  आज\tसंसदमा\u00a0सम्बोधन गरे। \n\n"
        self.assertEqual(normalize_text(raw), "प्रधानमन्त्रीले आज संसदमा सम्बोधन गरे।")

    def test_handles_empty_and_none_like_input(self):
        self.assertEqual(normalize_text(""), "")
        self.assertEqual(normalize_text(None), "")

    def test_normalizes_devanagari_digits(self):
        self.assertEqual(normalize_devanagari_digits("२०८१ साल"), "2081 साल")


class TestScriptRatios(unittest.TestCase):
    def test_devanagari_and_latin_ratios(self):
        self.assertGreater(devanagari_ratio("नेपाल सरकार"), 0.9)
        self.assertLess(devanagari_ratio("Nepal government"), 0.01)
        self.assertGreater(latin_ratio("Nepal government"), 0.9)
        self.assertEqual(devanagari_ratio(""), 0.0)
        self.assertTrue(has_devanagari("काठमाडौं"))
        self.assertFalse(has_devanagari("Kathmandu"))


class TestSentenceSplit(unittest.TestCase):
    def test_splits_on_danda_and_keeps_punctuation(self):
        text = "उनले भने। संसद बैठक स्थगित भयो। अर्को साता बस्नेछ।"
        self.assertEqual(
            sentence_split(text),
            ["उनले भने।", "संसद बैठक स्थगित भयो।", "अर्को साता बस्नेछ।"],
        )

    def test_splits_english_and_returns_empty_for_blank(self):
        self.assertEqual(sentence_split("Rates fell. Exporters cheered."), ["Rates fell.", "Exporters cheered."])
        self.assertEqual(sentence_split("   "), [])


class TestChunking(unittest.TestCase):
    def test_short_text_is_a_single_chunk(self):
        self.assertEqual(chunk_text("नेपाल सरकारले नयाँ नीति ल्याएको छ।", 500), ["नेपाल सरकारले नयाँ नीति ल्याएको छ।"])

    def test_chunks_respect_the_character_budget(self):
        text = " ".join(["यो एक लामो वाक्य हो।"] * 40)
        chunks = chunk_text(text, 120)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 120 for chunk in chunks))
        self.assertEqual(" ".join(chunks).split(), " ".join(sentence_split(text)).split())

    def test_over_long_sentence_is_hard_split(self):
        chunks = chunk_text("क" * 250, 100)
        self.assertEqual([len(chunk) for chunk in chunks], [100, 100, 50])

    def test_rejects_non_positive_budget(self):
        with self.assertRaises(ValueError):
            chunk_text("नेपाल", 0)


class TestTruncateWords(unittest.TestCase):
    def test_trims_on_word_boundary(self):
        self.assertEqual(truncate_words("one two three four", 2), "one two")
        self.assertEqual(truncate_words("one two", 5), "one two")
        self.assertEqual(truncate_words("one two three", 0), "one two three")


if __name__ == "__main__":
    unittest.main()
