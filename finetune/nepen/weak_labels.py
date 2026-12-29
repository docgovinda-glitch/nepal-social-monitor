"""Optional self-training helper: turns Nepali articles into weak English summaries with a local LLM endpoint."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .config import TASK_SUMMARIZE
from .data import Record, write_records
from .text import normalize_text, truncate_words

DEFAULT_BASE_URL = os.getenv("LOCAL_AI_BASE_URL", "http://127.0.0.1:8081/v1")
DEFAULT_MODEL = os.getenv("NEPEN_WEAK_LABEL_MODEL", "local")
SUMMARY_SYSTEM_PROMPT = (
    "You are a news editor. Translate the Nepali article into English and summarize it in "
    "3 to 5 factual sentences. Keep names, numbers and institutions exact. "
    "Output the English summary only, with no preamble and no bullet points."
)


def build_summary_prompt(text: str, max_words: int = 180) -> List[Dict[str, str]]:
    """Builds the chat messages used to obtain a weak English summary label."""
    body = normalize_text(text)
    if not body:
        raise ValueError("cannot build a prompt from empty text")
    user = f"Summarize this Nepali article in at most {max_words} English words:\n\n{body}"
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def parse_chat_response(payload: Mapping[str, Any]) -> str:
    """Extracts the assistant text from an OpenAI-compatible chat completion payload."""
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("unexpected chat completion payload") from exc
    cleaned = normalize_text(str(content))
    if not cleaned:
        raise ValueError("the model returned an empty summary")
    return cleaned


def _post_chat(client, base_url: str, model: str, messages: List[Dict[str, str]], api_key: str, timeout: float) -> str:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {"model": model, "messages": messages, "temperature": 0.1, "max_tokens": 512}
    response = client.post(f"{base_url.rstrip('/')}/chat/completions", json=body, headers=headers, timeout=timeout)
    response.raise_for_status()
    return parse_chat_response(response.json())


def generate_weak_labels(
    sources: Iterable[str],
    client,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    api_key: str = "",
    max_words: int = 180,
    timeout: float = 120.0,
) -> List[Record]:
    """Calls the endpoint once per source and returns summarization training records."""
    records: List[Record] = []
    for index, source in enumerate(sources):
        text = normalize_text(source)
        if not text:
            continue
        messages = build_summary_prompt(text, max_words=max_words)
        summary = _post_chat(client, base_url, model, messages, api_key, timeout)
        records.append(
            Record(
                task=TASK_SUMMARIZE,
                source=text,
                target=truncate_words(summary, max_words),
                origin=f"weak-label:{index}",
            )
        )
    return records


def read_documents(path: str) -> List[str]:
    """Reads documents from JSONL objects (``text``/``source``) or one raw document per line."""
    documents: List[str] = []
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{path}:{lineno}: invalid JSON ({exc.msg})") from exc
                documents.append(str(payload.get("text") or payload.get("source") or ""))
            else:
                documents.append(line)
    return [document for document in documents if document.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nepen.weak_labels",
        description="Generate weak English summary labels for Nepali articles using a local LLM endpoint.",
    )
    parser.add_argument("--input", required=True, help="JSONL with text/source fields, or one document per line.")
    parser.add_argument("--out", required=True, help="Destination JSONL of summarize records.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--api-key", default=os.getenv("LOCAL_AI_API_KEY", ""))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-words", type=int, default=180)
    parser.add_argument("--limit", type=int, default=0)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        import httpx
    except ImportError:
        print("error: weak labels need httpx: pip install httpx", file=sys.stderr)
        return 1
    try:
        documents = read_documents(args.input)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.limit > 0:
        documents = documents[: args.limit]
    with httpx.Client() as client:
        try:
            records = generate_weak_labels(
                documents,
                client=client,
                base_url=args.base_url,
                model=args.model,
                api_key=args.api_key,
                max_words=args.max_words,
            )
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"error: endpoint call failed ({type(exc).__name__}: {exc})", file=sys.stderr)
            return 1
    written = write_records(records, args.out)
    print(f"wrote {written} weak summarization pairs to {os.path.abspath(args.out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
