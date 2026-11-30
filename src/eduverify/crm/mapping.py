"""The CRM mapping (integrations/crm/mapping.yaml), validated by Pydantic.

A new CRM needs a new mapping, not new code: endpoint paths, auth, field names (dotted JSON paths) and the
suggestion kinds are all read from the file. `load_mapping()` raises MappingError with a readable list of problems.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from ..config import ROOT

DEFAULT_PATH = ROOT / "integrations" / "crm" / "mapping.yaml"
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")  # view / column (schema.name)

# Copilot names each object must map (the rest are optional)
REQUIRED = {
    "case": {"crm_id", "holder_name_en", "institution_id"},
    "institution": {"id", "name_en"},
    "email": {"from", "subject", "body"},
    "document": {"crm_case_id", "download_url"},
    "note": {"body"},
    "suggestion": {"suggestion_id", "kind", "draft"},
    "draft": {"to", "subject", "body"},
    "decision": {"decision", "decided_by"},
}
KNOWN = {
    "case": {"crm_id", "reference", "holder_name_en", "holder_name_ar", "institution_id", "institution_name",
             "degree", "major", "graduation_year", "certificate_number", "opened_at"},
    "institution": {"id", "name_en", "name_ar", "country", "verification_email", "alt_contact_email",
                    "typical_response_days", "accredited", "aliases"},
    "email": {"crm_email_id", "crm_case_id", "from", "to", "subject", "body", "received_at", "attachments"},
    "document": {"crm_document_id", "crm_case_id", "file_name", "mime", "download_url"},
    "note": {"author", "body", "kind"},
    "suggestion": {"suggestion_id", "kind", "rule", "draft", "status"},
    "draft": {"to", "subject", "body", "language"},
    "decision": {"decision", "decided_by", "draft"},
}


class MappingError(ValueError):
    pass


class Retry(BaseModel):
    attempts: int = Field(default=4, ge=1, le=10)
    backoff_s: float = Field(default=0.5, ge=0, le=60)
    max_backoff_s: float = Field(default=10, ge=0, le=300)


class CrmConf(BaseModel):
    base_url_env: str = "CRM_BASE_URL"
    default_base_url: str = "http://localhost:5166"
    timeout_s: float = Field(default=10, gt=0, le=120)
    retry: Retry = Retry()
    download_hosts: list[str] = Field(default_factory=list)


class Auth(BaseModel):
    type: Literal["api_key", "bearer", "none"] = "api_key"
    header: str = "X-Api-Key"
    token_env: str = "CRM_API_KEY"


class Webhook(BaseModel):
    secret_env: str = "CRM_WEBHOOK_SECRET"
    signature_header: str = "X-Signature"
    event_id_header: str = "X-Event-Id"
    timestamp_header: str = "X-Timestamp"
    replay_window_s: int = Field(default=300, ge=0)
    event_types: dict[Literal["email_received", "document_uploaded"], str] = Field(
        default_factory=lambda: {"email_received": "email.received", "document_uploaded": "document.uploaded"})


class Endpoints(BaseModel):
    case: str
    search: str
    search_param: str = "search"
    institution: str
    notes: str
    suggestions: str
    health: str = "/health"

    @model_validator(mode="after")
    def _placeholders(self) -> Endpoints:
        need = {"case": "{case_id}", "institution": "{institution_id}", "notes": "{case_id}",
                "suggestions": "{case_id}"}
        bad = [f"endpoints.{k} must contain {p}" for k, p in need.items() if p not in getattr(self, k)]
        for k in ("case", "search", "institution", "notes", "suggestions", "health"):
            if not getattr(self, k).startswith("/"):
                bad.append(f"endpoints.{k} must start with /")
        if bad:
            raise ValueError("; ".join(bad))
        return self


class Constants(BaseModel):
    note_author: str = "Verification Copilot"
    note_kind: str = "ai_analysis"
    suggestion_status: str = "pending"


class SqlConf(BaseModel):
    url_env: str = "CRM_SQL_URL"
    cases_view: str = "v_copilot_cases"
    institutions_view: str = "v_copilot_institutions"
    case_columns: dict[str, str] = Field(default_factory=dict)
    institution_columns: dict[str, str] = Field(default_factory=dict)
    search_limit: int = Field(default=20, ge=1, le=200)

    @model_validator(mode="after")
    def _identifiers(self) -> SqlConf:
        names = [self.cases_view, self.institutions_view, *self.case_columns.values(),
                 *self.institution_columns.values()]
        bad = [n for n in names if not IDENT_RE.match(n)]
        if bad:
            raise ValueError(f"sql: not a plain identifier: {bad} (letters, digits, _ and one optional schema dot)")
        for obj, cols in (("case", self.case_columns), ("institution", self.institution_columns)):
            if cols:
                if missing := REQUIRED[obj] - set(cols):
                    raise ValueError(f"sql.{obj}_columns: missing {sorted(missing)}")
                if unknown := set(cols) - KNOWN[obj]:
                    raise ValueError(f"sql.{obj}_columns: unknown Copilot names {sorted(unknown)}")
        return self


class Mapping(BaseModel):
    version: int = 1
    crm: CrmConf = CrmConf()
    auth: Auth = Auth()
    webhook: Webhook = Webhook()
    endpoints: Endpoints
    list_path: str = ""
    fields: dict[str, dict[str, str]]
    constants: Constants = Constants()
    kinds: dict[str, str] = Field(default_factory=dict)
    sql: SqlConf = SqlConf()

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        problems = []
        for obj, need in REQUIRED.items():
            got = v.get(obj)
            if got is None:
                problems.append(f"fields.{obj} is missing")
                continue
            if missing := need - set(got):
                problems.append(f"fields.{obj}: missing {sorted(missing)}")
            if unknown := set(got) - KNOWN[obj]:
                problems.append(f"fields.{obj}: unknown Copilot names {sorted(unknown)}")
            if empty := [k for k, p in got.items() if not isinstance(p, str) or not p.strip()]:
                problems.append(f"fields.{obj}: empty path for {empty}")
        if unknown_obj := set(v) - set(REQUIRED):
            problems.append(f"fields: unknown objects {sorted(unknown_obj)}")
        if problems:
            raise ValueError("; ".join(problems))
        return v

    # ---------------------------------------------------------------- environment

    def base_url(self) -> str:
        return (os.environ.get(self.crm.base_url_env) or self.crm.default_base_url).rstrip("/")

    def token(self) -> str:
        return os.environ.get(self.auth.token_env, "")

    def webhook_secret(self) -> str:
        return os.environ.get(self.webhook.secret_env, "")

    def auth_headers(self) -> dict[str, str]:
        tok = self.token()
        if not tok or self.auth.type == "none":
            return {}
        if self.auth.type == "bearer":
            return {"Authorization": f"Bearer {tok}"}
        return {self.auth.header: tok}

    # ---------------------------------------------------------------- JSON <-> domain

    def read(self, obj: str, data: Any) -> dict[str, Any]:
        """CRM JSON -> {copilot name: value} for one object (missing paths -> None)."""
        return {name: get_path(data, path) for name, path in self.fields.get(obj, {}).items()}

    def write(self, obj: str, values: dict[str, Any]) -> dict[str, Any]:
        """{copilot name: value} -> CRM JSON for one object (only mapped names are written)."""
        out: dict[str, Any] = {}
        for name, value in values.items():
            path = self.fields.get(obj, {}).get(name)
            if path:
                set_path(out, path, value)
        return out

    def items(self, data: Any) -> list[Any]:
        got = get_path(data, self.list_path) if self.list_path else data
        return got if isinstance(got, list) else []

    def crm_kind(self, kind: str) -> str:
        return self.kinds.get(kind, kind)


def get_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_path(out: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = out
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def parse_mapping(raw: Any, source: str = "mapping") -> Mapping:
    if not isinstance(raw, dict):
        raise MappingError(f"{source}: the file must hold a YAML mapping")
    try:
        return Mapping.model_validate(raw)
    except ValidationError as e:
        lines = [f"{'.'.join(str(x) for x in err['loc']) or '(top)'}: {err['msg']}" for err in e.errors()]
        raise MappingError(f"{source}: " + " | ".join(lines)) from e


def load_mapping(path: Path | str | None = None) -> Mapping:
    p = Path(path or os.environ.get("CRM_MAPPING") or DEFAULT_PATH)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise MappingError(f"{p}: cannot read ({e})") from e
    except yaml.YAMLError as e:
        raise MappingError(f"{p}: not valid YAML ({e})") from e
    return parse_mapping(raw, str(p))
