"""Translation (BLEU/chrF) and summarization (ROUGE) scoring, with optional dependency handling."""

from __future__ import annotations

from typing import Dict, List, Sequence

from .text import normalize_devanagari_digits, normalize_text


class MissingMetricDependency(RuntimeError):
    """Raised when a metric library is not installed in the current environment."""


def _require(module: str, package: str):
    try:
        return __import__(module, fromlist=["_"])
    except ImportError as exc:
        raise MissingMetricDependency(
            f"{module} is required for this metric; install it with: pip install {package}"
        ) from exc


def available_metrics() -> List[str]:
    """Lists the metric families importable in the current environment."""
    found: List[str] = []
    for module, label in (("sacrebleu", "bleu"), ("sacrebleu", "chrf"), ("rouge_score", "rouge")):
        try:
            __import__(module)
        except ImportError:
            continue
        if label not in found:
            found.append(label)
    return found


def _check_alignment(hyps: Sequence[str], refs: Sequence[str]) -> None:
    if len(hyps) != len(refs):
        raise ValueError(f"prediction/reference count mismatch: {len(hyps)} != {len(refs)}")
    if not hyps:
        raise ValueError("no pairs to score")


def clean_prediction(text: str) -> str:
    """Normalizes a decoded hypothesis so punctuation and digits compare fairly with references."""
    cleaned = normalize_text(text)
    cleaned = normalize_devanagari_digits(cleaned)
    return cleaned.replace(" ।", "।").strip()


def _normalize_pairs(hyps: Sequence[str], refs: Sequence[str]) -> tuple:
    cleaned_hyps = [clean_prediction(text) for text in hyps]
    cleaned_refs = [normalize_text(text) for text in refs]
    return cleaned_hyps, cleaned_refs


def corpus_bleu(hyps: Sequence[str], refs: Sequence[str]) -> float:
    """Sentence-level BLEU averaged over the corpus, on a 0-100 scale."""
    _check_alignment(hyps, refs)
    sacrebleu = _require("sacrebleu", "sacrebleu")
    cleaned_hyps, cleaned_refs = _normalize_pairs(hyps, refs)
    scores: List[float] = []
    for hypothesis, reference in zip(cleaned_hyps, cleaned_refs):
        scores.append(sacrebleu.sentence_bleu(hypothesis, [reference]).score)
    return round(sum(scores) / len(scores), 4)


def corpus_chrf(hyps: Sequence[str], refs: Sequence[str]) -> float:
    """chrF2++ recall-oriented character n-gram score averaged per sentence, on a 0-100 scale."""
    _check_alignment(hyps, refs)
    sacrebleu = _require("sacrebleu", "sacrebleu")
    cleaned_hyps, cleaned_refs = _normalize_pairs(hyps, refs)
    scores: List[float] = []
    for hypothesis, reference in zip(cleaned_hyps, cleaned_refs):
        scores.append(sacrebleu.sentence_chrf(hypothesis, [reference], word_order=2).score)
    return round(sum(scores) / len(scores), 4)


def rouge_scores(hyps: Sequence[str], refs: Sequence[str]) -> Dict[str, float]:
    """ROUGE-1/2/L F-measures for English summaries, on a 0-100 scale."""
    _check_alignment(hyps, refs)
    rouge_module = _require("rouge_score.rouge_scorer", "rouge-score")
    scorer = rouge_module.RougeScorer(["rouge1", "rouge2", "rougeL"], use_stemmer=False)
    totals: Dict[str, float] = {"rouge1": 0.0, "rouge2": 0.0, "rougeL": 0.0}
    cleaned_hyps, cleaned_refs = _normalize_pairs(hyps, refs)
    for hypothesis, reference in zip(cleaned_hyps, cleaned_refs):
        result = scorer.score(reference, hypothesis)
        for key in totals:
            totals[key] += result[key].fmeasure
    return {key: round(100.0 * value / len(cleaned_hyps), 4) for key, value in totals.items()}


def score_translations(hyps: Sequence[str], refs: Sequence[str]) -> Dict[str, float]:
    """Returns BLEU and chrF for a batch of translations."""
    return {"bleu": corpus_bleu(hyps, refs), "chrf": corpus_chrf(hyps, refs), "n": len(hyps)}


def score_summaries(hyps: Sequence[str], refs: Sequence[str]) -> Dict[str, float]:
    """Returns ROUGE F-measures for a batch of English summaries."""
    scores = rouge_scores(hyps, refs)
    scores["n"] = len(hyps)
    return scores
