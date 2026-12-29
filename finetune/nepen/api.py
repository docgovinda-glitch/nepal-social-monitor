"""Loopback HTTP API exposing Nepali->English translation and summarization."""

from __future__ import annotations

import sys
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .config import ServeConfig
from .infer import InferenceService, ServeConfigError

API_VERSION = "1.0.0"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class TextRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Nepali (Devanagari) input text")


class BatchRequest(BaseModel):
    texts: List[str] = Field(..., min_length=1, description="Nepali (Devanagari) input texts")


class TextResponse(BaseModel):
    output: str
    backend: str


class BatchResponse(BaseModel):
    outputs: List[str]
    backend: str


class HealthResponse(BaseModel):
    status: str
    version: str
    backend: str
    model_dir: str
    limits: Dict[str, object]
    tasks: List[str]


def ensure_loopback(host: str) -> str:
    """Rejects bind addresses that would expose the API beyond this machine."""
    normalized = (host or "").strip()
    if normalized not in LOOPBACK_HOSTS:
        raise ValueError(
            f"refusing to bind {host!r}; this API is loopback-only "
            f"(allowed: {', '.join(sorted(LOOPBACK_HOSTS))})"
        )
    return normalized


def _build_service() -> InferenceService:
    return InferenceService(ServeConfig.from_env())


def create_app(service: Optional[InferenceService] = None, config: Optional[ServeConfig] = None) -> FastAPI:
    """Builds the FastAPI app; the engine is resolved lazily unless a service is injected."""
    app = FastAPI(
        title="Nepali to English Translation and Summarization",
        version=API_VERSION,
        description=(
            "Fine-tuned Nepali->English translation and summarization. "
            "Binds to loopback only; put the caller in the same trust boundary."
        ),
    )
    app.state.service = service
    app.state.config = config or ServeConfig()

    def resolve() -> InferenceService:
        if app.state.service is None:
            try:
                app.state.service = _build_service()
            except ServeConfigError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        return app.state.service

    def guarded(call, payload):
        try:
            return call(payload)
        except ServeConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/health", response_model=HealthResponse, tags=["ops"])
    def health() -> HealthResponse:
        engine = resolve()
        cfg: ServeConfig = app.state.config
        return HealthResponse(
            status="ok",
            version=API_VERSION,
            backend=engine.backend,
            model_dir=str(getattr(engine.engine, "model_dir", cfg.model_dir) or ""),
            limits={
                "max_input_chars": cfg.max_input_chars,
                "max_batch_size": cfg.max_batch_size,
                "max_summary_words": cfg.max_summary_words,
            },
            tasks=["translate", "summarize"],
        )

    @app.post("/translate", response_model=TextResponse, tags=["translation"])
    def translate(request: TextRequest) -> TextResponse:
        engine = resolve()
        output = guarded(engine.translate, [request.text])[0]
        return TextResponse(output=output, backend=engine.backend)

    @app.post("/translate/batch", response_model=BatchResponse, tags=["translation"])
    def translate_batch(request: BatchRequest) -> BatchResponse:
        engine = resolve()
        outputs = guarded(engine.translate, request.texts)
        return BatchResponse(outputs=outputs, backend=engine.backend)

    @app.post("/summarize", response_model=TextResponse, tags=["summarization"])
    def summarize(request: TextRequest) -> TextResponse:
        engine = resolve()
        output = guarded(engine.summarize, [request.text])[0]
        return TextResponse(output=output, backend=engine.backend)

    @app.post("/summarize/batch", response_model=BatchResponse, tags=["summarization"])
    def summarize_batch(request: BatchRequest) -> BatchResponse:
        engine = resolve()
        outputs = guarded(engine.summarize, request.texts)
        return BatchResponse(outputs=outputs, backend=engine.backend)

    return app


app = create_app()


def main() -> int:
    try:
        config = ServeConfig.from_env()
        ensure_loopback(config.host)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        import uvicorn
    except ImportError:
        print("error: uvicorn is required to serve the API: pip install uvicorn", file=sys.stderr)
        return 1
    uvicorn.run(app, host=config.host, port=config.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
