# Nepali → English Translation & Summarization Fine-Tuning

Trains a single Nepali → English seq2seq model that serves **two tasks**, packages it for the CPU runtime this
repository already uses (CTranslate2), and exposes it over a loopback HTTP API.

```
Nepali text ──► [fine-tuned model] ──► English translation
Nepali article ─► [fine-tuned model] ──► English summary
```

Everything is task-routed by a text prefix (`translate ne->en:` / `summarize ne->en:`), so one checkpoint, one
tokenizer and one deployment serve both features.

---

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r finetune/requirements-finetune.txt

# 1) Prepare corpora (JSONL records or two-column TSV) -> finetune/data/processed/{train,dev,test}.jsonl
python -m nepen.data --translate corpus/un_ne.tsv \
                     --summarize corpus/weak_summaries.jsonl \
                     --out finetune/data/processed

# 2) Fine-tune with LoRA (single 16 GB GPU is enough for mBART-50)
python -m nepen.train --base-model facebook/mbart-large-50-many-to-many-mmt \
                      --data-dir finetune/data/processed \
                      --output-dir finetune/models/nepen-mbart-lora \
                      --epochs 3 --batch-size 4 --grad-accum 8

# 3) Score the checkpoint on the held-out split
python -m nepen.evaluate --data-dir finetune/data/processed --split test \
                         --task translate --backend hf \
                         --model-dir finetune/models/nepen-mbart-lora

# 4) Merge the adapter and convert to CTranslate2 int8
python -m nepen.export_ct2 --trained-dir finetune/models/nepen-mbart-lora \
                           --out finetune/models/nepen-mbart-ct2

# 5) Serve it (loopback only)
NEPEN_BACKEND=ct2 NEPEN_MODEL_DIR=finetune/models/nepen-mbart-ct2/ct2 \
python -m nepen.api
```

Modules resolve from this directory, so run the commands with `finetune/` on `PYTHONPATH`:

```bash
export PYTHONPATH="$PWD/finetune"
```

---

## What each module does

| Module | Responsibility |
| --- | --- |
| `nepen/data.py` | Loads JSONL/JSON/TSV pairs, applies quality gates, dedupes, splits per task, writes `train/dev/test.jsonl`. |
| `nepen/text.py` | Unicode normalization, Devanagari detection, sentence splitting, chunking for long inputs. |
| `nepen/train.py` | LoRA or full fine-tuning (`Seq2SeqTrainer`), task prefixes, checkpoint + manifest output. |
| `nepen/metrics.py` | BLEU/chrF for translation, ROUGE for summaries, with clear missing-dependency errors. |
| `nepen/evaluate.py` | Per-task offline scoring with sample diagnostics. |
| `nepen/export_ct2.py` | Merges LoRA weights and converts to CTranslate2, copying the tokenizer assets. |
| `nepen/infer.py` | Inference engines (`ct2`, `hf`, `echo`) plus chunking, batching and length limits. |
| `nepen/api.py` | FastAPI service: `/translate`, `/translate/batch`, `/summarize`, `/summarize/batch`, `/health`. |
| `nepen/weak_labels.py` | Optional self-training: turns Nepali articles into English summary labels with a local LLM endpoint. |
| `scripts/smoke_pipeline.py` | Builds a toy model and runs data → train → CT2 export → HTTP API on CPU. |

---

## Data formats

One record per line, UTF-8, Devanagari source and English target:

```jsonl
{"task": "translate", "source": "प्रधानमन्त्रीले आज संसदमा सम्बोधन गरे।", "target": "The Prime Minister addressed parliament today."}
{"task": "summarize", "source": "पूरा लेखको पाठ ...", "target": "A three to five sentence English summary."}
```

Two-column TSV/CSV pairs are also accepted; pass them with `--translate file.tsv` or `--summarize file.tsv`
and the flag itself assigns the task.

Quality gates in `PrepareConfig` drop, and count, pairs that are: too short/long, not Devanagari on the source
side, not English on the target side, or whose target/source length ratio is an outlier. Splits are per task and
deterministic for a given seed, and duplicate sources inside a task are removed before splitting so dev/test
cannot leak into training.

### Suggested corpora

- **Translation**: OPUS `UN`, `WikiMatrix`, `CCMatrix`, `Tatoeba`, `GNOME`/`KDE` ne–en pairs; FLORES-200 for
  evaluation. HTTPS downloads from `object.pouta.csc.fi` and `huggingface.co` are reachable from this sandbox.
- **Summarization**: NepaliSum-style article/summary pairs if you have access. Without a human ne→en summary
  corpus, `nepen/weak_labels.py` produces weak labels from a local chat endpoint:

  ```bash
  python -m nepen.weak_labels --input data/articles.jsonl --out corpus/weak_summaries.jsonl \
                              --base-url http://127.0.0.1:8081/v1 --api-key "$LOCAL_AI_API_KEY"
  ```

  Weak labels are distillation, not ground truth: they inherit the generator's errors. Keep a small
  human-written evaluation set and report metrics on that, not on the distilled data.

---

## Training notes

- Default base model is `facebook/mbart-large-50-many-to-many-mmt` (`ne_NP` → `en_XX`).
  NLLB works too: `--base-model facebook/nllb-200-distilled-600M --source-lang npi_Deva --target-lang eng_Latn`.
- LoRA is on by default (`--lora-r 16 --lora-alpha 32`) with gradient checkpointing; `--full-finetune` updates
  all weights and needs a much larger GPU.
- Per-task metrics are reported when the sequences can be attributed to a task; always confirm with
  `nepen.evaluate`, which is per task by construction.
- `finetune/models/<run>/nepen_manifest.jsonl` records the base model, tasks, prefixes and best-dev metrics;
  `export_ct2` reads it to find the base model when merging an adapter.
- Use `--max-steps` for a smoke run, then let it train to completion.

---

## HTTP API

```bash
curl -s http://127.0.0.1:8090/health
curl -s -X POST http://127.0.0.1:8090/translate \
     -H 'Content-Type: application/json' \
     -d '{"text": "प्रधानमन्त्रीले आज संसदमा सम्बोधन गरे।"}'
curl -s -X POST http://127.0.0.1:8090/summarize/batch \
     -H 'Content-Type: application/json' \
     -d '{"texts": ["पहिलो लेखको पाठ ...", "दोस्रो लेखको पाठ ..."]}'
```

The service binds `127.0.0.1` and refuses other addresses (`NEPEN_HOST` is validated), so it is safe to run next
to the Streamlit app and keep the existing credential/tunnel boundary unchanged. Interactive docs live at
`/docs` on the same loopback address.

### Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `NEPEN_BACKEND` | `echo` | `ct2`, `hf`, or `echo` (dependency-free dry run). |
| `NEPEN_MODEL_DIR` | – | CTranslate2 directory or HuggingFace checkpoint; required for `ct2`/`hf`. |
| `NEPEN_DEVICE` / `NEPEN_COMPUTE_TYPE` | `cpu` / `int8` | Inference device and CTranslate2 quantization. |
| `NEPEN_MAX_INPUT_CHARS` | `20000` | Rejects oversized documents with HTTP 400. |
| `NEPEN_MAX_CHUNK_CHARS` | `1200` | Translation chunk size for long documents. |
| `NEPEN_MAX_DOC_CHARS` | `4000` | Document budget passed to the summarization task. |
| `NEPEN_MAX_BATCH_SIZE` | `32` | Maximum texts per request. |
| `NEPEN_MAX_SUMMARY_WORDS` | `180` | Hard word cap on summaries. |
| `NEPEN_HOST` / `NEPEN_PORT` | `127.0.0.1` / `8090` | Bind address; non-loopback hosts are refused. |

---

## Integration with the running app

The exported CTranslate2 directory (`.../ct2`) contains `model.bin` plus a SentencePiece model, which is exactly
what `nepal_summarizer._load_local_indictrans2_model` already looks for. To evaluate a fine-tuned model inside the
dashboard, point the existing runtime at it:

```bash
INDICTRANS2_MODEL_ID=/abs/path/to/finetune/models/nepen-mbart-ct2/ct2
TRANSLATION_PRIMARY=local
```

Or keep the app untouched and call the HTTP API for summary generation. Either way the model stays on your own
hardware; nothing is uploaded to a third party.

---

## Tests

```bash
python -m unittest discover -s finetune/tests -t . -v      # 56 unit tests, no GPU required
python finetune/scripts/smoke_pipeline.py --workdir /tmp/nepen-smoke   # full CPU run: data → train → ct2 → api
```

Unit tests skip metric, FastAPI and neural-engine cases when those packages are absent, so the suite also runs in
the app's own CI. The smoke script needs the full fine-tuning extras and takes about a minute on CPU.

---

## Limitations

- A 600M-parameter seq2seq model is a strong baseline, not an editorial-grade translator: proper nouns, Nepali
  date formats and code-mixed Nepali/English are where it fails first. The app's entity masking and glossary
  layer still adds value on top of it.
- Summarization quality is bounded by its training pairs. Distilled labels only reproduce the teacher model.
- BLEU/chrF on name-heavy news copy move with tokenization choices; keep one evaluation set and one metric
  configuration across runs.
- CTranslate2 `int8` quantization costs a little quality for a large CPU speed win; compare `float32` before
  promoting a model to production.
