"""
ratings/elo.py
==============
Spreadsheet-faithful Elo ratings.
"""
from __future__ import annotations

import sqlite3

import pandas as pd


K = 30.0
HOME_ADV = 200.0
DIVISOR = 400.0
INITIAL_ELO = 1500.0
DEFAULT_G_COEFF = 3.5

G_COEFF_TABLE = {
    0: 1.0,
    1: 1.0,
    2: 1.51,
    3: 1.85,
    4: 2.11,
    5: 2.32,
    6: 2.49,
    7: 2.64,
    8: 2.77,
    9: 2.88,
    10: 2.99,
    11: 3.09,
    12: 3.18,
    13: 3.27,
    14: 3.36,
    15: 3.45,
    16: 3.5,
    17: 3.5,
    18: 3.5,
    19: 3.5,
    20: 3.5,
}


def _g_coeff(goal_diff: int) -> float:
    return G_COEFF_TABLE.get(goal_diff, DEFAULT_G_COEFF)


def compute_elo_ratings(
    conn: sqlite3.Connection,
    league_id: int,
    max_matches: int = 60,
) -> pd.DataFrame:
    """
    Computes the Elo sheet replica for a league.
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

    state: dict[str, float] = {}

    def _get(team: str) -> float:
        if team not in state:
            state[team] = INITIAL_ELO
        return state[team]

    output: list[dict] = []

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_ft = row["home_ft"]
        away_ft = row["away_ft"]

        pre_elo_home = _get(home)
        pre_elo_away = _get(away)

        dr = pre_elo_home - pre_elo_away + HOME_ADV
        w_e = 1.0 / (10 ** (-dr / DIVISOR) + 1.0)

        if home_ft > away_ft:
            result_home = 1.0
            result_away = 0.0
        elif home_ft == away_ft:
            result_home = 0.5
            result_away = 0.5
        else:
            result_home = 0.0
            result_away = 1.0

        goal_diff = abs(home_ft - away_ft)
        g_coeff = _g_coeff(goal_diff)

        home_delta = K * g_coeff * (result_home - w_e)
        away_delta = K * g_coeff * (result_away - (1.0 - w_e))

        post_elo_home = pre_elo_home + home_delta
        post_elo_away = pre_elo_away + away_delta

        state[home] = post_elo_home
        state[away] = post_elo_away

        output.append(
            {
                "timestamp": row["timestamp_unix"],
                "home": home,
                "away": away,
                "home_ft": home_ft,
                "away_ft": away_ft,
                "pre_elo_home": round(pre_elo_home, 6),
                "pre_elo_away": round(pre_elo_away, 6),
                "post_elo_home": round(post_elo_home, 6),
                "post_elo_away": round(post_elo_away, 6),
                "goal_diff": goal_diff,
                "G_coeff": g_coeff,
                "dr": round(dr, 8),
                "w_e": round(w_e, 10),
                "result_home": result_home,
                "result_away": result_away,
                "result": result_home,
                "home_delta": round(home_delta, 9),
                "away_delta": round(away_delta, 9),
                "k": K,
            }
        )

    return pd.DataFrame(output)


def get_latest_elo(df_elo: pd.DataFrame) -> pd.DataFrame:
    """
    Returns the latest Elo for each team.
    """
    if df_elo.empty:
        return pd.DataFrame()

    latest: dict[str, float] = {}
    for _, row in df_elo.iterrows():
        latest[row["home"]] = row["post_elo_home"]
        latest[row["away"]] = row["post_elo_away"]

    result = pd.DataFrame(
        [{"Team": team, "Elo": rating} for team, rating in latest.items()]
    )
    return result.sort_values("Elo", ascending=False).reset_index(drop=True)
