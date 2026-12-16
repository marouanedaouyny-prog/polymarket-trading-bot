"""Edge-based confidence — resolves the neutral-sentiment deadlock."""

from __future__ import annotations


def resolve_confidence(
    model_prob: float,
    price: float,
    sentiment_score: float | None = None,
    research_modifier: float = 1.0,
) -> tuple[float, float]:
    """Return ``(confidence, edge)``.

    Base confidence comes from the calibrated ML edge. Sentiment/Grok are a
    bounded ±5-point modifier; a neutral score of 0.0 means "no adjustment",
    not 0% confidence.
    """
    try:
        model_prob = float(model_prob)
        price = float(price)
    except (TypeError, ValueError):
        return 0.0, 0.0
    if price <= 0 or price >= 1 or model_prob <= 0 or model_prob >= 1:
        return 0.0, 0.0

    edge = model_prob - price
    ml_confidence = min(98.0, max(50.0, 60.0 + abs(edge) * 250.0))
    sentiment_adj = 0.0
    if sentiment_score is not None:
        try:
            score = float(sentiment_score)
        except (TypeError, ValueError):
            score = 0.0
        if score > 0.0:
            sentiment_adj = (score - 0.5) * 10.0
    try:
        modifier = float(research_modifier)
    except (TypeError, ValueError):
        modifier = 1.0
    confidence = min(100.0, max(0.0, ml_confidence + sentiment_adj * modifier))
    return confidence, edge
