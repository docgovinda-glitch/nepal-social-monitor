"""Corpus loading, quality filtering, deduplication and train/dev/test splitting for ne->en translation and summarization."""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .config import TASK_TRANSLATE, validate_task
from .text import devanagari_ratio, has_devanagari, latin_ratio, normalize_text

SPLIT_NAMES: Tuple[str, ...] = ("train", "dev", "test")
SUPPORTED_PAIR_SUFFIXES: Tuple[str, ...] = (".jsonl", ".json", ".tsv", ".csv", ".txt")
DEFAULT_DATA_DIR = "finetune/data/processed"


@dataclass(frozen=True)
class Record:
    """A single supervised pair: Nepali source text and its English target."""

    task: str
    source: str
    target: str
    origin: str = ""

    def to_dict(self) -> Dict[str, str]:
        payload = {"task": self.task, "source": self.source, "target": self.target}
        if self.origin:
            payload["origin"] = self.origin
        return payload


@dataclass
class PrepareConfig:
    """Quality gates applied before a pair reaches the trainer."""

    min_source_chars: int = 2
    max_source_chars: int = 6000
    min_target_chars: int = 2
    max_target_chars: int = 6000
    min_source_devanagari_ratio: float = 0.15
    max_target_devanagari_ratio: float = 0.2
    max_length_ratio: float = 8.0
    dev_ratio: float = 0.02
    test_ratio: float = 0.02
    seed: int = 7

    def validate(self) -> "PrepareConfig":
        if self.dev_ratio < 0 or self.test_ratio < 0 or self.dev_ratio + self.test_ratio >= 1:
            raise ValueError("dev_ratio + test_ratio must be within [0, 1)")
        if self.min_source_chars < 1 or self.min_target_chars < 1:
            raise ValueError("minimum character gates must be positive")
        if self.max_source_chars <= self.min_source_chars or self.max_target_chars <= self.min_target_chars:
            raise ValueError("maximum character gates must exceed the minimums")
        return self


def record_from_mapping(mapping: Mapping[str, Any], origin: str = "") -> Record:
    """Builds a Record from a decoded JSON object, raising ValueError on a malformed row."""
    if not isinstance(mapping, Mapping):
        raise ValueError(f"expected an object, got {type(mapping).__name__}")
    missing = [key for key in ("task", "source", "target") if key not in mapping]
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")
    task = validate_task(str(mapping["task"]))
    source = normalize_text(mapping["source"])
    target = normalize_text(mapping["target"])
    if not source or not target:
        raise ValueError("source and target must be non-empty")
    return Record(task=task, source=source, target=target, origin=origin)


def _read_jsonl(path: str) -> List[Record]:
    records: List[Record] = []
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
            records.append(record_from_mapping(payload, origin=f"{path}:{lineno}"))
    return records


def _read_json_array(path: str) -> List[Record]:
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = payload if isinstance(payload, list) else payload.get("records") if isinstance(payload, dict) else None
    if rows is None:
        raise ValueError(f"{path}: expected a JSON list of records")
    return [record_from_mapping(row, origin=f"{path}:{index}") for index, row in enumerate(rows)]


def _read_delimited(path: str, default_task: Optional[str]) -> List[Record]:
    if not default_task:
        raise ValueError(f"{path}: --task is required for tab/csv pair files")
    task = validate_task(default_task)
    delimiter = "\t" if path.endswith(".tsv") else ","
    records: List[Record] = []
    with open(path, "r", encoding="utf-8-sig") as handle:
        for lineno, raw in enumerate(handle, start=1):
            line = raw.rstrip("\n")
            if not line.strip():
                continue
            columns = line.split(delimiter)
            if len(columns) < 2:
                raise ValueError(f"{path}:{lineno}: expected source{delimiter}target pair")
            source = normalize_text(columns[0])
            target = normalize_text(delimiter.join(columns[1:]))
            if not source or not target:
                continue
            records.append(Record(task=task, source=source, target=target, origin=f"{path}:{lineno}"))
    return records


def load_records(paths: Sequence[str], default_task: Optional[str] = None) -> List[Record]:
    """Loads pairs from JSONL, JSON or two-column TSV/CSV files."""
    records: List[Record] = []
    for path in paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"corpus file not found: {path}")
        lower = path.lower()
        if not lower.endswith(SUPPORTED_PAIR_SUFFIXES):
            raise ValueError(f"{path}: unsupported corpus format, use one of {', '.join(SUPPORTED_PAIR_SUFFIXES)}")
        if lower.endswith(".jsonl") or lower.endswith(".txt"):
            records.extend(_read_jsonl(path))
        elif lower.endswith(".json"):
            records.extend(_read_json_array(path))
        else:
            records.extend(_read_delimited(path, default_task))
    return records


def filter_records(records: Iterable[Record], config: PrepareConfig) -> Tuple[List[Record], Counter]:
    """Drops low-quality pairs and returns the survivors plus per-reason drop counts."""
    config.validate()
    kept: List[Record] = []
    dropped: Counter = Counter()
    for record in records:
        src_len = len(record.source)
        tgt_len = len(record.target)
        if src_len < config.min_source_chars:
            dropped["source_too_short"] += 1
            continue
        if tgt_len < config.min_target_chars:
            dropped["target_too_short"] += 1
            continue
        if src_len > config.max_source_chars:
            dropped["source_too_long"] += 1
            continue
        if tgt_len > config.max_target_chars:
            dropped["target_too_long"] += 1
            continue
        if not has_devanagari(record.source):
            dropped["source_not_devanagari"] += 1
            continue
        if devanagari_ratio(record.source) < config.min_source_devanagari_ratio:
            dropped["source_low_devanagari_ratio"] += 1
            continue
        if devanagari_ratio(record.target) > config.max_target_devanagari_ratio:
            dropped["target_not_english"] += 1
            continue
        ratio = tgt_len / src_len
        if ratio > config.max_length_ratio or ratio < 1 / config.max_length_ratio:
            dropped["length_ratio_outlier"] += 1
            continue
        kept.append(record)
    return kept, dropped


def dedupe_records(records: Iterable[Record]) -> Tuple[List[Record], int]:
    """Removes repeated sources inside a task, keeping the first occurrence."""
    seen = set()
    kept: List[Record] = []
    dropped = 0
    for record in records:
        key = (record.task, normalize_text(record.source).lower())
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        kept.append(record)
    return kept, dropped


def split_records(records: Sequence[Record], config: PrepareConfig) -> Dict[str, List[Record]]:
    """Splits each task independently so every split keeps a share of both tasks."""
    grouped: Dict[str, List[Record]] = {}
    for record in records:
        grouped.setdefault(record.task, []).append(record)
    splits: Dict[str, List[Record]] = {name: [] for name in SPLIT_NAMES}
    for task in sorted(grouped):
        rows = list(grouped[task])
        rng = random.Random(f"{config.seed}:{task}")
        rng.shuffle(rows)
        total = len(rows)
        dev_n = max(1, int(round(total * config.dev_ratio))) if total >= 20 and config.dev_ratio > 0 else 0
        test_n = max(1, int(round(total * config.test_ratio))) if total >= 20 and config.test_ratio > 0 else 0
        if dev_n + test_n >= total:
            dev_n = test_n = 0
        splits["test"].extend(rows[:test_n])
        splits["dev"].extend(rows[test_n:test_n + dev_n])
        splits["train"].extend(rows[test_n + dev_n:])
    for name in SPLIT_NAMES:
        splits[name].sort(key=lambda row: (row.task, row.source))
    return splits


def dataset_summary(records: Sequence[Record], dropped: Optional[Counter] = None) -> Dict[str, Any]:
    """Builds the human-readable statistics returned by the preparation CLI."""
    per_task: Dict[str, Dict[str, float]] = {}
    for task in sorted({row.task for row in records}):
        rows = [row for row in records if row.task == task]
        src_lengths = sorted(len(row.source) for row in rows)
        tgt_lengths = sorted(len(row.target) for row in rows)
        per_task[task] = {
            "records": len(rows),
            "mean_source_chars": round(sum(src_lengths) / len(rows), 1),
            "p95_source_chars": src_lengths[min(len(src_lengths) - 1, int(len(src_lengths) * 0.95))],
            "mean_target_chars": round(sum(tgt_lengths) / len(rows), 1),
            "p95_target_chars": tgt_lengths[min(len(tgt_lengths) - 1, int(len(tgt_lengths) * 0.95))],
            "mean_source_devanagari_ratio": round(
                sum(devanagari_ratio(row.source) for row in rows) / len(rows), 3
            ),
            "mean_target_latin_ratio": round(sum(latin_ratio(row.target) for row in rows) / len(rows), 3),
        }
    return {
        "total": len(records),
        "per_task": per_task,
        "dropped": dict(sorted((dropped or Counter()).items())),
    }


def format_summary(summary: Mapping[str, Any]) -> str:
    lines = [f"kept {summary['total']} pairs"]
    for task, stats in summary["per_task"].items():
        lines.append(
            f"  {task}: {stats['records']} pairs | source mean {stats['mean_source_chars']} chars "
            f"(p95 {stats['p95_source_chars']}) | target mean {stats['mean_target_chars']} chars "
            f"(p95 {stats['p95_target_chars']}) | devanagari {stats['mean_source_devanagari_ratio']}"
        )
    dropped = summary.get("dropped") or {}
    if dropped:
        lines.append("  dropped: " + ", ".join(f"{reason}={count}" for reason, count in dropped.items()))
    return "\n".join(lines)


def write_records(records: Iterable[Record], path: str) -> int:
    """Writes records as JSONL (one object per line) using UTF-8 without ASCII escaping."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    written = 0
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            written += 1
    return written


def read_split(data_dir: str, split: str) -> List[Record]:
    """Reads a ``train.jsonl`` / ``dev.jsonl`` / ``test.jsonl`` split from a processed data directory."""
    if split not in SPLIT_NAMES:
        raise ValueError(f"split must be one of {', '.join(SPLIT_NAMES)}")
    path = os.path.join(data_dir, f"{split}.jsonl")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"split file not found: {path}")
    return load_records([path])


def task_records(records: Iterable[Record], tasks: Sequence[str]) -> List[Record]:
    """Keeps only the records whose task is enabled for the current training run."""
    enabled = {validate_task(task) for task in tasks}
    return [record for record in records if record.task in enabled]


def prepare_dataset(
    records: Sequence[Record],
    output_dir: str = DEFAULT_DATA_DIR,
    config: Optional[PrepareConfig] = None,
) -> Dict[str, Any]:
    """Filters, dedupes, splits and writes a training corpus, returning its summary."""
    cfg = (config or PrepareConfig()).validate()
    filtered, dropped = filter_records(records, cfg)
    deduped, duplicate_count = dedupe_records(filtered)
    dropped["duplicate_source"] += duplicate_count
    splits = split_records(deduped, cfg)
    os.makedirs(output_dir, exist_ok=True)
    for name, rows in splits.items():
        write_records(rows, os.path.join(output_dir, f"{name}.jsonl"))
    summary = dataset_summary(deduped, dropped)
    summary["splits"] = {name: len(rows) for name, rows in splits.items()}
    summary["output_dir"] = os.path.abspath(output_dir)
    summary["loaded"] = len(records)
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nepen.data",
        description="Prepare Nepali->English translation and summarization corpora for fine-tuning.",
    )
    parser.add_argument("--translate", nargs="+", default=[], help="Translated pairs: JSONL/JSON records or two-column TSV.")
    parser.add_argument("--summarize", nargs="+", default=[], help="Summarization pairs with the same accepted formats.")
    parser.add_argument("--task", default=TASK_TRANSLATE, help="Task assigned to TSV/CSV inputs (translate or summarize).")
    parser.add_argument("--out", default=DEFAULT_DATA_DIR, help="Directory receiving train.jsonl, dev.jsonl and test.jsonl.")
    parser.add_argument("--dev-ratio", type=float, default=0.02)
    parser.add_argument("--test-ratio", type=float, default=0.02)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--max-source-chars", type=int, default=6000)
    parser.add_argument("--max-target-chars", type=int, default=6000)
    parser.add_argument("--min-source-devanagari-ratio", type=float, default=0.15)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if not args.translate and not args.summarize:
        print("error: pass at least one --translate or --summarize corpus", file=sys.stderr)
        return 2
    overlap = set(args.translate) & set(args.summarize)
    if overlap:
        print(f"error: corpora passed twice: {', '.join(sorted(overlap))}", file=sys.stderr)
        return 2
    config = PrepareConfig(
        dev_ratio=args.dev_ratio,
        test_ratio=args.test_ratio,
        seed=args.seed,
        max_source_chars=args.max_source_chars,
        max_target_chars=args.max_target_chars,
        min_source_devanagari_ratio=args.min_source_devanagari_ratio,
    )
    try:
        loaded: List[Record] = []
        if args.translate:
            loaded.extend(load_records(args.translate, default_task="translate"))
        if args.summarize:
            loaded.extend(load_records(args.summarize, default_task="summarize"))
        summary = prepare_dataset(loaded, output_dir=args.out, config=config)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(format_summary(summary))
    print("  splits: " + ", ".join(f"{name}={count}" for name, count in summary["splits"].items()))
    print(f"  written to {summary['output_dir']}")
    if not summary["splits"]["train"]:
        print("error: no training pairs survived the quality gates", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
