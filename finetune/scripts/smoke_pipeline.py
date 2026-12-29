"""End-to-end check: synthesizes a tiny Nepali->English model, trains it, exports to CTranslate2 and serves it.

Run with the fine-tuning dependencies installed:
    python finetune/scripts/smoke_pipeline.py --workdir /tmp/nepen-smoke

It exercises nepen.data, nepen.train, nepen.export_ct2, nepen.infer and nepen.api on CPU in a couple of minutes,
so the whole pipeline is proven before it is pointed at a real base model and a real corpus.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Dict, List

FINETUNE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if FINETUNE_ROOT not in sys.path:
    sys.path.insert(0, FINETUNE_ROOT)

from nepen.config import ServeConfig, TrainConfig
from nepen.data import PrepareConfig, Record, prepare_dataset, read_split
from nepen.export_ct2 import export
from nepen.infer import InferenceService

NEPALI_SENTENCES = [
    "प्रधानमन्त्रीले आज संसदमा सम्बोधन गरे।",
    "नेपाल राष्ट्र बैंकले ब्याजदर घटाएको छ।",
    "अर्थमन्त्रीले बजेट सार्वजनिक गर्ने तयारी गरेका छन्।",
    "काठमाडौंमा आज वर्षा भएको छ।",
    "सर्वोच्च अदालतले फैसला सुनाएको छ।",
    "पर्यटकहरू पोखरा आएका छन्।",
]
ENGLISH_SENTENCES = [
    "The Prime Minister addressed parliament today.",
    "Nepal Rastra Bank lowered the policy rate.",
    "The finance minister is preparing to unveil the budget.",
    "It rained in Kathmandu today.",
    "The Supreme Court delivered its verdict.",
    "Tourists arrived in Pokhara.",
]


def build_corpus(target_dir: str) -> Dict[str, object]:
    """Writes a small synthetic corpus in the exact format nepen.data produces."""
    records: List[Record] = []
    for index in range(120):
        nepal_source = NEPALI_SENTENCES[index % len(NEPALI_SENTENCES)]
        english_target = ENGLISH_SENTENCES[index % len(ENGLISH_SENTENCES)]
        records.append(Record("translate", f"{nepal_source} घटना {index}।", f"{english_target} Event {index}."))
    for index in range(24):
        nepal_source = NEPALI_SENTENCES[index % len(NEPALI_SENTENCES)]
        english_target = ENGLISH_SENTENCES[index % len(ENGLISH_SENTENCES)]
        records.append(Record("summarize", nepal_source, english_target))
    return prepare_dataset(
        records,
        output_dir=target_dir,
        config=PrepareConfig(dev_ratio=0.1, test_ratio=0.1, seed=5),
    )


def build_tiny_tokenizer(sentences: List[str]):
    """Builds a WordLevel tokenizer over the smoke corpus so no tokenizer download is needed."""
    from tokenizers import Tokenizer, models, pre_tokenizers
    from transformers import PreTrainedTokenizerFast

    tokens = set()
    for sentence in sentences:
        tokens.update(sentence.split())
    tokens.update({"<unk>", "<s>", "</s>", "<pad>"})
    vocabulary = {token: index for index, token in enumerate(sorted(tokens))}
    backend = Tokenizer(models.WordLevel(vocab=vocabulary, unk_token="<unk>"))
    backend.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer = PreTrainedTokenizerFast(
        tokenizer_object=backend,
        unk_token="<unk>",
        bos_token="<s>",
        eos_token="</s>",
        pad_token="<pad>",
    )
    return tokenizer


def build_tiny_model(base_dir: str, tokenizer) -> str:
    """Saves a tiny randomly initialized BART so the trainer runs on CPU."""
    from transformers import BartConfig, BartForConditionalGeneration

    config = BartConfig(
        vocab_size=len(tokenizer),
        d_model=32,
        encoder_layers=2,
        decoder_layers=2,
        encoder_attention_heads=2,
        decoder_attention_heads=2,
        encoder_ffn_dim=64,
        decoder_ffn_dim=64,
        max_position_embeddings=128,
        bos_token_id=tokenizer.bos_token_id,
        eos_token_id=tokenizer.eos_token_id,
        pad_token_id=tokenizer.pad_token_id,
        decoder_start_token_id=tokenizer.bos_token_id,
        forced_eos_token_id=tokenizer.eos_token_id,
    )
    config.normalize_before = False
    config.normalize_embedding = True
    model = BartForConditionalGeneration(config)
    os.makedirs(base_dir, exist_ok=True)
    model.save_pretrained(base_dir)
    tokenizer.save_pretrained(base_dir)
    return base_dir


def run(workdir: str) -> Dict[str, object]:
    from nepen.train import train

    if os.path.isdir(workdir):
        shutil.rmtree(workdir)
    data_dir = os.path.join(workdir, "data")
    base_dir = os.path.join(workdir, "base")
    trained_dir = os.path.join(workdir, "trained")
    export_dir = os.path.join(workdir, "export")

    corpus_summary = build_corpus(data_dir)
    sentences = NEPALI_SENTENCES + ENGLISH_SENTENCES
    tokenizer = build_tiny_tokenizer(sentences)
    build_tiny_model(base_dir, tokenizer)

    config = TrainConfig(
        base_model=base_dir,
        data_dir=data_dir,
        output_dir=trained_dir,
        epochs=1.0,
        batch_size=2,
        grad_accum=1,
        learning_rate=5e-4,
        max_steps=3,
        max_source_tokens=64,
        max_target_tokens=32,
        lora=True,
        lora_r=4,
        lora_alpha=8,
        gradient_checkpointing=False,
        dataloader_workers=0,
        logging_steps=1,
        save_total_limit=1,
        early_stopping_patience=0,
        generation_max_new_tokens=16,
        generation_num_beams=1,
    )
    model = None
    training_result = train(config, tokenizer=tokenizer, model=model)

    exported = export(trained_dir=trained_dir, out_dir=export_dir, base_model=base_dir, quantization="float32")

    service = InferenceService(
        ServeConfig(
            backend="ct2",
            model_dir=exported["ct2_dir"],
            compute_type="float32",
            max_chunk_chars=200,
            max_summary_words=25,
        )
    )
    sample = read_split(data_dir, "dev")[0]
    translations = service.translate([sample.source])
    summaries = service.summarize([sample.source])

    from fastapi.testclient import TestClient

    from nepen.api import create_app

    client = TestClient(create_app(service=service))
    api_translation = client.post("/translate", json={"text": sample.source})
    health = client.get("/health")

    return {
        "corpus": {key: corpus_summary[key] for key in ("total", "splits")},
        "training": training_result,
        "export": exported,
        "ct2_translation": translations[0],
        "ct2_summary": summaries[0],
        "api_status": api_translation.status_code,
        "api_translation": api_translation.json().get("output", ""),
        "health": health.json(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the Nepali->English fine-tuning pipeline end to end.")
    parser.add_argument("--workdir", default="/tmp/nepen-smoke")
    args = parser.parse_args()
    try:
        result = run(args.workdir)
    except Exception as exc:
        print(f"smoke pipeline failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("\nsmoke pipeline OK: data -> train -> ctranslate2 -> http api")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
