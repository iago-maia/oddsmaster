"""
ratings/main_sheet.py
=====================
Workbook-faithful replica of the Main sheet blend that feeds Poisson.
"""
from __future__ import annotations

from datetime import datetime, UTC
import sqlite3
from typing import Any

from odds_engine.ratings.equations import ModelPrediction


MODEL_ORDER = ("SR", "Pi", "PPG", "Elo", "Glicko")
DEFAULT_SR_WEIGHT = 0.7
DEFAULT_H2H_WEIGHT = 0.75
DEFAULT_LAST_X_ROUNDS = 20.0


def build_main_sheet(
    conn: sqlite3.Connection,
    league_id: int,
    home_team: str,
    away_team: str,
    predictions: list[ModelPrediction],
    team_context: dict[str, Any],
    sr_weight: float = DEFAULT_SR_WEIGHT,
    h2h_weight: float = DEFAULT_H2H_WEIGHT,
    manual_sup: float | None = None,
    manual_exp: float | None = None,
    neutral_venue: bool = False,
    selected_h2h_rows: list[int] | None = None,
    home_rounds: float = DEFAULT_LAST_X_ROUNDS,
    away_rounds: float = DEFAULT_LAST_X_ROUNDS,
    league_rounds: float = DEFAULT_LAST_X_ROUNDS,
) -> dict[str, Any]:
    weights = _build_model_weights(sr_weight)
    prediction_map = {prediction.model_name: prediction for prediction in predictions}

    league_stats = _build_league_stats(team_context, league_rounds, home_rounds, away_rounds)
    home_stats = _build_team_stats(home_team, team_context)
    away_stats = _build_team_stats(away_team, team_context)

    home_sr_boost = _compute_boost(
        home_stats["seasons"],
        league_stats,
        field="xg_exp",
        expected_rounds=home_rounds,
    )
    away_sr_boost = _compute_boost(
        away_stats["seasons"],
        league_stats,
        field="xg_exp",
        expected_rounds=away_rounds,
    )
    sr_exp_boost = home_sr_boost * 0.35 + away_sr_boost * 0.65

    home_rating_boost = _compute_boost(
        home_stats["seasons"],
        league_stats,
        field="obs_exp",
        expected_rounds=home_rounds,
    )
    away_rating_boost = _compute_boost(
        away_stats["seasons"],
        league_stats,
        field="obs_exp",
        expected_rounds=away_rounds,
    )
    rating_exp_boost = home_rating_boost * 0.35 + away_rating_boost * 0.65

    model_rows = []
    weighted_sup = 0.0
    weighted_exp = 0.0
    for model_name in MODEL_ORDER:
        prediction = prediction_map.get(model_name)
        boost = sr_exp_boost if model_name == "SR" else rating_exp_boost
        row = _build_model_row(model_name, weights[model_name], prediction, boost)
        model_rows.append(row)
        if row["sup"] is not None:
            weighted_sup += row["weight"] * row["sup"]
        if row["exp"] is not None:
            weighted_exp += row["weight"] * row["exp"]

    home_advantage = league_stats["observed_total"]["home_avg"] - league_stats["observed_total"]["away_avg"]

    h2h_rows = _load_h2h_rows(conn, league_id, home_team, away_team, home_advantage)
    h2h_summary = _summarize_h2h(h2h_rows, set(selected_h2h_rows or []))

    manual_sup_value = 0.0 if manual_sup is None else float(manual_sup)
    manual_exp_value = 0.0 if manual_exp is None else float(manual_exp)

    if h2h_summary["selected_sup"] is not None:
        final_sup = h2h_summary["selected_sup"] * h2h_weight + (1.0 - h2h_weight) * weighted_sup
    else:
        final_sup = weighted_sup
    final_sup = final_sup + manual_sup_value - (home_advantage if neutral_venue else 0.0)

    if h2h_summary["selected_exp"] is not None:
        final_exp = h2h_weight * h2h_summary["selected_exp"] + (1.0 - h2h_weight) * weighted_exp
    else:
        final_exp = weighted_exp
    final_exp = final_exp + manual_exp_value

    home_xg = (final_exp + final_sup) / 2
    away_xg = final_exp - home_xg

    return {
        "weights": weights,
        "league_stats": league_stats,
        "home_team_stats": home_stats,
        "away_team_stats": away_stats,
        "home_advantage": home_advantage,
        "boosts": {
            "home_sr_boost": home_sr_boost,
            "away_sr_boost": away_sr_boost,
            "sr_exp_boost": sr_exp_boost,
            "home_rating_boost": home_rating_boost,
            "away_rating_boost": away_rating_boost,
            "rating_exp_boost": rating_exp_boost,
        },
        "models": model_rows,
        "weighted_models": {
            "sup": weighted_sup,
            "exp": weighted_exp,
        },
        "h2h": h2h_summary,
        "manual": {
            "sup": manual_sup_value,
            "exp": manual_exp_value,
        },
        "neutral_venue": neutral_venue,
        "h2h_weight": h2h_weight,
        "final": {
            "sup": final_sup,
            "exp": final_exp,
            "home_xg": home_xg,
            "away_xg": away_xg,
        },
    }


def _build_model_weights(sr_weight: float) -> dict[str, float]:
    shared_weight = (1.0 - sr_weight) / 4.0
    return {
        "SR": sr_weight,
        "Pi": shared_weight,
        "PPG": shared_weight,
        "Elo": shared_weight,
        "Glicko": shared_weight,
    }


def _build_model_row(
    model_name: str,
    weight: float,
    prediction: ModelPrediction | None,
    exp_boost: float,
) -> dict[str, Any]:
    if prediction is None or not prediction.available:
        return {
            "model": model_name,
            "weight": weight,
            "sup": None,
            "raw_exp": None,
            "boost": exp_boost,
            "exp": None,
            "home_xg": None,
            "away_xg": None,
        }

    exp = prediction.exp * (1.0 + exp_boost)
    home_xg = (exp + prediction.sup) / 2
    away_xg = exp - home_xg
    return {
        "model": model_name,
        "weight": weight,
        "sup": prediction.sup,
        "raw_exp": prediction.exp,
        "boost": exp_boost,
        "exp": exp,
        "home_xg": home_xg,
        "away_xg": away_xg,
    }


def _build_league_stats(
    team_context: dict[str, Any],
    league_rounds: float,
    home_rounds: float,
    away_rounds: float,
) -> dict[str, Any]:
    season_rows = []
    for summary in team_context.get("seasons", []):
        season_rows.append(
            {
                "season_label": summary.get("season_label"),
                "match_count": summary.get("match_count", 0),
                "observed_home_avg": summary.get("avg_home_goals"),
                "observed_away_avg": summary.get("avg_away_goals"),
                "observed_total": _sum_nullable(
                    summary.get("avg_home_goals"),
                    summary.get("avg_away_goals"),
                ),
                "expected_home_avg": summary.get("avg_home_exp"),
                "expected_away_avg": summary.get("avg_away_exp"),
                "expected_total": _sum_nullable(
                    summary.get("avg_home_exp"),
                    summary.get("avg_away_exp"),
                ),
            }
        )

    observed_total = {
        "match_count": _sum_weights(season_rows, "match_count"),
        "home_avg": _weighted_average(season_rows, "observed_home_avg", "match_count"),
        "away_avg": _weighted_average(season_rows, "observed_away_avg", "match_count"),
    }
    observed_total["total"] = _sum_nullable(observed_total["home_avg"], observed_total["away_avg"])

    expected_total = {
        "match_count": _sum_weights(season_rows, "match_count"),
        "home_avg": _weighted_average(season_rows, "expected_home_avg", "match_count"),
        "away_avg": _weighted_average(season_rows, "expected_away_avg", "match_count"),
    }
    expected_total["total"] = _sum_nullable(expected_total["home_avg"], expected_total["away_avg"])

    current_season = season_rows[0] if season_rows else None
    team_count = team_context.get("seasons", [{}])[0].get("team_count", 0) if team_context.get("seasons") else 0
    max_matches = (team_count / 2.0) * league_rounds if team_count else 0.0
    progress = (
        min((current_season or {}).get("match_count", 0) / max_matches, 1.0)
        if max_matches
        else 0.0
    )

    return {
        "seasons": season_rows,
        "observed_total": observed_total,
        "expected_total": expected_total,
        "current_season_progress": progress,
        "previous_season_progress": 1.0 - progress,
        "team_count": team_count,
        "league_rounds": league_rounds,
        "home_rounds": home_rounds,
        "away_rounds": away_rounds,
        "max_matches": max_matches,
    }


def _build_team_stats(team: str, team_context: dict[str, Any]) -> dict[str, Any]:
    season_rows = []
    for summary in team_context.get("seasons", []):
        values = summary.get("team_stats", {}).get(team, {})
        season_rows.append(
            {
                "season_label": summary.get("season_label"),
                "matches_played": values.get("matches_played"),
                "matches_with_odds": values.get("matches_with_odds"),
                "obs_for": values.get("obs_for"),
                "obs_against": values.get("obs_against"),
                "obs_sup": values.get("obs_sup"),
                "obs_exp": values.get("obs_exp"),
                "xg_for": values.get("xg_for"),
                "xg_against": values.get("xg_against"),
                "xg_sup": values.get("xg_sup"),
                "xg_exp": values.get("xg_exp"),
            }
        )

    total = {
        "matches_played": _sum_weights(season_rows, "matches_played"),
        "obs_for": _weighted_average(season_rows, "obs_for", "matches_played"),
        "obs_against": _weighted_average(season_rows, "obs_against", "matches_played"),
        "xg_for": _weighted_average(season_rows, "xg_for", "matches_played"),
        "xg_against": _weighted_average(season_rows, "xg_against", "matches_played"),
    }
    total["obs_sup"] = _diff_nullable(total["obs_for"], total["obs_against"])
    total["obs_exp"] = _sum_nullable(total["obs_for"], total["obs_against"])
    total["xg_sup"] = _diff_nullable(total["xg_for"], total["xg_against"])
    total["xg_exp"] = _sum_nullable(total["xg_for"], total["xg_against"])

    return {
        "team": team,
        "seasons": season_rows,
        "total": total,
    }


def _compute_boost(
    team_seasons: list[dict[str, Any]],
    league_stats: dict[str, Any],
    field: str,
    expected_rounds: float,
) -> float:
    overall_total = league_stats["expected_total"]["total"] if field == "xg_exp" else league_stats["observed_total"]["total"]
    if overall_total in (None, 0):
        return 0.0

    current_row = team_seasons[0] if len(team_seasons) > 0 else None
    prev_row = team_seasons[1] if len(team_seasons) > 1 else None
    older_row = team_seasons[2] if len(team_seasons) > 2 else None

    current_league_total = None
    prev_league_total = None
    if league_stats["seasons"]:
        current_league_total = league_stats["seasons"][0]["expected_total" if field == "xg_exp" else "observed_total"]
    if len(league_stats["seasons"]) > 1:
        prev_league_total = league_stats["seasons"][1]["expected_total" if field == "xg_exp" else "observed_total"]

    current_progress = league_stats["current_season_progress"]
    previous_progress = league_stats["previous_season_progress"]

    if current_row and current_row.get("matches_played"):
        current_matches = float(current_row["matches_played"])
        team_ratio = min(current_matches / expected_rounds, 1.0) if expected_rounds else 0.0
        team_delta = _relative_delta(current_row.get(field), overall_total)
        league_delta = (
            current_progress * _relative_delta(current_league_total, overall_total)
            + previous_progress * _relative_delta(prev_league_total, overall_total)
        )
        return team_ratio * team_delta + (1.0 - team_ratio) * league_delta

    if prev_row and prev_row.get("matches_played"):
        prev_matches = float(prev_row["matches_played"])
        return min(prev_matches / expected_rounds, 1.0) * _relative_delta(prev_row.get(field), overall_total)

    if older_row and older_row.get("matches_played"):
        older_matches = float(older_row["matches_played"])
        return min(older_matches / expected_rounds, 1.0) * _relative_delta(older_row.get(field), overall_total)

    return 0.0


def _load_h2h_rows(
    conn: sqlite3.Connection,
    league_id: int,
    home_team: str,
    away_team: str,
    home_advantage: float,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            m.timestamp_unix,
            m.home_team,
            m.away_team,
            m.home_exp,
            m.away_exp,
            m.home_ft,
            m.away_ft
        FROM matches m
        JOIN seasons s ON s.season_id = m.season_id
        WHERE s.league_id = ?
          AND m.home_ft IS NOT NULL
          AND (
                (m.home_team = ? AND m.away_team = ?)
             OR (m.home_team = ? AND m.away_team = ?)
          )
        ORDER BY m.timestamp_unix DESC, m.rowid ASC
        LIMIT 14
        """,
        (league_id, home_team, away_team, away_team, home_team),
    ).fetchall()

    result = []
    for row in rows:
        sup = None
        exp = None
        if row["home_exp"] is not None and row["away_exp"] is not None:
            sup = float(row["home_exp"]) - float(row["away_exp"])
            exp = float(row["home_exp"]) + float(row["away_exp"])

        normalized_sup = None
        if sup is not None:
            if row["home_team"] == home_team:
                normalized_sup = sup
            elif row["home_team"] == away_team:
                normalized_sup = -sup + home_advantage

        result.append(
            {
                "date": datetime.fromtimestamp(row["timestamp_unix"], UTC).date(),
                "home_team": row["home_team"],
                "away_team": row["away_team"],
                "is_direct": row["home_team"] == home_team and row["away_team"] == away_team,
                "sup": sup,
                "exp": exp,
                "home_ft": row["home_ft"],
                "away_ft": row["away_ft"],
                "normalized_sup": normalized_sup,
            }
        )
    return result


def _summarize_h2h(rows: list[dict[str, Any]], selected_rows: set[int]) -> dict[str, Any]:
    def _average(values: list[float]) -> float | None:
        return (sum(values) / len(values)) if values else None

    all_sup_values = [row["normalized_sup"] for row in rows if row["normalized_sup"] is not None]
    all_exp_values = [row["exp"] for row in rows if row["exp"] is not None]

    direct_sup_values = [row["sup"] for row in rows if row["sup"] is not None and row["is_direct"]]
    direct_exp_values = [row["exp"] for row in rows if row["exp"] is not None and row["is_direct"]]

    selected_sup_values = [
        row["normalized_sup"]
        for idx, row in enumerate(rows)
        if idx in selected_rows and row["normalized_sup"] is not None
    ]
    selected_exp_values = [
        row["exp"]
        for idx, row in enumerate(rows)
        if idx in selected_rows and row["exp"] is not None
    ]

    decorated_rows = []
    for idx, row in enumerate(rows):
        decorated_rows.append({**row, "include": idx in selected_rows})

    return {
        "rows": decorated_rows,
        "all_matches": len(rows),
        "direct_matches": len(direct_sup_values),
        "selected_matches": len(selected_sup_values),
        "all_sup": _average(all_sup_values),
        "all_exp": _average(all_exp_values),
        "direct_sup": _average(direct_sup_values),
        "direct_exp": _average(direct_exp_values),
        "selected_sup": _average(selected_sup_values),
        "selected_exp": _average(selected_exp_values),
    }


def _weighted_average(
    rows: list[dict[str, Any]],
    value_key: str,
    weight_key: str,
) -> float | None:
    weighted_sum = 0.0
    total_weight = 0.0
    for row in rows:
        value = row.get(value_key)
        weight = row.get(weight_key)
        if value is None or weight in (None, 0):
            continue
        weighted_sum += float(value) * float(weight)
        total_weight += float(weight)
    if total_weight == 0:
        return None
    return weighted_sum / total_weight


def _sum_weights(rows: list[dict[str, Any]], weight_key: str) -> float:
    total = 0.0
    for row in rows:
        weight = row.get(weight_key)
        if weight not in (None, ""):
            total += float(weight)
    return total


def _relative_delta(value: float | None, baseline: float | None) -> float:
    if value in (None, "") or baseline in (None, "", 0):
        return 0.0
    return (float(value) - float(baseline)) / float(baseline)


def _sum_nullable(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return float(left) + float(right)


def _diff_nullable(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return float(left) - float(right)
