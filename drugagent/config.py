"""Portable, type-validated configuration with zero module-level global side effects."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping

from pydantic import BaseModel, Field, SecretStr, field_validator

BASE_DIR = Path(__file__).resolve().parent.parent


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a lightweight .env file (supports quotes, comments, and `export `)."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as source:
            for raw_line in source:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.removeprefix("export ").split("=", 1)
                cleaned_key = key.strip()
                cleaned_value = value.strip()
                if len(cleaned_value) >= 2 and cleaned_value[0] == cleaned_value[-1] and cleaned_value[0] in ("'", '"'):
                    cleaned_value = cleaned_value[1:-1]
                if cleaned_key:
                    values[cleaned_key] = cleaned_value
    except FileNotFoundError:
        pass
    return values


class ProviderConfig(BaseModel):
    """Configuration for one OpenAI-compatible LLM provider."""

    name: str
    base_url: str
    model: str
    api_key: SecretStr = SecretStr("")
    supports_tools: bool = True
    supports_streaming: bool = True
    timeout: float = Field(default=90.0, gt=0)

    @property
    def configured(self) -> bool:
        return bool(self.api_key.get_secret_value().strip())

    def public_metadata(self) -> dict[str, object]:
        """Return safe status metadata without secrets."""
        return {
            "name": self.name,
            "model": self.model,
            "base_url": self.base_url,
            "configured": self.configured,
            "supports_tools": self.supports_tools,
            "supports_streaming": self.supports_streaming,
        }


class EmbeddingConfig(BaseModel):
    """Optional OpenAI-compatible embedding provider configuration."""

    name: str
    base_url: str
    model: str
    api_key: SecretStr = SecretStr("")
    timeout: float = Field(default=30.0, gt=0)

    @property
    def configured(self) -> bool:
        return bool(self.api_key.get_secret_value().strip())


class Settings(BaseModel):
    """Immutable application settings constructed explicitly from environment or args."""

    base_dir: Path = BASE_DIR
    host: str = "127.0.0.1"
    port: int = 8077
    data_dir: Path = BASE_DIR / "data"
    web_dir: Path = BASE_DIR / "web"
    reports_dir: Path = BASE_DIR / "reports"
    cache_dir: Path = BASE_DIR / "data"
    history_db_path: Path | None = None
    providers: list[ProviderConfig] = Field(default_factory=list)
    embedding: EmbeddingConfig | None = None
    pubchem_concurrency: int = Field(default=4, ge=1, le=16)
    http_timeout: float = Field(default=30.0, gt=0)

    @field_validator("port")
    @classmethod
    def _validate_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("DRUGAGENT_PORT 必须介于 1 与 65535 之间")
        return value

    @property
    def resolved_history_db(self) -> Path:
        if self.history_db_path is not None:
            return self.history_db_path
        return self.reports_dir / "history.db"

    @property
    def corpus_path(self) -> Path:
        return self.data_dir / "corpus.json"

    @property
    def candidates_csv_path(self) -> Path:
        return self.data_dir / "egfr_candidates.csv"

    @property
    def paper_cache_path(self) -> Path:
        return self.cache_dir / "paper_cache.json"

    @property
    def embed_cache_path(self) -> Path:
        return self.cache_dir / "embed_cache.json"

    @property
    def smiles_cache_path(self) -> Path:
        return self.cache_dir / "smiles_cache.json"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        env_file: Path | str | None = None,
        base_dir: Path | None = None,
    ) -> Settings:
        root = (base_dir or BASE_DIR).resolve()
        raw_env = dict(os.environ if environ is None else environ)
        resolved_env_file = (
            Path(env_file)
            if env_file is not None
            else Path(raw_env.get("DRUGAGENT_ENV_FILE", str(root / ".env")))
        )
        merged = {**load_env_file(resolved_env_file), **raw_env}

        def resolve_path(env_key: str, default_rel: str) -> Path:
            raw = merged.get(env_key, "").strip()
            candidate = Path(raw) if raw else root / default_rel
            return candidate if candidate.is_absolute() else (root / candidate)

        reports_dir = resolve_path("DRUGAGENT_REPORTS_DIR", "reports")
        cache_dir = resolve_path("DRUGAGENT_CACHE_DIR", "data")
        history_raw = merged.get("DRUGAGENT_HISTORY_DB", "").strip()
        history_db = (
            (Path(history_raw) if Path(history_raw).is_absolute() else root / history_raw)
            if history_raw
            else None
        )

        port = int(merged.get("DRUGAGENT_PORT", "8077"))
        host = merged.get("DRUGAGENT_HOST", "127.0.0.1").strip() or "127.0.0.1"
        pubchem_concurrency = int(merged.get("DRUGAGENT_PUBCHEM_CONCURRENCY", "4"))
        http_timeout = float(merged.get("DRUGAGENT_HTTP_TIMEOUT", "30"))

        providers = _build_providers(merged)
        embedding = _build_embedding(merged)

        return cls(
            base_dir=root,
            host=host,
            port=port,
            data_dir=root / "data",
            web_dir=root / "web",
            reports_dir=reports_dir,
            cache_dir=cache_dir,
            history_db_path=history_db,
            providers=providers,
            embedding=embedding,
            pubchem_concurrency=pubchem_concurrency,
            http_timeout=http_timeout,
        )


def _build_providers(env: Mapping[str, str]) -> list[ProviderConfig]:
    """Build ordered fallback chain supporting arbitrary OpenAI-compatible endpoints."""
    providers_json = env.get("DRUGAGENT_PROVIDERS_JSON", "").strip()
    if providers_json:
        raw_items = json.loads(providers_json)
        if not isinstance(raw_items, list):
            raise ValueError("DRUGAGENT_PROVIDERS_JSON 必须是 JSON 数组")
        parsed: list[ProviderConfig] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise ValueError("DRUGAGENT_PROVIDERS_JSON 中的每一项必须是对象")
            key = str(item.get("api_key") or item.get("key") or "")
            parsed.append(
                ProviderConfig(
                    name=str(item.get("name") or f"custom-{idx + 1}"),
                    base_url=str(item["base_url"]),
                    model=str(item["model"]),
                    api_key=SecretStr(key),
                    supports_tools=bool(item.get("supports_tools", True)),
                    supports_streaming=bool(item.get("supports_streaming", True)),
                    timeout=float(item.get("timeout", 90.0)),
                )
            )
        return parsed

    chain: list[ProviderConfig] = []

    # 1. Explicit OpenAI-compatible primary endpoint (supports Ollama, vLLM, OpenRouter, Azure proxy, etc.)
    custom_url = env.get("DRUGAGENT_LLM_BASE_URL", "").strip()
    custom_key = env.get("DRUGAGENT_LLM_API_KEY", "").strip()
    custom_model = env.get("DRUGAGENT_LLM_MODEL", "").strip()
    if custom_url:
        # Local OpenAI-compatible servers (e.g. Ollama/vLLM) often ignore API keys; allow keyless local URLs.
        effective_key = custom_key or "local-no-key"
        chain.append(
            ProviderConfig(
                name=env.get("DRUGAGENT_LLM_NAME", "custom").strip() or "custom",
                base_url=custom_url,
                model=custom_model or env.get("DRUGAGENT_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
                api_key=SecretStr(effective_key),
                supports_tools=env.get("DRUGAGENT_LLM_TOOLS", "true").lower() not in ("0", "false", "no"),
                supports_streaming=env.get("DRUGAGENT_LLM_STREAM", "true").lower() not in ("0", "false", "no"),
            )
        )

    # 2. Standard OpenAI-compatible env vars (OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL)
    openai_key = env.get("OPENAI_API_KEY", "").strip()
    if openai_key:
        chain.append(
            ProviderConfig(
                name="openai",
                base_url=env.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip()
                or "https://api.openai.com/v1",
                model=env.get("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
                api_key=SecretStr(openai_key),
            )
        )

    # 3. Default GLM & DeepSeek entries (always listed in status for clarity & v0.5 compatibility)
    chain.append(
        ProviderConfig(
            name="glm",
            base_url=env.get("GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").strip()
            or "https://open.bigmodel.cn/api/paas/v4",
            model=env.get("DRUGAGENT_MODEL", "glm-4-flash").strip() or "glm-4-flash",
            api_key=SecretStr(env.get("GLM_API_KEY", "").strip()),
        )
    )
    chain.append(
        ProviderConfig(
            name="deepseek",
            base_url=env.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
            or "https://api.deepseek.com",
            model=env.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
            api_key=SecretStr(env.get("DEEPSEEK_API_KEY", "").strip()),
        )
    )
    return chain


def _build_embedding(env: Mapping[str, str]) -> EmbeddingConfig | None:
    """Resolve optional embedding provider; defaults to GLM embedding-3 when GLM_API_KEY exists."""
    emb_url = env.get("DRUGAGENT_EMBEDDING_BASE_URL", "").strip()
    emb_key = env.get("DRUGAGENT_EMBEDDING_API_KEY", "").strip()
    emb_model = env.get("DRUGAGENT_EMBEDDING_MODEL", "").strip()
    if emb_url and emb_model:
        return EmbeddingConfig(
            name="custom-embedding",
            base_url=emb_url,
            model=emb_model,
            api_key=SecretStr(emb_key or "local-no-key"),
        )
    glm_key = env.get("GLM_API_KEY", "").strip()
    if glm_key:
        return EmbeddingConfig(
            name="glm",
            base_url=env.get("GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").strip()
            or "https://open.bigmodel.cn/api/paas/v4",
            model=emb_model or "embedding-3",
            api_key=SecretStr(glm_key),
        )
    openai_key = env.get("OPENAI_API_KEY", "").strip()
    if openai_key and emb_model:
        return EmbeddingConfig(
            name="openai",
            base_url=env.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip()
            or "https://api.openai.com/v1",
            model=emb_model,
            api_key=SecretStr(openai_key),
        )
    return None
