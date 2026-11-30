"""Settings read from the environment (no extra dependency, validated by Pydantic)."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[2]


def _flag(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class Settings(BaseModel):
    database_url: str = "sqlite+aiosqlite:///./eduverify.db"
    llm_provider: str = "fake"
    llm_model: str = ""
    openai_base_url: str | None = None
    data_dir: Path = ROOT / "data"
    seed_on_start: bool = True
    polish_drafts: bool = False  # let the model polish draft wording (required fields are re-checked after)
    match_threshold: float = Field(default=0.85, ge=0.5, le=1.0)
    today: str | None = None  # ISO date override for demos and evals ("what is due on this day")
    demo_mode: bool = False  # public "try it" page: per-visitor isolation (X-Demo-Session), clock, rate limits
    demo_today: str = "2026-11-27"  # each demo visitor's simulated date starts here
    price_in: float = 0.0  # USD per million input tokens (cost estimate only)
    price_out: float = 0.0  # USD per million output tokens
    storage_dir: Path = ROOT / "storage"  # uploaded documents (LocalStorage; S3 later)
    vision_model: str = ""  # the model that reads documents; empty = llm_model
    case_source: str = "local"  # local | http (the CRM's REST API) | sql (read-only views); see docs/CRM_INTEGRATION.md
    crm_mapping: Path | None = None  # integrations/crm/mapping.yaml when None

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            database_url=env.get("DATABASE_URL", cls.model_fields["database_url"].default),
            llm_provider=env.get("LLM_PROVIDER", "fake"),
            llm_model=env.get("LLM_MODEL", ""),
            openai_base_url=env.get("OPENAI_BASE_URL") or None,
            data_dir=Path(env.get("DATA_DIR", str(ROOT / "data"))),
            seed_on_start=_flag(env.get("SEED_ON_START", "1")),
            polish_drafts=_flag(env.get("POLISH_DRAFTS", "")),
            match_threshold=float(env.get("MATCH_THRESHOLD", "0.85")),
            today=env.get("TODAY") or None,
            demo_mode=_flag(env.get("DEMO_MODE", "")),
            demo_today=env.get("DEMO_TODAY") or "2026-11-27",
            price_in=float(env.get("PRICE_IN", "0") or 0),
            price_out=float(env.get("PRICE_OUT", "0") or 0),
            storage_dir=Path(env.get("STORAGE_DIR", str(ROOT / "storage"))),
            vision_model=env.get("VISION_MODEL", ""),
            case_source=(env.get("CASE_SOURCE") or "local").strip().lower(),
            crm_mapping=Path(env["CRM_MAPPING"]) if env.get("CRM_MAPPING") else None,
        )
