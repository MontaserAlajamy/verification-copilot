"""Build the integration's parts from Settings: the mapping, the CRM client, the case source, the worker deps."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import httpx

from .. import documents
from ..config import Settings
from ..llm import LLM, build_llm
from ..storage import Storage
from .client import CrmClient
from .mapping import Mapping, load_mapping
from .processor import Deps
from .source import CaseSource, HttpCrmCaseSource, LocalCaseSource, SqlCaseSource

SOURCES = ("local", "http", "sql")


def build_source(kind: str, mapping: Mapping, client: CrmClient, sessions: Any) -> CaseSource:
    if kind == "local":
        return LocalCaseSource(sessions)
    if kind == "http":
        return HttpCrmCaseSource(client)
    if kind == "sql":
        return SqlCaseSource(mapping, os.environ.get(mapping.sql.url_env, ""))
    raise ValueError(f"unknown CASE_SOURCE {kind!r} ({' | '.join(SOURCES)})")


def default_llm(settings: Settings) -> Callable[[], LLM]:
    box: list[LLM] = []

    def get() -> LLM:
        if not box:
            box.append(build_llm(settings.llm_provider, settings.llm_model, settings.openai_base_url))
        return box[0]
    return get


def default_vision(settings: Settings) -> Callable[[], LLM]:
    box: list[LLM] = []

    def get() -> LLM:
        if not box:
            box.append(documents.build_fake_vision(settings.data_dir) if settings.llm_provider == "fake" else
                       build_llm(settings.llm_provider, settings.vision_model or settings.llm_model,
                                 settings.openai_base_url))
        return box[0]
    return get


def build_deps(settings: Settings, sessions: Any, llm: Callable[[], LLM] | None = None,
               vision: Callable[[], LLM] | None = None, storage: Storage | None = None,
               mapping: Mapping | None = None, transport: httpx.AsyncBaseTransport | None = None,
               source: CaseSource | None = None) -> Deps:
    mapping = mapping or load_mapping(settings.crm_mapping)
    client = CrmClient(mapping, transport=transport)
    polish = default_llm(settings) if settings.polish_drafts else (lambda: None)
    return Deps(mapping=mapping, client=client,
                source=source or build_source(settings.case_source, mapping, client, sessions),
                llm=llm or default_llm(settings), vision=vision or default_vision(settings), storage=storage,
                cert_formats=documents.load_cert_formats(settings.data_dir), threshold=settings.match_threshold,
                polish=polish)
