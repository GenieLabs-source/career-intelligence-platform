from __future__ import annotations


# High-stakes request types require stricter confidence thresholds
HIGH_STAKES = {"offer_evaluation", "retention_predict", "mentor_session"}
STANDARD_THRESHOLD = 0.65
HIGH_STAKES_THRESHOLD = 0.80


class ConfidenceController:
    """
    Sets minimum confidence threshold and determines if Auditor re-check is needed.
    High-stakes outputs (offer advice, retention predictions) require more evidence.
    """

    def get_threshold(self, request_type: str, requested: float) -> float:
        minimum = HIGH_STAKES_THRESHOLD if request_type in HIGH_STAKES else STANDARD_THRESHOLD
        return max(minimum, requested)

    def needs_recheck(self, confidence: float, threshold: float) -> bool:
        return confidence < threshold

    def should_block(self, confidence: float, threshold: float, audit_risk: float) -> bool:
        return audit_risk > 0.8 or (confidence < threshold - 0.2)
