"""Inference engines (CTranslate2, HuggingFace, echo) plus the batching service used by the HTTP API."""

from __future__ import annotations

import os
from typing import Dict, List, Optional, Sequence

from .config import (
    DEFAULT_TASK_PREFIXES,
    ServeConfig,
    TASK_SUMMARIZE,
    TASK_TRANSLATE,
    apply_task_prefix,
    strip_task_prefix,
    validate_task,
)
from .metrics import clean_prediction
from .text import chunk_text, normalize_text, sentence_split, truncate_words


class ServeConfigError(RuntimeError):
    """Raised when the requested inference backend cannot be initialized."""


def find_ct2_model_dir(root_dir: str) -> str:
    """Locates the directory that holds ``model.bin`` inside a CTranslate2 export."""
    if os.path.isfile(os.path.join(root_dir, "model.bin")):
        return root_dir
    for current, _, files in os.walk(root_dir):
        if "model.bin" in files:
            return current
    return ""


def _first_existing(candidates: Sequence[str]) -> str:
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return ""


class Engine:
    """Base engine: adds task prefixes to inputs and normalizes decoded outputs."""

    name = "base"

    def __init__(self, prefixes: Optional[Dict[str, str]] = None) -> None:
        self.prefixes = dict(prefixes or DEFAULT_TASK_PREFIXES)

    def generate(self, texts: Sequence[str], task: str, max_new_tokens: Optional[int] = None) -> List[str]:
        task = validate_task(task)
        prefixed = [apply_task_prefix(text, task, self.prefixes) for text in texts]
        raw = self._generate(prefixed, task, max_new_tokens)
        if len(raw) != len(prefixed):
            raise RuntimeError(f"{self.name} engine returned {len(raw)} outputs for {len(prefixed)} inputs")
        return [clean_prediction(text) for text in raw]

    def _generate(self, prefixed: Sequence[str], task: str, max_new_tokens: Optional[int]) -> List[str]:
        raise NotImplementedError


class EchoEngine(Engine):
    """Dependency-free engine that echoes its input, for wiring tests and dry runs."""

    name = "echo"

    def _generate(self, prefixed: Sequence[str], task: str, max_new_tokens: Optional[int]) -> List[str]:
        outputs: List[str] = []
        for text in prefixed:
            payload = strip_task_prefix(text, self.prefixes)
            if task == TASK_SUMMARIZE:
                sentences = sentence_split(payload)
                outputs.append(f"[echo-summary] {sentences[0] if sentences else payload}")
            else:
                outputs.append(f"[echo-en] {payload}")
        return outputs


class Ct2Engine(Engine):
    """CTranslate2 engine matching the runtime already used by ``nepal_summarizer``."""

    name = "ct2"

    def __init__(
        self,
        model_dir: str,
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 4,
        prefixes: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(prefixes)
        try:
            import ctranslate2
            import sentencepiece as spm
        except ImportError as exc:
            raise ServeConfigError(
                "the ct2 backend needs ctranslate2 and sentencepiece: pip install ctranslate2 sentencepiece"
            ) from exc
        resolved = find_ct2_model_dir(model_dir)
        if not resolved:
            raise ServeConfigError(f"no CTranslate2 model.bin found under {model_dir}")
        self.translator = ctranslate2.Translator(resolved, device=device, compute_type=compute_type)
        self.beam_size = beam_size
        self.model_dir = resolved
        sp_path = _first_existing(
            [
                os.path.join(resolved, "sentencepiece.bpe.model"),
                os.path.join(resolved, "spiece.model"),
                os.path.join(resolved, "source.spm"),
                os.path.join(resolved, "vocab", "model.SRC"),
                os.path.join(resolved, "model.SRC"),
            ]
        )
        if sp_path:
            processor = spm.SentencePieceProcessor(model_file=sp_path)
            self._encode = lambda text: processor.encode(text, out_type=str)
            self._decode = lambda tokens: processor.decode(tokens)
            self.tokenizer_kind = "sentencepiece"
            return
        try:
            from transformers import AutoTokenizer
        except ImportError as exc:
            raise ServeConfigError(
                f"no SentencePiece model under {resolved} and transformers is not installed for the "
                "tokenizer fallback"
            ) from exc
        hf_tokenizer = AutoTokenizer.from_pretrained(resolved)
        self._encode = lambda text: hf_tokenizer.convert_ids_to_tokens(hf_tokenizer.encode(text))
        self._decode = lambda tokens: hf_tokenizer.decode(hf_tokenizer.convert_tokens_to_ids(tokens))
        self.tokenizer_kind = "hf"

    def _generate(self, prefixed: Sequence[str], task: str, max_new_tokens: Optional[int]) -> List[str]:
        tokens = [self._encode(text) for text in prefixed]
        results = self.translator.translate_batch(
            tokens,
            beam_size=self.beam_size,
            max_decoding_length=int(max_new_tokens or 256),
            replace_unknowns=True,
        )
        return [self._decode(result.hypotheses[0]) for result in results]


class HfEngine(Engine):
    """HuggingFace seq2seq engine for merged or adapter checkpoints."""

    name = "hf"

    def __init__(
        self,
        model_dir: str,
        device: str = "cpu",
        beam_size: int = 4,
        source_lang: str = "ne_NP",
        target_lang: str = "en_XX",
        prefixes: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(prefixes)
        try:
            import torch
            from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        except ImportError as exc:
            raise ServeConfigError(
                "the hf backend needs torch and transformers: pip install torch transformers sentencepiece"
            ) from exc
        self.torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir)
        model = AutoModelForSeq2SeqLM.from_pretrained(model_dir)
        self.model = model.to(device).eval()
        self.device = device
        self.beam_size = beam_size
        self.source_lang = source_lang
        if hasattr(self.tokenizer, "src_lang"):
            self.tokenizer.src_lang = source_lang
        target_id = None
        try:
            target_id = self.tokenizer.convert_tokens_to_ids(target_lang)
        except (AttributeError, KeyError, TypeError):
            target_id = None
        self.forced_bos_token_id = target_id if isinstance(target_id, int) and target_id >= 0 else None

    def _generate(self, prefixed: Sequence[str], task: str, max_new_tokens: Optional[int]) -> List[str]:
        encoded = self.tokenizer(
            list(prefixed),
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=1024,
        ).to(self.device)
        kwargs = {
            "num_beams": self.beam_size,
            "max_new_tokens": int(max_new_tokens or 256),
        }
        if self.forced_bos_token_id is not None:
            kwargs["forced_bos_token_id"] = self.forced_bos_token_id
        with self.torch.inference_mode():
            generated = self.model.generate(**encoded, **kwargs)
        return self.tokenizer.batch_decode(generated, skip_special_tokens=True)


def build_engine(config: ServeConfig) -> Engine:
    """Instantiates the engine selected by ``config.backend``."""
    if config.backend == "echo":
        return EchoEngine()
    if config.backend == "ct2":
        return Ct2Engine(
            model_dir=config.model_dir,
            device=config.device,
            compute_type=config.compute_type,
            beam_size=config.beam_size,
        )
    if config.backend == "hf":
        return HfEngine(
            model_dir=config.model_dir,
            device=config.device,
            beam_size=config.beam_size,
            source_lang=config.source_lang,
            target_lang=config.target_lang,
        )
    raise ServeConfigError(f"unknown backend {config.backend!r}; expected echo, ct2 or hf")


class InferenceService:
    """Applies input limits, chunking and output trimming on top of an engine."""

    def __init__(self, config: Optional[ServeConfig] = None, engine: Optional[Engine] = None) -> None:
        self.config = config or ServeConfig.from_env()
        self.engine = engine or build_engine(self.config)

    @property
    def backend(self) -> str:
        return self.engine.name

    def describe(self) -> Dict[str, object]:
        return {
            "backend": self.backend,
            "model_dir": getattr(self.engine, "model_dir", self.config.model_dir),
            "max_input_chars": self.config.max_input_chars,
            "max_batch_size": self.config.max_batch_size,
            "max_chunk_chars": self.config.max_chunk_chars,
            "source_lang": self.config.source_lang,
            "target_lang": self.config.target_lang,
        }

    def _validated(self, texts: Sequence[str], task: str) -> List[str]:
        if isinstance(texts, str):
            raise ValueError("expected a list of strings")
        if not texts:
            raise ValueError("at least one input text is required")
        if len(texts) > self.config.max_batch_size:
            raise ValueError(f"at most {self.config.max_batch_size} texts per request, got {len(texts)}")
        cleaned: List[str] = []
        for text in texts:
            if not isinstance(text, str):
                raise ValueError("every input must be a string")
            normalized = normalize_text(text)
            if not normalized:
                raise ValueError("input text must not be empty")
            if len(normalized) > self.config.max_input_chars:
                raise ValueError(
                    f"input exceeds {self.config.max_input_chars} characters; split the document first"
                )
            cleaned.append(normalized)
        validate_task(task)
        return cleaned

    def translate(self, texts: Sequence[str]) -> List[str]:
        """Translates each text to English, translating long inputs chunk by chunk."""
        cleaned = self._validated(texts, TASK_TRANSLATE)
        outputs: List[str] = []
        for text in cleaned:
            chunks = chunk_text(text, self.config.max_chunk_chars)
            pieces: List[str] = []
            for start in range(0, len(chunks), self.config.max_batch_size):
                batch = chunks[start:start + self.config.max_batch_size]
                pieces.extend(self.engine.generate(batch, TASK_TRANSLATE))
            outputs.append(" ".join(piece for piece in pieces if piece).strip())
        return outputs

    def summarize(self, texts: Sequence[str]) -> List[str]:
        """Produces English summaries, trimming over-long documents to the model budget."""
        cleaned = self._validated(texts, TASK_SUMMARIZE)
        trimmed = [text[: self.config.max_doc_chars] for text in cleaned]
        summaries: List[str] = []
        for start in range(0, len(trimmed), self.config.max_batch_size):
            batch = trimmed[start:start + self.config.max_batch_size]
            generated = self.engine.generate(batch, TASK_SUMMARIZE)
            summaries.extend(truncate_words(text, self.config.max_summary_words) for text in generated)
        return summaries
