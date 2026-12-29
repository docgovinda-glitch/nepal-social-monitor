"""LoRA or full fine-tuning of a Nepali->English seq2seq model for translation and summarization."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence

from .config import (
    DEFAULT_BASE_MODEL,
    DEFAULT_SOURCE_LANG,
    DEFAULT_TARGET_LANG,
    TASKS,
    TrainConfig,
)
from .data import SPLIT_NAMES, read_split, task_records
from .metrics import MissingMetricDependency, corpus_bleu, corpus_chrf, rouge_scores

LORA_TARGET_CANDIDATES = {
    "q_proj", "k_proj", "v_proj", "out_proj", "q_lin", "k_lin", "v_lin", "out_lin",
    "q", "k", "v", "o", "wi", "wi_0", "wi_1", "wo", "fc1", "fc2",
}


def _require_ml() -> Dict[str, Any]:
    try:
        import torch
        from transformers import (
            AutoModelForSeq2SeqLM,
            AutoTokenizer,
            DataCollatorForSeq2Seq,
            Seq2SeqTrainer,
            Seq2SeqTrainingArguments,
        )
    except ImportError as exc:
        raise MissingMetricDependency(
            "fine-tuning needs torch and transformers: "
            "pip install -r finetune/requirements-finetune.txt"
        ) from exc
    return {
        "torch": torch,
        "AutoModelForSeq2SeqLM": AutoModelForSeq2SeqLM,
        "AutoTokenizer": AutoTokenizer,
        "DataCollatorForSeq2Seq": DataCollatorForSeq2Seq,
        "Seq2SeqTrainer": Seq2SeqTrainer,
        "Seq2SeqTrainingArguments": Seq2SeqTrainingArguments,
    }


def build_tokenizer(model_id: str, source_lang: str = DEFAULT_SOURCE_LANG, target_lang: str = DEFAULT_TARGET_LANG):
    """Loads the base tokenizer and points it at the Nepali source language when supported."""
    ml = _require_ml()
    tokenizer = ml["AutoTokenizer"].from_pretrained(model_id)
    if hasattr(tokenizer, "src_lang"):
        tokenizer.src_lang = source_lang
    if hasattr(tokenizer, "tgt_lang"):
        tokenizer.tgt_lang = target_lang
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    return tokenizer


def lora_target_modules(model) -> List[str]:
    """Selects attention and feed-forward projections present in the backbone."""
    found = set()
    for name, module in model.named_modules():
        leaf = name.rsplit(".", 1)[-1]
        if leaf in LORA_TARGET_CANDIDATES and hasattr(module, "weight"):
            found.add(leaf)
    if not found:
        raise ValueError(
            "could not infer LoRA target modules for this architecture; "
            f"expected leaf names from {sorted(LORA_TARGET_CANDIDATES)}"
        )
    return sorted(found)


def apply_lora(model, config: TrainConfig):
    """Wraps the backbone in LoRA adapters so training fits a single small GPU."""
    try:
        from peft import LoraConfig, TaskType, get_peft_model
    except ImportError as exc:
        raise MissingMetricDependency("LoRA needs peft: pip install peft") from exc
    lora_config = LoraConfig(
        task_type=TaskType.SEQ_2_SEQ_LM,
        r=config.lora_r,
        lora_alpha=config.lora_alpha,
        lora_dropout=config.lora_dropout,
        target_modules=lora_target_modules(model),
        bias="none",
    )
    wrapped = get_peft_model(model, lora_config)
    if config.gradient_checkpointing and hasattr(wrapped, "enable_input_require_grads"):
        wrapped.enable_input_require_grads()
    return wrapped


def build_model(config: TrainConfig, tokenizer=None):
    """Creates the seq2seq backbone, optionally wrapped in LoRA adapters."""
    ml = _require_ml()
    model = ml["AutoModelForSeq2SeqLM"].from_pretrained(config.base_model)
    model.config.use_cache = not config.gradient_checkpointing
    if config.gradient_checkpointing:
        model.gradient_checkpointing_enable()
    if config.lora:
        model = apply_lora(model, config)
    return model


def tokenize_examples(examples, tokenizer, config: TrainConfig):
    """Tokenizes prefixed Nepali sources and English targets for the trainer."""
    from .config import apply_task_prefix

    inputs = [
        apply_task_prefix(text, task, config.task_prefixes)
        for text, task in zip(examples["source"], examples["task"])
    ]
    model_inputs = tokenizer(
        inputs,
        max_length=config.max_source_tokens,
        truncation=True,
        padding=False,
    )
    labels = tokenizer(
        text_target=list(examples["target"]),
        max_length=config.max_target_tokens,
        truncation=True,
        padding=False,
    )
    model_inputs["labels"] = labels["input_ids"]
    return model_inputs


def prepare_datasets(config: TrainConfig, tokenizer):
    """Loads prepared JSONL splits, keeps the enabled tasks and tokenizes them."""
    try:
        from datasets import Dataset, DatasetDict
    except ImportError as exc:
        raise MissingMetricDependency("data loading needs datasets: pip install datasets") from exc

    splits = {}
    for split in SPLIT_NAMES:
        path = os.path.join(config.data_dir, f"{split}.jsonl")
        if not os.path.isfile(path):
            if split == "train":
                raise FileNotFoundError(f"missing training split: {path}")
            continue
        records = task_records(read_split(config.data_dir, split), config.tasks)
        if not records:
            continue
        frame = Dataset.from_list([record.to_dict() for record in records])
        frame = frame.map(
            lambda batch: tokenize_examples(batch, tokenizer, config),
            batched=True,
            remove_columns=frame.column_names,
            desc=f"tokenizing {split}",
        )
        splits[split] = frame
    if "train" not in splits:
        raise ValueError(f"no training records for tasks {config.tasks} in {config.data_dir}")
    return DatasetDict(splits)


def _decode(tokenizer, ids) -> List[str]:
    return tokenizer.batch_decode(ids, skip_special_tokens=True)


def make_compute_metrics(tokenizer, config: TrainConfig) -> Callable:
    """Builds a metric callback that reports chrF/BLEU and, for summary rows, ROUGE."""

    def compute_metrics(eval_prediction) -> Dict[str, float]:
        predictions, labels = eval_prediction.predictions, eval_prediction.label_ids
        if isinstance(predictions, tuple):
            predictions = predictions[0]
        references = _decode(tokenizer, [[token for token in row if token != -100] for row in labels])
        hypotheses = _decode(tokenizer, predictions)
        metrics: Dict[str, float] = {}
        try:
            metrics["chrf"] = corpus_chrf(hypotheses, references)
            metrics["bleu"] = corpus_bleu(hypotheses, references)
        except MissingMetricDependency:
            pass
        inputs = getattr(eval_prediction, "inputs", None)
        if inputs is not None:
            sources = _decode(tokenizer, inputs)
            summary_ids = [
                index
                for index, source in enumerate(sources)
                if source.startswith(config.task_prefixes["summarize"].strip())
            ]
            if summary_ids and len(summary_ids) != len(sources):
                try:
                    rouge = rouge_scores(
                        [hypotheses[index] for index in summary_ids],
                        [references[index] for index in summary_ids],
                    )
                    metrics.update({f"summary_{key}": value for key, value in rouge.items()})
                except MissingMetricDependency:
                    pass
        return metrics

    return compute_metrics


def build_training_arguments(config: TrainConfig, has_eval: bool) -> Any:
    """Builds Seq2SeqTrainingArguments across transformers versions."""
    ml = _require_ml()
    cls = ml["Seq2SeqTrainingArguments"]
    parameters = inspect.signature(cls.__init__).parameters
    kwargs: Dict[str, Any] = {
        "output_dir": config.output_dir,
        "per_device_train_batch_size": config.batch_size,
        "per_device_eval_batch_size": max(1, config.batch_size),
        "gradient_accumulation_steps": config.grad_accum,
        "learning_rate": config.learning_rate,
        "num_train_epochs": config.epochs,
        "warmup_ratio": config.warmup_ratio,
        "weight_decay": config.weight_decay,
        "label_smoothing_factor": config.label_smoothing,
        "logging_steps": config.logging_steps,
        "save_total_limit": config.save_total_limit,
        "predict_with_generate": True,
        "generation_max_length": config.generation_max_new_tokens,
        "generation_num_beams": config.generation_num_beams,
        "group_by_length": config.sort_by_length,
        "dataloader_num_workers": config.dataloader_workers,
        "seed": config.seed,
        "bf16": config.use_bf16,
        "fp16": config.use_fp16,
        "remove_unused_columns": False,
        "report_to": [] if config.report_to in ("", "none") else [config.report_to],
        "max_steps": config.max_steps,
        "include_inputs_for_metrics": True,
        "load_best_model_at_end": has_eval,
        "metric_for_best_model": "chrf" if has_eval else None,
        "greater_is_better": True,
        "save_strategy": "steps" if not has_eval else "epoch",
        "logging_first_step": True,
    }
    strategy_key = "eval_strategy" if "eval_strategy" in parameters else "evaluation_strategy"
    kwargs[strategy_key] = "epoch" if has_eval else "no"
    if "generation_max_length" not in parameters and "generation_max_new_tokens" in parameters:
        kwargs.pop("generation_max_length", None)
        kwargs["generation_max_new_tokens"] = config.generation_max_new_tokens
    return cls(**{key: value for key, value in kwargs.items() if key in parameters or key == strategy_key})


def write_manifest(config: TrainConfig, tokenizer, metrics: Optional[Dict[str, float]] = None) -> str:
    """Records the model, tasks and prefixes needed to load and serve the checkpoint."""
    path = os.path.join(config.output_dir, "nepen_manifest.jsonl")
    os.makedirs(config.output_dir, exist_ok=True)
    payload = {
        "base_model": config.base_model,
        "tasks": list(config.tasks),
        "task_prefixes": config.task_prefixes,
        "lora": config.lora,
        "lora_r": config.lora_r if config.lora else None,
        "source_lang": config.source_lang,
        "target_lang": config.target_lang,
        "max_source_tokens": config.max_source_tokens,
        "max_target_tokens": config.max_target_tokens,
        "tokenizer": getattr(tokenizer, "name_or_path", ""),
        "metrics": metrics or {},
    }
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return path


def train(config: TrainConfig, tokenizer=None, model=None) -> Dict[str, Any]:
    """Runs fine-tuning and returns the output directory plus evaluation metrics."""
    ml = _require_ml()
    tokenizer = tokenizer or build_tokenizer(config.base_model, config.source_lang, config.target_lang)
    model = model or build_model(config, tokenizer)
    datasets = prepare_datasets(config, tokenizer)
    has_eval = config.eval_split in datasets
    args = build_training_arguments(config, has_eval)
    callbacks = []
    if has_eval and config.early_stopping_patience > 0:
        try:
            from transformers import EarlyStoppingCallback

            callbacks.append(EarlyStoppingCallback(early_stopping_patience=config.early_stopping_patience))
        except ImportError:
            callbacks = []
    trainer = ml["Seq2SeqTrainer"](
        model=model,
        args=args,
        train_dataset=datasets["train"],
        eval_dataset=datasets.get(config.eval_split),
        data_collator=ml["DataCollatorForSeq2Seq"](tokenizer, model=model),
        compute_metrics=make_compute_metrics(tokenizer, config),
        callbacks=callbacks,
    )
    trainer.train(resume_from_checkpoint=config.resume_from_checkpoint or None)
    metrics: Dict[str, float] = {}
    if has_eval:
        metrics = {key: float(value) for key, value in trainer.evaluate().items() if isinstance(value, (int, float))}
    trainer.save_model(config.output_dir)
    tokenizer.save_pretrained(config.output_dir)
    manifest = write_manifest(config, tokenizer, metrics)
    return {"output_dir": os.path.abspath(config.output_dir), "manifest": manifest, "metrics": metrics}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nepen.train",
        description="Fine-tune a Nepali->English translation and summarization model.",
    )
    parser.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    parser.add_argument("--data-dir", default=TrainConfig.data_dir)
    parser.add_argument("--output-dir", default=TrainConfig.output_dir)
    parser.add_argument("--tasks", nargs="+", default=list(TASKS), choices=TASKS)
    parser.add_argument("--source-lang", default=DEFAULT_SOURCE_LANG, help="mBART ne_NP, NLLB npi_Deva.")
    parser.add_argument("--target-lang", default=DEFAULT_TARGET_LANG, help="mBART en_XX, NLLB eng_Latn.")
    parser.add_argument("--epochs", type=float, default=3.0)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--max-source-tokens", type=int, default=512)
    parser.add_argument("--max-target-tokens", type=int, default=256)
    parser.add_argument("--max-steps", type=int, default=-1)
    parser.add_argument("--seed", type=int, default=20260101)
    parser.add_argument("--full-finetune", action="store_true", help="Disable LoRA and update all weights.")
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--bf16", action="store_true")
    parser.add_argument("--fp16", action="store_true")
    parser.add_argument("--no-gradient-checkpointing", action="store_true")
    parser.add_argument("--resume-from-checkpoint", default="")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    config = TrainConfig(
        base_model=args.base_model,
        data_dir=args.data_dir,
        output_dir=args.output_dir,
        tasks=tuple(args.tasks),
        source_lang=args.source_lang,
        target_lang=args.target_lang,
        epochs=args.epochs,
        batch_size=args.batch_size,
        grad_accum=args.grad_accum,
        learning_rate=args.lr,
        max_source_tokens=args.max_source_tokens,
        max_target_tokens=args.max_target_tokens,
        max_steps=args.max_steps,
        seed=args.seed,
        lora=not args.full_finetune,
        lora_r=args.lora_r,
        lora_alpha=args.lora_alpha,
        use_bf16=args.bf16,
        use_fp16=args.fp16,
        gradient_checkpointing=not args.no_gradient_checkpointing,
        resume_from_checkpoint=args.resume_from_checkpoint or None,
    )
    try:
        result = train(config)
    except (FileNotFoundError, ValueError, MissingMetricDependency) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
