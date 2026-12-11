"""The Claude models the app offers, with their prices, from the shipped `ai_models.json`.

A price change is an edit to that file, not to code (B-29).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

FILE_NAME = "ai_models.json"
MTOK = 1_000_000


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    input_usd_per_mtok: float
    output_usd_per_mtok: float


@lru_cache(maxsize=1)
def load() -> tuple[Model, ...]:
    """The model list in file order; the first model is the default."""
    text = resources.files("chess_coach").joinpath(FILE_NAME).read_text(encoding="utf-8")
    return tuple(
        Model(id=item["id"], label=item["label"], input_usd_per_mtok=float(item["input_usd_per_mtok"]),
              output_usd_per_mtok=float(item["output_usd_per_mtok"]))
        for item in json.loads(text)["models"]
    )


def ids() -> tuple[str, ...]:
    return tuple(model.id for model in load())


def get(model_id: str) -> Model:
    for model in load():
        if model.id == model_id:
            return model
    raise KeyError(f"unknown Claude model {model_id!r}")


def cost_usd(model_id: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0,
             cache_write_tokens: int = 0) -> float:
    """The cost of one call; cache read and write tokens are billed at the input price."""
    model = get(model_id)
    billed_input = input_tokens + cache_read_tokens + cache_write_tokens
    return (billed_input * model.input_usd_per_mtok + output_tokens * model.output_usd_per_mtok) / MTOK
