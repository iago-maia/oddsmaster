"""
ratings/glicko.py
=================
Spreadsheet-faithful Glicko ratings.
"""
from __future__ import annotations

import math
import sqlite3

import pandas as pd


INITIAL_RATING = 1500.0
INITIAL_RD = 75.0
Q = math.log(10) / 600.0
DRAW_RESULT = 0.33

RESULT_TABLE = {
    0: 0.33,
    1: 0.8,
    2: 0.93,
    3: 0.99,
    4: 1.0,
    5: 1.0,
    6: 1.0,
    7: 1.0,
    8: 1.0,
    9: 1.0,
    10: 1.0,
    11: 1.0,
    12: 1.0,
    13: 1.0,
    14: 1.0,
    15: 1.0,
    16: 1.0,
    17: 1.0,
    18: 1.0,
    19: 1.0,
    20: 1.0,
}


def _g(rd: float) -> float:
    return 1.0 / math.sqrt(1.0 + 3.0 * Q**2 * rd**2 / math.pi**2)


def _expected(r_self: float, r_opp: float, g_opp: float) -> float:
    return 1.0 / (1.0 + 10 ** (-g_opp * (r_self - r_opp) / 200.0))


def _lookup_result(goal_diff: int) -> float:
    return RESULT_TABLE.get(goal_diff, 1.0)


def _result_from_match(home_ft: int, away_ft: int) -> tuple[float, float]:
    goal_diff = abs(home_ft - away_ft)
    mapped = _lookup_result(goal_diff)

    if home_ft > away_ft:
        return mapped, 1.0 - mapped
    if home_ft == away_ft:
        return DRAW_RESULT, DRAW_RESULT
    return 1.0 - mapped, mapped


def _d_value(g_value: float, expected: float) -> float:
    return math.sqrt((Q**2 * g_value**2 * expected * (1.0 - expected)) ** -1)


def compute_glicko_ratings(
    conn: sqlite3.Connection,
    league_id: int,
    max_matches: int = 60,
) -> pd.DataFrame:
    """
    Computes the Glicko sheet replica for a league.
    """
    rows = conn.execute(
        """
        SELECT m.timestamp_unix, m.home_team, m.away_team,
               m.home_ft, m.away_ft
        FROM   matches m
        JOIN   seasons s ON s.season_id = m.season_id
        WHERE  s.league_id = ?
          AND  m.home_ft IS NOT NULL
          AND  m.timestamp_unix IS NOT NULL
          AND  m.home_matches_hist <= ?
          AND  m.away_matches_hist <= ?
        ORDER  BY m.timestamp_unix ASC, m.rowid ASC
        """,
        (league_id, max_matches - 1, max_matches - 1),
    ).fetchall()

    if not rows:
        return pd.DataFrame()

    state: dict[str, list[float]] = {}

    def _get(team: str) -> list[float]:
        if team not in state:
            state[team] = [INITIAL_RATING, INITIAL_RD]
        return state[team]

    output: list[dict] = []

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_ft = row["home_ft"]
        away_ft = row["away_ft"]

        home_state = _get(home)
        away_state = _get(away)

        pre_R_home, pre_RD_home = home_state
        pre_R_away, pre_RD_away = away_state

        g_home = _g(pre_RD_away)
        g_away = _g(pre_RD_home)
        E_home = _expected(pre_R_home, pre_R_away, g_home)
        E_away = _expected(pre_R_away, pre_R_home, g_away)
        result_home, result_away = _result_from_match(home_ft, away_ft)
        d2_home = _d_value(g_home, E_home)
        d2_away = _d_value(g_away, E_away)

        post_R_home = pre_R_home + (Q / (1.0 / pre_RD_home**2 + 1.0 / d2_home**2)) * (
            g_home * (result_home - E_home)
        )
        post_R_away = pre_R_away + (Q / (1.0 / pre_RD_away**2 + 1.0 / d2_away**2)) * (
            g_away * (result_away - E_away)
        )
        post_RD_home = math.sqrt((1.0 / pre_RD_home**2 + 1.0 / d2_home**2) ** -1)
        post_RD_away = math.sqrt((1.0 / pre_RD_away**2 + 1.0 / d2_away**2) ** -1)

        home_state[0], home_state[1] = post_R_home, post_RD_home
        away_state[0], away_state[1] = post_R_away, post_RD_away

        output.append(
            {
                "timestamp": row["timestamp_unix"],
                "home": home,
                "away": away,
                "home_ft": home_ft,
                "away_ft": away_ft,
                "pre_R_home": round(pre_R_home, 6),
                "pre_R_away": round(pre_R_away, 6),
                "pre_RD_home": round(pre_RD_home, 8),
                "pre_RD_away": round(pre_RD_away, 8),
                "post_R_home": round(post_R_home, 6),
                "post_R_away": round(post_R_away, 6),
                "post_RD_home": round(post_RD_home, 8),
                "post_RD_away": round(post_RD_away, 8),
                "q": round(Q, 12),
                "g_home": round(g_home, 10),
                "E_home": round(E_home, 10),
                "result_home": result_home,
                "d2_home": round(d2_home, 7),
                "g_away": round(g_away, 10),
                "E_away": round(E_away, 10),
                "result_away": result_away,
                "d2_away": round(d2_away, 7),
            }
        )

    return pd.DataFrame(output)


def get_latest_glicko(df_glicko: pd.DataFrame) -> pd.DataFrame:
    """
    Returns the latest Glicko rating/RD for each team.
    """
    if df_glicko.empty:
        return pd.DataFrame()

    latest: dict[str, list[float]] = {}
    for _, row in df_glicko.iterrows():
        latest[row["home"]] = [row["post_R_home"], row["post_RD_home"]]
        latest[row["away"]] = [row["post_R_away"], row["post_RD_away"]]

    result = pd.DataFrame(
        [{"Team": team, "Rating": values[0], "RD": values[1]} for team, values in latest.items()]
    )
    return result.sort_values("Rating", ascending=False).reset_index(drop=True)
