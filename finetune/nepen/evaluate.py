"""Offline evaluation: scores a fine-tuned checkpoint per task and reports per-example diagnostics."""

from __future__ import annotations

import argparse
import os
from dataclasses import replace
import sys
from typing import Any, Callable, Dict, Optional, Sequence

from .config import TASK_SUMMARIZE, TASK_TRANSLATE, TASKS, ServeConfig, validate_task
from .data import Record, read_split
from .metrics import MissingMetricDependency, score_summaries, score_translations

PredictFn = Callable[[Sequence[str]], Sequence[str]]


def evaluate_records(
    records: Sequence[Record],
    predict_fn: PredictFn,
    task: str,
    limit: int = 0,
    examples: int = 5,
) -> Dict[str, Any]:
    """Runs ``predict_fn`` over the records of one task and returns aggregate plus sample scores."""
    task = validate_task(task)
    rows = [row for row in records if row.task == task]
    if limit > 0:
        rows = rows[:limit]
    if not rows:
        raise ValueError(f"no {task} records available to evaluate")
    predictions = list(predict_fn([row.source for row in rows]))
    if len(predictions) != len(rows):
        raise ValueError(f"predict_fn returned {len(predictions)} predictions for {len(rows)} inputs")
    refs = [row.target for row in rows]
    scores = score_summaries(predictions, refs) if task == TASK_SUMMARIZE else score_translations(predictions, refs)
    samples = [
        {
            "source": row.source,
            "reference": row.target,
            "prediction": prediction,
        }
        for row, prediction in zip(rows, predictions)
    ][:examples]
    return {"task": task, "scores": scores, "examples": samples}


def format_report(result: Dict[str, Any]) -> str:
    """Renders an evaluation result as aligned plain text."""
    scores = result["scores"]
    headline = " | ".join(f"{key} {value:.2f}" for key, value in scores.items() if key != "n")
    lines = [f"[{result['task']}] {scores['n']} segments | {headline}"]
    for index, sample in enumerate(result["examples"], start=1):
        lines.append(f"  #{index} source: {sample['source'][:160]}")
        lines.append(f"     reference: {sample['reference'][:160]}")
        lines.append(f"     prediction: {sample['prediction'][:160]}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nepen.evaluate",
        description="Score a fine-tuned Nepali->English checkpoint on a prepared JSONL split.",
    )
    parser.add_argument("--data-dir", default="finetune/data/processed")
    parser.add_argument("--split", default="test", choices=("dev", "test", "train"))
    parser.add_argument("--task", default=TASK_TRANSLATE, choices=TASKS)
    parser.add_argument("--backend", default=os.getenv("NEPEN_BACKEND", "echo"), choices=("echo", "ct2", "hf"))
    parser.add_argument("--model-dir", default=os.getenv("NEPEN_MODEL_DIR", ""))
    parser.add_argument("--limit", type=int, default=0, help="Score only the first N segments (0 = all).")
    parser.add_argument("--examples", type=int, default=5)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    from .infer import InferenceService, ServeConfigError

    try:
        records = read_split(args.data_dir, args.split)
        config = replace(ServeConfig.from_env(), backend=args.backend, model_dir=args.model_dir)
        service = InferenceService(config)
        predict_fn = service.translate if args.task == TASK_TRANSLATE else service.summarize
        result = evaluate_records(records, predict_fn, args.task, limit=args.limit, examples=args.examples)
    except (FileNotFoundError, ValueError, ServeConfigError, MissingMetricDependency) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
