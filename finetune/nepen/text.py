"""Text normalization, script detection and chunking shared by data prep, training and serving."""

from __future__ import annotations

import re
import unicodedata
from typing import List

ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff\u2060"
_WHITESPACE_RE = re.compile(r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f\ua8e0-\ua8ff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[।!?\.])\s+|(?<=[।!?])(?=[\u0900-\u097f])")
_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

NEPALI_DANDA = "।"
SENTENCE_END_CHARS = ("।", "?", "!", ".")


def normalize_text(text: str) -> str:
    """Normalizes unicode form, strips control/zero-width characters and collapses whitespace."""
    if not text:
        return ""
    cleaned = unicodedata.normalize("NFC", str(text))
    cleaned = cleaned.translate({ord(ch): None for ch in ZERO_WIDTH_CHARS})
    cleaned = _CONTROL_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    return cleaned.strip()


def normalize_devanagari_digits(text: str) -> str:
    """Maps Devanagari digits to ASCII digits, as English output should not keep them."""
    return text.translate(_DEVANAGARI_DIGITS)


def devanagari_ratio(text: str) -> float:
    """Fraction of non-space characters written in Devanagari script."""
    if not text:
        return 0.0
    stripped = "".join(ch for ch in text if not ch.isspace())
    if not stripped:
        return 0.0
    return len(_DEVANAGARI_RE.findall(stripped)) / len(stripped)


def latin_ratio(text: str) -> float:
    """Fraction of non-space characters written in the Latin alphabet."""
    if not text:
        return 0.0
    stripped = "".join(ch for ch in text if not ch.isspace())
    if not stripped:
        return 0.0
    return len(_LATIN_RE.findall(stripped)) / len(stripped)


def has_devanagari(text: str) -> bool:
    return bool(_DEVANAGARI_RE.search(text or ""))


def sentence_split(text: str) -> List[str]:
    """Splits Nepali or English prose into sentences without dropping punctuation."""
    if not text or not text.strip():
        return []
    normalized = normalize_text(text)
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(normalized)]
    sentences = [part for part in parts if part]
    if not sentences:
        return [normalized] if normalized else []
    merged: List[str] = []
    for sentence in sentences:
        if merged and len(sentence) <= 2 and not sentence[-1] in SENTENCE_END_CHARS:
            merged[-1] = f"{merged[-1]} {sentence}"
            continue
        merged.append(sentence)
    return merged


def chunk_text(text: str, max_chars: int) -> List[str]:
    """Packs sentences into chunks of at most ``max_chars`` characters."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    normalized = normalize_text(text)
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [normalized]
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
    for sentence in sentence_split(normalized):
        while len(sentence) > max_chars:
            if current:
                chunks.append(" ".join(current))
                current, current_len = [], 0
            chunks.append(sentence[:max_chars])
            sentence = sentence[max_chars:]
        extra = len(sentence) + (1 if current else 0)
        if current_len + extra > max_chars:
            chunks.append(" ".join(current))
            current, current_len = [sentence], len(sentence)
            continue
        current.append(sentence)
        current_len += extra
    if current:
        chunks.append(" ".join(current))
    return chunks


def truncate_words(text: str, max_words: int) -> str:
    """Soft-trims a summary to ``max_words`` words on a sentence boundary when possible."""
    if max_words <= 0:
        return text
    words = text.split()
    if len(words) <= max_words:
        return text
    return " ".join(words[:max_words]).rstrip(" ,;:")
