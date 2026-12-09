"""Load and validate `models.yaml` and `settings.yaml`."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODELS_FILE = ROOT / "models.yaml"
DEFAULT_SETTINGS_FILE = ROOT / "settings.yaml"

METADATA_FIELDS: tuple[str, ...] = (
    "lab",
    "total_params_b",
    "active_params_b",
    "license",
    "context_length",
    "precision",
    "input_price_per_m",
    "output_price_per_m",
    "weights_url",
)

# Sampling parameters a model's `sampling` entry may set, with the range the API accepts.
SAMPLING_PARAMS: dict[str, tuple[float, float]] = {"temperature": (0.0, 2.0), "top_p": (0.0, 1.0)}


@dataclass
class ModelSpec:
    """One model in the cohort, as written in `models.yaml`."""

    name: str
    id: str
    focus: str = ""
    lab: str | None = None
    total_params_b: float | None = None
    active_params_b: float | None = None
    license: str | None = None
    context_length: int | None = None
    precision: str | None = None
    input_price_per_m: float | None = None
    output_price_per_m: float | None = None
    vision: bool = False
    weights_url: str | None = None
    # The publisher's recommended sampling, from the model card: `temperature` and/or `top_p`, plus the
    # `source` they were read from. Sent only when the protocol (or `run --sampling model`) asks for it.
    sampling: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def slug(self) -> str:
        """Filesystem-safe name used for result folders and file names."""
        return self.name.replace("/", "_")

    def applies_to(self, suite: Any) -> bool:
        """Whether this model runs a suite (vision suites need `vision: true`)."""
        from .kinds import get_kind
        return self.vision or not get_kind(suite.kind).needs_vision

    def missing_fields(self) -> list[str]:
        """Metadata fields that are still `null`."""
        return [f for f in METADATA_FIELDS if getattr(self, f) is None]

    def sampling_params(self) -> dict[str, float]:
        """The request fields this model's `sampling` entry sets (empty when it has none)."""
        return {k: self.sampling[k] for k in SAMPLING_PARAMS if (self.sampling or {}).get(k) is not None}


def check_sampling(name: str, sampling: Any) -> None:
    """Raise ValueError unless a `sampling` entry is usable: known parameters in range, and a source."""
    if sampling is None:
        return
    if not isinstance(sampling, dict):
        raise ValueError(f"models.yaml: {name}: `sampling` must be a mapping")
    unknown = sorted(set(sampling) - set(SAMPLING_PARAMS) - {"source"})
    if unknown:
        raise ValueError(f"models.yaml: {name}: unknown `sampling` key(s) {', '.join(unknown)}; "
                         f"use {', '.join(SAMPLING_PARAMS)} and source")
    for key, (low, high) in SAMPLING_PARAMS.items():
        value = sampling.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"models.yaml: {name}: sampling.{key} must be a number from {low:g} to {high:g}")
    if not any(sampling.get(k) is not None for k in SAMPLING_PARAMS):
        raise ValueError(f"models.yaml: {name}: `sampling` sets no parameter; remove it or set one")
    if not str(sampling.get("source") or "").strip():
        raise ValueError(f"models.yaml: {name}: `sampling` needs a `source` (where the values were read)")


def load_models(path: Path = DEFAULT_MODELS_FILE, warn: bool = True) -> list[ModelSpec]:
    """Parse the cohort file. Print a warning for every unknown metadata field."""
    data = yaml.safe_load(path.read_text())
    known = set(ModelSpec.__dataclass_fields__) - {"extra"}
    models: list[ModelSpec] = []
    for raw in data.get("models", []):
        kwargs = {k: v for k, v in raw.items() if k in known}
        extra = {k: v for k, v in raw.items() if k not in known}
        if "name" not in kwargs or "id" not in kwargs:
            raise ValueError(f"models.yaml entry needs `name` and `id`: {raw}")
        spec = ModelSpec(**kwargs, extra=extra)
        check_sampling(spec.name, spec.sampling)
        models.append(spec)
        if warn:
            for f in spec.missing_fields():
                print(f"WARNING: {spec.name}: `{f}` is null in models.yaml", file=sys.stderr)
    names = [m.name for m in models]
    if len(names) != len(set(names)):
        raise ValueError("models.yaml has duplicate `name` values")
    return models


def load_settings(path: Path = DEFAULT_SETTINGS_FILE) -> dict[str, Any]:
    """Parse `settings.yaml` (run knobs and cost-estimate assumptions)."""
    return yaml.safe_load(path.read_text()) or {}


def select_models(models: list[ModelSpec], selector: str) -> list[ModelSpec]:
    """Pick models from a comma list of names or IDs, or `all`."""
    if selector.strip().lower() == "all":
        return models
    wanted = [s.strip().lower() for s in selector.split(",") if s.strip()]
    picked: list[ModelSpec] = []
    for w in wanted:
        match = [
            m for m in models
            if w in (m.name.lower(), m.id.lower(), m.id.split("/")[-1].lower())
        ]
        if not match:
            choices = ", ".join(m.name for m in models)
            raise SystemExit(f"Unknown model '{w}'. Choose from: {choices}")
        picked.extend(x for x in match if x not in picked)
    return picked


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal `.env` loader. Existing environment variables win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
