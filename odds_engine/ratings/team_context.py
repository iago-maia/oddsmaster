"""
ratings/team_context.py
=======================
Helpers that replicate the hidden workbook context sheets used by the
equations/Main flow:
  - teams      -> last X team-perspective supremacy form
  - team_ratings -> season-weighted odds supremacy and PPG blends
"""
from __future__ import annotations

import sqlite3
from typing import Any


SR_SEASON_WEIGHTS = (0.7, 0.2, 0.1)
LAST_X_MATCHES = 10
LAST_X_WEIGHT = 0.8


def build_team_context(
    conn: sqlite3.Connection,
    league_id: int,
    last_x_matches: int = LAST_X_MATCHES,
    last_x_weight: float = LAST_X_WEIGHT,
) -> dict[str, Any]:
    seasons = _load_recent_seasons(conn, league_id, limit=3)
    season_summaries = []
    for season in seasons:
        summary = _build_season_summary(conn, season["season_id"])
        summary.update(season)
        season_summaries.append(summary)

    current = season_summaries[0] if season_summaries else None
    current_match_count = current["match_count"] if current else 0
    current_team_count = current["team_count"] if current else 0

    denominator = 10 * current_team_count / 2 if current_team_count else 0
    current_season_weight = min(1.0, current_match_count / denominator) if denominator else 0.0

    all_teams: set[str] = set()
    for summary in season_summaries:
        all_teams.update(summary["team_stats"].keys())

    odds_sup_by_team: dict[str, dict[str, float | None]] = {}
    odds_sup_weighted: dict[str, float | None] = {}

    slot_names = ("cs", "csm1", "csm2")
    for team in sorted(all_teams):
        slot_values: dict[str, float | None] = {}
        weighted = 0.0
        has_weighted_value = False
        for idx, slot in enumerate(slot_names):
            value = None
            if idx < len(season_summaries):
                value = season_summaries[idx]["team_stats"].get(team, {}).get("xg_sup")
            slot_values[slot] = value
            if value is not None:
                has_weighted_value = True
                weighted += SR_SEASON_WEIGHTS[idx] * value
        odds_sup_by_team[team] = slot_values
        odds_sup_weighted[team] = weighted if has_weighted_value else None

    recent_sup = _build_recent_supremacy(conn, league_id, last_x_matches)
    ppg_fixed = _build_team_ppg(conn, league_id)
    ppg_cs = _build_team_ppg(conn, league_id, season_id=current["season_id"] if current else None)

    ppg_blended: dict[str, float | None] = {}
    for team in sorted(all_teams):
        fixed_value = ppg_fixed.get(team)
        current_value = ppg_cs.get(team)
        if fixed_value is None and current_value is None:
            ppg_blended[team] = None
        elif current_value is None:
            ppg_blended[team] = fixed_value
        elif fixed_value is None:
            ppg_blended[team] = current_value
        else:
            ppg_blended[team] = (
                (1.0 - current_season_weight) * fixed_value
                + current_season_weight * current_value
            )

    return {
        "last_x_matches": last_x_matches,
        "last_x_weight": last_x_weight,
        "current_season_weight": current_season_weight,
        "seasons": season_summaries,
        "odds_sup_by_team": odds_sup_by_team,
        "odds_sup_weighted": odds_sup_weighted,
        "recent_sup": recent_sup,
        "ppg_fixed": ppg_fixed,
        "ppg_cs": ppg_cs,
        "ppg_blended": ppg_blended,
    }


def build_match_prediction_inputs(
    home_team: str,
    away_team: str,
    team_context: dict[str, Any],
) -> dict[str, float | None]:
    last_x_matches = int(team_context.get("last_x_matches", LAST_X_MATCHES))
    last_x_weight = float(team_context.get("last_x_weight", LAST_X_WEIGHT))

    recent_sup = team_context.get("recent_sup", {})
    odds_sup_weighted = team_context.get("odds_sup_weighted", {})
    ppg_blended = team_context.get("ppg_blended", {})

    sr_last_x_home = recent_sup.get(home_team, {}).get("avg")
    sr_last_x_away = recent_sup.get(away_team, {}).get("avg")
    sr_all_home = odds_sup_weighted.get(home_team)
    sr_all_away = odds_sup_weighted.get(away_team)

    sr_home = _blend_last_x_value(
        recent_sup.get(home_team, {}).get("count", 0),
        sr_last_x_home,
        sr_all_home,
        last_x_matches,
        last_x_weight,
    )
    sr_away = _blend_last_x_value(
        recent_sup.get(away_team, {}).get("count", 0),
        sr_last_x_away,
        sr_all_away,
        last_x_matches,
        last_x_weight,
    )

    ppg_home = ppg_blended.get(home_team)
    ppg_away = ppg_blended.get(away_team)

    return {
        "sr_last_x_home": sr_last_x_home,
        "sr_last_x_away": sr_last_x_away,
        "sr_all_home": sr_all_home,
        "sr_all_away": sr_all_away,
        "sr_home": sr_home,
        "sr_away": sr_away,
        "sr_diff": (sr_home - sr_away) if sr_home is not None and sr_away is not None else None,
        "ppg_home": ppg_home,
        "ppg_away": ppg_away,
        "ppg_diff": (ppg_home - ppg_away) if ppg_home is not None and ppg_away is not None else None,
    }


def _load_recent_seasons(
    conn: sqlite3.Connection,
    league_id: int,
    limit: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT season_id, season_label, season_year
        FROM seasons
        WHERE league_id = ?
        ORDER BY season_year DESC, season_id DESC
        LIMIT ?
        """,
        (league_id, limit),
    ).fetchall()
    return [
        {
            "season_id": row["season_id"],
            "season_label": row["season_label"],
            "season_year": row["season_year"],
        }
        for row in rows
    ]


def _build_season_summary(conn: sqlite3.Connection, season_id: int) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT home_team, away_team, home_ft, away_ft, home_exp, away_exp
        FROM matches
        WHERE season_id = ?
          AND home_ft IS NOT NULL
        ORDER BY timestamp_unix ASC, rowid ASC
        """,
        (season_id,),
    ).fetchall()

    team_stats: dict[str, dict[str, float]] = {}

    def _state(team: str) -> dict[str, float]:
        if team not in team_stats:
            team_stats[team] = {
                "matches_played": 0.0,
                "matches_with_odds": 0.0,
                "goals_for": 0.0,
                "goals_against": 0.0,
                "home_exp_for_sum": 0.0,
                "away_exp_for_sum": 0.0,
                "home_exp_against_sum": 0.0,
                "away_exp_against_sum": 0.0,
            }
        return team_stats[team]

    total_home_goals = 0.0
    total_away_goals = 0.0
    total_home_exp = 0.0
    total_away_exp = 0.0
    exp_match_count = 0

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_ft = float(row["home_ft"])
        away_ft = float(row["away_ft"])
        home_exp = row["home_exp"]
        away_exp = row["away_exp"]

        home_state = _state(home)
        away_state = _state(away)

        home_state["matches_played"] += 1
        away_state["matches_played"] += 1
        home_state["goals_for"] += home_ft
        home_state["goals_against"] += away_ft
        away_state["goals_for"] += away_ft
        away_state["goals_against"] += home_ft

        total_home_goals += home_ft
        total_away_goals += away_ft

        if home_exp is not None and away_exp is not None:
            home_state["matches_with_odds"] += 1
            away_state["matches_with_odds"] += 1
            home_state["home_exp_for_sum"] += float(home_exp)
            home_state["home_exp_against_sum"] += float(away_exp)
            away_state["away_exp_for_sum"] += float(away_exp)
            away_state["away_exp_against_sum"] += float(home_exp)
            total_home_exp += float(home_exp)
            total_away_exp += float(away_exp)
            exp_match_count += 1

    result_stats: dict[str, dict[str, float | None]] = {}
    for team, values in team_stats.items():
        matches_played = int(values["matches_played"])
        matches_with_odds = int(values["matches_with_odds"])

        avg_obs_for = values["goals_for"] / matches_played if matches_played else None
        avg_obs_against = values["goals_against"] / matches_played if matches_played else None

        if matches_with_odds:
            avg_exp_for = (
                round(values["home_exp_for_sum"], 3) + round(values["away_exp_for_sum"], 3)
            ) / matches_with_odds
            avg_exp_against = (
                round(values["home_exp_against_sum"], 3) + round(values["away_exp_against_sum"], 3)
            ) / matches_with_odds
            xg_for = round(avg_exp_for, 3)
            xg_against = round(avg_exp_against, 3)
            xg_sup = round(xg_for - xg_against, 3)
            xg_exp = round(xg_for + xg_against, 3)
        else:
            xg_for = None
            xg_against = None
            xg_sup = None
            xg_exp = None

        result_stats[team] = {
            "matches_played": matches_played,
            "matches_with_odds": matches_with_odds,
            "obs_for": avg_obs_for,
            "obs_against": avg_obs_against,
            "obs_sup": (avg_obs_for - avg_obs_against) if avg_obs_for is not None else None,
            "obs_exp": (avg_obs_for + avg_obs_against) if avg_obs_for is not None else None,
            "xg_for": xg_for,
            "xg_against": xg_against,
            "xg_sup": xg_sup,
            "xg_exp": xg_exp,
        }

    match_count = len(rows)
    team_count = len(result_stats)

    return {
        "season_id": season_id,
        "match_count": match_count,
        "team_count": team_count,
        "avg_home_goals": (total_home_goals / match_count) if match_count else None,
        "avg_away_goals": (total_away_goals / match_count) if match_count else None,
        "avg_home_exp": (total_home_exp / exp_match_count) if exp_match_count else None,
        "avg_away_exp": (total_away_exp / exp_match_count) if exp_match_count else None,
        "exp_match_count": exp_match_count,
        "team_stats": result_stats,
    }


def _build_recent_supremacy(
    conn: sqlite3.Connection,
    league_id: int,
    last_x_matches: int,
) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.home_team, m.away_team, m.home_exp, m.away_exp
        FROM matches m
        JOIN seasons s ON s.season_id = m.season_id
        WHERE s.league_id = ?
          AND m.home_ft IS NOT NULL
          AND m.home_exp IS NOT NULL
          AND m.away_exp IS NOT NULL
        ORDER BY m.timestamp_unix DESC, m.rowid ASC
        """,
        (league_id,),
    ).fetchall()

    result: dict[str, dict[str, Any]] = {}

    def _entry(team: str) -> dict[str, Any]:
        if team not in result:
            result[team] = {"values": [], "count": 0, "avg": None}
        return result[team]

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        sup = float(row["home_exp"]) - float(row["away_exp"])

        home_entry = _entry(home)
        if home_entry["count"] < last_x_matches:
            home_entry["values"].append(sup)
            home_entry["count"] += 1

        away_entry = _entry(away)
        if away_entry["count"] < last_x_matches:
            away_entry["values"].append(-sup)
            away_entry["count"] += 1

    for values in result.values():
        if values["values"]:
            values["avg"] = sum(values["values"]) / len(values["values"])

    return result


def _build_team_ppg(
    conn: sqlite3.Connection,
    league_id: int,
    season_id: int | None = None,
) -> dict[str, float]:
    query = """
        SELECT m.home_team, m.away_team, m.home_ft, m.away_ft
        FROM matches m
        JOIN seasons s ON s.season_id = m.season_id
        WHERE s.league_id = ?
          AND m.home_ft IS NOT NULL
    """
    params: list[Any] = [league_id]
    if season_id is not None:
        query += " AND m.season_id = ?"
        params.append(season_id)
    query += " ORDER BY m.timestamp_unix ASC, m.rowid ASC"

    rows = conn.execute(query, tuple(params)).fetchall()

    points: dict[str, float] = {}
    matches: dict[str, float] = {}

    def _ensure(team: str) -> None:
        if team not in points:
            points[team] = 0.0
            matches[team] = 0.0

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_ft = int(row["home_ft"])
        away_ft = int(row["away_ft"])

        _ensure(home)
        _ensure(away)

        matches[home] += 1
        matches[away] += 1

        if home_ft > away_ft:
            points[home] += 3
        elif home_ft < away_ft:
            points[away] += 3
        else:
            points[home] += 1
            points[away] += 1

    return {
        team: (points[team] / matches[team]) if matches[team] else None
        for team in matches
    }


def _blend_last_x_value(
    count: int,
    last_x_avg: float | None,
    overall_value: float | None,
    last_x_matches: int,
    last_x_weight: float,
) -> float | None:
    if overall_value is None:
        return last_x_avg
    if count >= last_x_matches and last_x_avg is not None:
        return last_x_weight * last_x_avg + (1.0 - last_x_weight) * overall_value
    return overall_value
