"""Convert a win probability into decimal and American odds."""
from __future__ import annotations


def odds_from_probability(probability: float) -> dict:
    prob = min(0.99, max(0.01, float(probability)))
    decimal = round(1.0 / prob, 3)
    if prob >= 0.5:
        american = int(round(-100.0 * prob / (1.0 - prob)))
    else:
        american = int(round(100.0 * (1.0 - prob) / prob))
    return {
        "probability": round(prob, 4),
        "decimal": decimal,
        "american": american,
    }
