"""Environment-backed configuration. Model IDs must be exact and pinned."""

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv


load_dotenv()


@dataclass(frozen=True)
class ModelConfig:
    research: str
    production: str
    growth: str
    guardian: str

    def for_step(self, step: str) -> str:
        mapping = {
            "RESEARCH": self.research,
            "DEEP_RESEARCH": self.research,
            "PRODUCTION": self.production,
            "GROWTH": self.growth,
            "GUARDIAN": self.guardian,
        }
        model = mapping.get(step)
        if not model or "latest" in model.lower():
            raise ValueError(f"exact pinned model ID required for {step}")
        return model


@dataclass(frozen=True)
class RuntimeConfig:
    database_url: str
    models: ModelConfig
    run_budget_usd: float = 10.0


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def load_config() -> RuntimeConfig:
    database_url = _required("DATABASE_URL")
    models = ModelConfig(
        research=_required("MODEL_RESEARCH"),
        production=_required("MODEL_PRODUCTION"),
        growth=_required("MODEL_GROWTH"),
        guardian=_required("MODEL_GUARDIAN"),
    )
    return RuntimeConfig(
        database_url=database_url,
        models=models,
        run_budget_usd=float(os.getenv("RUN_BUDGET_USD", "10")),
    )
