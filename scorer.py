from __future__ import annotations

from models import Preferences, ScoreBreakdown, TeeTime


def explain_tee_time(tt: TeeTime, prefs: Preferences) -> ScoreBreakdown:
    if not (prefs.earliest <= tt.local_time <= prefs.latest):
        return ScoreBreakdown(False, 0.0, "outside_time_window")

    delta_seconds = abs(
        (tt.local_time.hour * 3600 + tt.local_time.minute * 60)
        - (prefs.preferred_time.hour * 3600 + prefs.preferred_time.minute * 60)
    )
    time_score = max(0.0, 50.0 - delta_seconds / 60.0)
    rate = tt.compatible_rate_for_preferences(prefs)
    if rate is None:
        return ScoreBreakdown(False, 0.0, "party_or_holes_unavailable")
    if rate.green_fee > prefs.max_price:
        return ScoreBreakdown(False, 0.0, "over_budget")

    price_bonus = 5.0 * (1.0 - rate.green_fee / prefs.max_price)
    score = time_score + 45.0 + price_bonus
    return ScoreBreakdown(
        True,
        round(score, 1),
        None,
        round(time_score, 1),
        45.0,
        round(price_bonus, 1),
    )


def score_tee_time(tt: TeeTime, prefs: Preferences) -> float:
    return explain_tee_time(tt, prefs).score


def rank_tee_times(
    teetimes: list[TeeTime],
    prefs: Preferences,
) -> list[tuple[TeeTime, float]]:
    scored = [(tt, score_tee_time(tt, prefs)) for tt in teetimes]
    scored = [(tt, s) for tt, s in scored if s > 0]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored
