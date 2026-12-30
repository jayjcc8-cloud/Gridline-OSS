"""Read-only evaluations used by the model verification scripts."""

from datetime import datetime

from .. import local_db
from ..hainan_readiness import require_synced
from ..markets import LOCAL, read_snapshot
from . import pattern_inputs, similar_days, similar_decision


def _diagnostic_snapshot(market, day, cutoff):
    dsn = local_db.local_connection()
    if market == "hainan" and day >= datetime.now(LOCAL).date():
        require_synced(dsn, cutoff=cutoff, through=day)
    return read_snapshot(dsn, market)


def recommend_days(market, portfolio, day, cutoff, **options):
    with _diagnostic_snapshot(market, day, cutoff) as conn:
        try:
            pack = similar_days.build(conn, market, portfolio, day, cutoff, operational=True, **options)
            return similar_days.recommendation(pack)
        except similar_decision.NoReference as exc:
            if any(options.get(k) for k in (
                "representative", "local_distortion", "bias_direction", "synthetic_reference",
                "reference_correction", "correction_need", "graded_correction", "correction_revision",
                "response_check",
            )):
                exc.decision["action"] = "manual_review"
            return {"detail": str(exc), "decision": exc.decision}


def load_patterns(market, portfolio, day, cutoff, processed=False):
    with _diagnostic_snapshot(market, day, cutoff) as conn:
        return pattern_inputs.build(conn, market, portfolio, day, cutoff, processed=processed)
