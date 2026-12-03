"""LLM client abstraction.

The LLM is **the AI assistant running the framework** (Kiro, Claude Code, Codex CLI,
opencode, Cursor). The Python package does not call any hosted LLM API (no Bedrock /
Anthropic). Instead, the ``handoff`` provider runs in *hand-off* mode: ``convert-schema`` /
``convert-code`` write prompt bundles to the workspace and mark each unit ``pending`` in the
manifest. The assistant's ``db-migration-construction`` skill then reads each prompt, produces
the target DDL, writes it to the unit's output ``.sql`` file, and marks it ``converted``.
``apply-schema`` applies them.

This keeps the package runnable standalone while letting the assistant be the converter.
A different backend (e.g. a hosted API) could be added by implementing another
``LLMClient`` subclass and selecting it via ``llm.provider`` in
``migration-config.yaml`` — but no such backend ships by default.
"""
from __future__ import annotations

from typing import Any, Dict

# Accepted spellings of the hand-off provider. "kiro" is the pre-multi-assistant name and
# stays accepted so existing migration-config.yaml files keep working.
HANDOFF_PROVIDERS = ("handoff", "kiro", "manual")


class LLMClient:
    """Base class. ``convert`` returns DDL text, or raises HandoffRequired."""

    provider = "base"

    def convert(self, prompt: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError


class HandoffRequired(Exception):
    """Raised by hand-off providers: conversion is performed by the AI assistant, not here."""


class HandoffClient(LLMClient):
    """Default provider. Conversion is performed by the assistant's construction skill.

    The client itself does not generate DDL; it signals that the caller should
    persist the prompt bundle for the AI assistant to convert.
    """

    provider = "handoff"

    def convert(self, prompt: str) -> str:
        raise HandoffRequired(
            "provider 'handoff': conversion is performed by the AI assistant's "
            "db-migration-construction skill from the written prompt bundle")


def make_client(llm_cfg: Dict[str, Any]) -> LLMClient:
    provider = (llm_cfg.get("provider") or "handoff").strip().lower()
    if provider in HANDOFF_PROVIDERS:
        return HandoffClient()
    raise ValueError(
        f"unsupported llm.provider '{provider}'. This build ships the 'handoff' "
        "provider only (conversion is done by the AI assistant). To add a hosted "
        "backend, implement an LLMClient subclass in conversion/llm_client.py.")
