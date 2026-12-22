"""
Features package initialization.
Exports exponential recency helpers (match probability calibration lives in
``shared/probability_calibration.py``).
"""
from __future__ import annotations

from .recency import (
    calculate_recency_weight,
    compute_weighted_team_form,
)

__all__ = [
    "calculate_recency_weight",
    "compute_weighted_team_form",
]
