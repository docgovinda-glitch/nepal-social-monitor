"""Merges LoRA adapters and converts a fine-tuned checkpoint to CTranslate2 for the existing CPU runtime."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Dict, Optional, Sequence

from .metrics import MissingMetricDependency

TOKENIZER_ASSETS = (
    "sentencepiece.bpe.model",
    "spiece.model",
    "source.spm",
    "target.spm",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.json",
    "merges.txt",
)


def has_adapter(trained_dir: str) -> bool:
    """True when the directory holds a PEFT adapter rather than a full model."""
    return os.path.isfile(os.path.join(trained_dir, "adapter_config.json"))


def merge_adapter(base_model: str, trained_dir: str, out_dir: str) -> str:
    """Folds LoRA weights into the base model and saves a standalone checkpoint."""
    try:
        from peft import PeftModel
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
    except ImportError as exc:
        raise MissingMetricDependency(
            "merging adapters needs transformers and peft: pip install transformers peft"
        ) from exc
    tokenizer = AutoTokenizer.from_pretrained(trained_dir)
    base = AutoModelForSeq2SeqLM.from_pretrained(base_model)
    merged = PeftModel.from_pretrained(base, trained_dir).merge_and_unload()
    os.makedirs(out_dir, exist_ok=True)
    merged.save_pretrained(out_dir)
    tokenizer.save_pretrained(out_dir)
    return out_dir


def convert_to_ct2(model_dir: str, out_dir: str, quantization: str = "int8") -> str:
    """Converts a HuggingFace checkpoint to CTranslate2 and copies the tokenizer assets."""
    try:
        import ctranslate2
    except ImportError as exc:
        raise MissingMetricDependency("conversion needs ctranslate2: pip install ctranslate2") from exc
    os.makedirs(out_dir, exist_ok=True)
    converter = ctranslate2.converters.TransformersConverter(model_dir)
    converter.convert(out_dir, quantization=quantization, force=True)
    for asset in TOKENIZER_ASSETS:
        source = os.path.join(model_dir, asset)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(out_dir, asset))
    return out_dir


def export(
    trained_dir: str,
    out_dir: str,
    base_model: Optional[str] = None,
    quantization: str = "int8",
) -> Dict[str, str]:
    """Produces a CTranslate2 directory from an adapter or full checkpoint and records a manifest."""
    if not os.path.isdir(trained_dir):
        raise FileNotFoundError(f"trained checkpoint not found: {trained_dir}")
    merged_dir = os.path.join(out_dir, "merged")
    if has_adapter(trained_dir):
        resolved_base = base_model or read_manifest_base_model(trained_dir)
        if not resolved_base:
            raise ValueError(
                f"{trained_dir} holds a LoRA adapter; pass --base-model or keep nepen_manifest.jsonl beside it"
            )
        merge_adapter(resolved_base, trained_dir, merged_dir)
    else:
        merged_dir = trained_dir
    ct2_dir = convert_to_ct2(merged_dir, os.path.join(out_dir, "ct2"), quantization=quantization)
    manifest = {
        "source_checkpoint": os.path.abspath(trained_dir),
        "base_model": base_model or read_manifest_base_model(trained_dir),
        "merged_dir": os.path.abspath(merged_dir),
        "ct2_dir": os.path.abspath(ct2_dir),
        "quantization": quantization,
    }
    with open(os.path.join(out_dir, "export_manifest.jsonl"), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False) + "\n")
    return manifest


def read_manifest_base_model(trained_dir: str) -> str:
    """Reads ``base_model`` from the manifest written at the end of training, if present."""
    path = os.path.join(trained_dir, "nepen_manifest.jsonl")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return str(json.loads(handle.readline()).get("base_model", ""))
    except (OSError, ValueError):
        return ""


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nepen.export_ct2",
        description="Merge LoRA weights and convert the model to CTranslate2 for CPU serving.",
    )
    parser.add_argument("--trained-dir", required=True, help="Output directory of nepen.train.")
    parser.add_argument("--out", required=True, help="Destination for the merged model and ct2 export.")
    parser.add_argument("--base-model", default="", help="Override the base model recorded in the manifest.")
    parser.add_argument("--quantization", default="int8", choices=("int8", "int8_float32", "float32", "float16"))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        manifest = export(
            trained_dir=args.trained_dir,
            out_dir=args.out,
            base_model=args.base_model or None,
            quantization=args.quantization,
        )
    except (FileNotFoundError, ValueError, MissingMetricDependency) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
