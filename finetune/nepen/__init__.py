"""Nepali->English translation and summarization fine-tuning pipeline for the Nepal media monitor."""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = [
    "TASKS",
    "TASK_TRANSLATE",
    "TASK_SUMMARIZE",
    "TrainConfig",
    "ServeConfig",
]

from .config import TASKS, TASK_SUMMARIZE, TASK_TRANSLATE, ServeConfig, TrainConfig
