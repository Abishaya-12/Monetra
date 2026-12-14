"""Isolation Forest and rule-based transaction risk detectors."""

from bisect import bisect_left
from dataclasses import dataclass
from typing import Literal, Mapping, Sequence

from sklearn.ensemble import IsolationForest

from .config import DEFAULT_RISK_THRESHOLD
from .features import FeatureRow

MODEL_FEATURES = (
    "count",
    "total_amount",
    "mean_gap_minutes",
    "min_gap_minutes",
    "new_receivers",
    "hour",
    "amount_zscore",
    "tiny_debit_count",
    "is_new_receiver",
)


@dataclass(frozen=True)
class Detection:
    """Risk result for one transaction."""

    risk_score: float
    reason: str
    flagged: bool


class NormalHistoryDetector:
    """Isolation Forest calibrated against normal-history anomaly scores."""

    def __init__(
        self,
        contamination: float | Literal["auto"] = "auto",
        random_state: int = 42,
        risk_threshold: float = DEFAULT_RISK_THRESHOLD,
    ) -> None:
        if not 0 < risk_threshold <= 1:
            raise ValueError("risk_threshold must be between 0 and 1")
        self.risk_threshold = risk_threshold
        self._model = IsolationForest(
            n_estimators=100,
            contamination=contamination,
            random_state=random_state,
        )
        self._normal_scores: list[float] = []

    def fit(self, normal_history: Sequence[FeatureRow]) -> "NormalHistoryDetector":
        """Train on feature rows drawn only from normal transaction history."""
        if not normal_history:
            raise ValueError("At least one normal-history transaction is required")
        matrix = [_vector(row) for row in normal_history]
        self._model.fit(matrix)
        self._normal_scores = sorted(
            float(score) for score in self._model.score_samples(matrix)
        )
        return self

    def score(self, features: FeatureRow) -> Detection:
        """Return a calibrated 0-1 anomaly risk and a human-readable reason."""
        if not self._normal_scores:
            raise RuntimeError("The detector must be fitted before scoring")
        model_score = float(self._model.score_samples([_vector(features)])[0])
        risk = 1.0 - bisect_left(self._normal_scores, model_score) / len(
            self._normal_scores
        )
        risk = min(1.0, max(0.0, risk))
        return Detection(
            risk_score=risk,
            reason=_model_reason(features),
            flagged=risk >= self.risk_threshold,
        )


def _vector(features: Mapping[str, object]) -> list[float]:
    """Convert named feature values to the fixed model input order."""
    try:
        return [float(features[name]) for name in MODEL_FEATURES]
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Feature row is missing valid model features") from error


def _model_reason(features: Mapping[str, object]) -> str:
    """Describe the strongest visible pattern behind an anomaly score."""
    if int(features.get("tiny_debit_count", 0)) > 8:
        count = int(features["tiny_debit_count"])
        return f"{count} tiny debits in 1 hour"
    if features.get("is_new_receiver") and float(features["amount"]) >= 25_000:
        return "Large transfer to a new receiver"
    if float(features["amount_zscore"]) >= 3:
        return "Amount is far above the user's usual"
    if features.get("is_new_receiver"):
        return "Transaction is to a new receiver"
    return "Unusual transaction pattern compared with normal history"


def rule_baseline(
    features: FeatureRow,
    large_amount_threshold: float = 25_000,
) -> Detection:
    """Apply the baseline: over 8 tiny debits or a large new-receiver transfer."""
    if large_amount_threshold <= 0:
        raise ValueError("large_amount_threshold must be positive")

    tiny_debit_count = int(features["tiny_debit_count"])
    large_new_transfer = (
        features["direction"] == "debit"
        and float(features["amount"]) >= large_amount_threshold
        and bool(features["is_new_receiver"])
    )
    if tiny_debit_count > 8:
        return Detection(
            risk_score=1.0,
            reason=f"{tiny_debit_count} tiny debits in 1 hour",
            flagged=True,
        )
    if large_new_transfer:
        return Detection(
            risk_score=1.0,
            reason="Large transfer to a new receiver",
            flagged=True,
        )
    return Detection(
        risk_score=0.0,
        reason="No baseline rule triggered",
        flagged=False,
    )


def combine_detections(model_result: Detection, rule_result: Detection) -> Detection:
    """Combine the Isolation Forest and rule guard using the more cautious result."""
    return Detection(
        risk_score=max(model_result.risk_score, rule_result.risk_score),
        reason=rule_result.reason if rule_result.flagged else model_result.reason,
        flagged=model_result.flagged or rule_result.flagged,
    )
