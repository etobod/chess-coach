"""What a lens reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Candidate:
    """A category a lens proposes for one ply, with the facts it used."""

    ply: int
    lens: str
    category: str
    details: dict[str, Any] = field(default_factory=dict)
