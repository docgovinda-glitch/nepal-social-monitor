"""Task definitions, task prefixes and the training/packaging settings shared by every entry point."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

TASK_TRANSLATE = "translate"
TASK_SUMMARIZE = "summarize"
TASKS: Tuple[str, ...] = (TASK_TRANSLATE, TASK_SUMMARIZE)

DEFAULT_TASK_PREFIXES: Dict[str, str] = {
    TASK_TRANSLATE: "translate ne->en: ",
    TASK_SUMMARIZE: "summarize ne->en: ",
}

DEFAULT_BASE_MODEL = "facebook/mbart-large-50-many-to-many-mmt"
MBART_FAMILY_MARKERS = ("mbart", "m2m100")
DEFAULT_SOURCE_LANG = "ne_NP"
DEFAULT_TARGET_LANG = "en_XX"

DEFAULT_DATA_DIR = os.getenv("NEPEN_DATA_DIR") or "finetune/data/processed"
DEFAULT_OUTPUT_DIR = os.getenv("NEPEN_OUTPUT_DIR") or "finetune/models/nepen-mbart-lora"


def validate_task(task: str) -> str:
    """Returns the normalized task name or raises ValueError listing the supported tasks."""
    normalized = (task or "").strip().lower()
    if normalized not in TASKS:
        raise ValueError(f"unknown task {task!r}; expected one of {', '.join(TASKS)}")
    return normalized


def task_prefix(task: str, prefixes: Optional[Dict[str, str]] = None) -> str:
    """Returns the instruction prefix used to route a sequence to the requested task."""
    table = prefixes or DEFAULT_TASK_PREFIXES
    return table[validate_task(task)]


def apply_task_prefix(text: str, task: str, prefixes: Optional[Dict[str, str]] = None) -> str:
    return f"{task_prefix(task, prefixes)}{text}"


def strip_task_prefix(text: str, prefixes: Optional[Dict[str, str]] = None) -> str:
    """Removes any known task prefix from a model input, keeping the payload untouched."""
    table = prefixes or DEFAULT_TASK_PREFIXES
    for prefix in sorted(table.values(), key=len, reverse=True):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


@dataclass
class TrainConfig:
    """Settings for LoRA or full fine-tuning of a Nepali->English seq2seq model."""

    base_model: str = DEFAULT_BASE_MODEL
    data_dir: str = DEFAULT_DATA_DIR
    output_dir: str = DEFAULT_OUTPUT_DIR
    tasks: Tuple[str, ...] = TASKS
    eval_split: str = "dev"
    source_lang: str = DEFAULT_SOURCE_LANG
    target_lang: str = DEFAULT_TARGET_LANG
    max_source_tokens: int = 512
    max_target_tokens: int = 256
    learning_rate: float = 3e-4
    weight_decay: float = 0.01
    epochs: float = 3.0
    batch_size: int = 4
    grad_accum: int = 8
    warmup_ratio: float = 0.05
    label_smoothing: float = 0.1
    lora: bool = True
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05
    use_bf16: bool = False
    use_fp16: bool = False
    gradient_checkpointing: bool = True
    seed: int = 20260101
    logging_steps: int = 25
    save_total_limit: int = 2
    early_stopping_patience: int = 2
    sort_by_length: bool = True
    dataloader_workers: int = 2
    max_steps: int = -1
    generation_max_new_tokens: int = 200
    generation_num_beams: int = 4
    report_to: str = "none"
    resume_from_checkpoint: Optional[str] = None
    task_prefixes: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TASK_PREFIXES))

    def __post_init__(self) -> None:
        self.tasks = tuple(validate_task(task) for task in self.tasks)
        if not self.tasks:
            raise ValueError("at least one task must be enabled")
        if self.use_bf16 and self.use_fp16:
            raise ValueError("use_bf16 and use_fp16 are mutually exclusive")
        for name in ("max_source_tokens", "max_target_tokens", "batch_size", "grad_accum"):
            value = getattr(self, name)
            if int(value) <= 0:
                raise ValueError(f"{name} must be positive, got {value}")
        if self.learning_rate <= 0:
            raise ValueError("learning_rate must be positive")
        if self.epochs <= 0 and self.max_steps <= 0:
            raise ValueError("either epochs or max_steps must be positive")

    @property
    def is_mbart_family(self) -> bool:
        needle = self.base_model.lower()
        return any(marker in needle for marker in MBART_FAMILY_MARKERS)


@dataclass
class ServeConfig:
    """Settings for the HTTP serving layer and the CTranslate2/HuggingFace inference engines."""

    backend: str = "echo"
    model_dir: str = ""
    device: str = "cpu"
    compute_type: str = "int8"
    beam_size: int = 4
    max_input_chars: int = 20000
    max_chunk_chars: int = 1200
    max_doc_chars: int = 4000
    max_batch_size: int = 32
    max_summary_words: int = 180
    source_lang: str = DEFAULT_SOURCE_LANG
    target_lang: str = DEFAULT_TARGET_LANG
    host: str = "127.0.0.1"
    port: int = 8090

    def __post_init__(self) -> None:
        if self.backend not in {"echo", "ct2", "hf"}:
            raise ValueError("backend must be one of echo, ct2, hf")
        if self.backend in {"ct2", "hf"} and not self.model_dir:
            raise ValueError("model_dir is required for the ct2 and hf backends")
        for name in ("max_input_chars", "max_chunk_chars", "max_doc_chars", "max_batch_size", "beam_size"):
            if int(getattr(self, name)) <= 0:
                raise ValueError(f"{name} must be positive")
        if not 0 < int(self.port) < 65536:
            raise ValueError("port must be within 1-65535")

    @classmethod
    def from_env(cls) -> "ServeConfig":
        """Builds a config from NEPEN_* environment variables, falling back to defaults."""
        return cls(
            backend=os.getenv("NEPEN_BACKEND", "echo"),
            model_dir=os.getenv("NEPEN_MODEL_DIR", ""),
            device=os.getenv("NEPEN_DEVICE", "cpu"),
            compute_type=os.getenv("NEPEN_COMPUTE_TYPE", "int8"),
            beam_size=_env_int("NEPEN_BEAM_SIZE", 4),
            max_input_chars=_env_int("NEPEN_MAX_INPUT_CHARS", 20000),
            max_chunk_chars=_env_int("NEPEN_MAX_CHUNK_CHARS", 1200),
            max_doc_chars=_env_int("NEPEN_MAX_DOC_CHARS", 4000),
            max_batch_size=_env_int("NEPEN_MAX_BATCH_SIZE", 32),
            max_summary_words=_env_int("NEPEN_MAX_SUMMARY_WORDS", 180),
            source_lang=os.getenv("NEPEN_SOURCE_LANG", DEFAULT_SOURCE_LANG),
            target_lang=os.getenv("NEPEN_TARGET_LANG", DEFAULT_TARGET_LANG),
            host=os.getenv("NEPEN_HOST", "127.0.0.1"),
            port=_env_int("NEPEN_PORT", 8090),
        )


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
