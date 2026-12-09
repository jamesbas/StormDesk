"""Application settings loaded from the environment and ``.env`` (docs/SPEC.md §5).

Values come from ``azd env get-values`` locally and from Container Apps env vars in Azure.
No secrets live here: every Azure endpoint is called with a Microsoft Entra token.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    foundry_endpoint: str | None = None
    decision_deployment: str = "decision-11"
    llm_deployment: str = "gpt-62-sol"
    llm_base_url: str | None = None
    # Microsoft Learn v1-endpoint examples use this scope (Decision 1.1 uses cognitiveservices).
    # https://learn.microsoft.com/azure/foundry/openai/api-version-lifecycle#code-changes
    llm_token_scope: str = "https://ai.azure.com/.default"  # noqa: S105 (OAuth scope)
    speech_endpoint: str | None = None
    speech_model: str = "MAI-Transcribe-2"

    sql_server: str | None = None
    sql_database: str = "stormdesk"

    nws_user_agent: str | None = None
    nws_areas: str = "OH,IN,KY,WV,PA"

    auto_threshold: float = Field(default=0.85, gt=0, le=1)
    briefing_impact_threshold: float = Field(default=1.5, ge=0, le=3)
    grounded_threshold: float = Field(default=0.80, gt=0, le=1)

    decision_price_per_1m_input: float | None = None
    llm_price_per_1m_input: float | None = None
    llm_price_per_1m_output: float | None = None

    replay_speed: float = Field(default=10.0, gt=0)
    replay_file: Path = Path("replay/synthetic_derecho_ohio_valley.json")
    sites_csv: Path = Path("db/seed/sites_contoso.csv")

    # Fictional ops data for the site_impact state (SPEC §2.7 ops_context); no crews table yet.
    crews_available_in_region: int = Field(default=2, ge=0)
    # Review-queue overrides become eval cases (SPEC §2.11). Container disk is ephemeral in Azure.
    eval_reviews_file: Path = Path("eval/cases/from_reviews.jsonl")

    @field_validator(
        "decision_price_per_1m_input",
        "llm_price_per_1m_input",
        "llm_price_per_1m_output",
        "llm_base_url",
        mode="before",
    )
    @classmethod
    def _unfilled_placeholder_is_none(cls, value: Any) -> Any:
        # .env.example ships "<fill ...>" placeholders; treat them as "not configured".
        if isinstance(value, str) and (not value.strip() or value.strip().startswith("<")):
            return None
        return value

    @property
    def nws_area_list(self) -> list[str]:
        return [area.strip().upper() for area in self.nws_areas.split(",") if area.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
