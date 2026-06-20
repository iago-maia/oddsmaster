"""
ratings/data_all.py
===================
Builds the consolidated data_all dataset.

For parity, this module reads the already-computed historical columns from
the matches table instead of recalculating them again. That mirrors the
spreadsheet, where data_all is just a QUERY over the season sheets after
average_expectancies has already filled the historical columns.
"""
from __future__ import annotations

import sqlite3

import pandas as pd


def build_data_all(
    conn: sqlite3.Connection,
    league_id: int,
    min_matches: int = 5,
    max_matches: int = 60,
) -> pd.DataFrame:
    """
    Builds the spreadsheet-style data_all dataset for a league.
    """
    df = pd.read_sql(
        """
        SELECT
            m.timestamp_unix                   AS timestamp,
            m.home_team                        AS home,
            m.away_team                        AS away,
            m.home_ft                          AS home_ft,
            m.away_ft                          AS away_ft,
            m.home_exp                         AS home_exp,
            m.away_exp                         AS away_exp,
            m.home_matches_hist                AS home_matches,
            m.away_matches_hist                AS away_matches,
            m.home_avg_exp_for_hist            AS home_avg_exp_for,
            m.home_avg_exp_ag_hist             AS home_avg_exp_ag,
            m.away_avg_exp_for_hist            AS away_avg_exp_for,
            m.away_avg_exp_ag_hist             AS away_avg_exp_ag,
            m.avg_diff_hist                    AS avg_diff,
            ROUND(m.home_exp - m.away_exp, 3)  AS sup,
            ROUND(m.home_exp + m.away_exp, 3)  AS tot
        FROM   matches m
        JOIN   seasons s ON s.season_id = m.season_id
        WHERE  s.league_id = ?
          AND  m.home_ft IS NOT NULL
          AND  m.timestamp_unix IS NOT NULL
          AND  m.home_exp IS NOT NULL
          AND  m.away_exp IS NOT NULL
          AND  m.avg_diff_hist IS NOT NULL
          AND  m.home_matches_hist >= ?
          AND  m.away_matches_hist >= ?
          AND  m.home_matches_hist <= ?
          AND  m.away_matches_hist <= ?
        ORDER  BY s.season_year DESC, m.timestamp_unix DESC, m.rowid ASC
        """,
        conn,
        params=(league_id, min_matches, min_matches, max_matches - 1, max_matches - 1),
    )

    if df.empty:
        return df

    return df[df["timestamp"] > 0].reset_index(drop=True)


def get_current_team_xg_state(
    conn: sqlite3.Connection,
    league_id: int,
) -> dict[str, dict]:
    """
    Returns the latest running xG state for each team.
    """
    rows = conn.execute(
        """
        SELECT m.home_team, m.away_team, m.home_exp, m.away_exp
        FROM   matches m
        JOIN   seasons s ON s.season_id = m.season_id
        WHERE  s.league_id = ?
          AND  m.home_ft IS NOT NULL
          AND  m.timestamp_unix IS NOT NULL
        ORDER  BY m.timestamp_unix ASC
        """,
        (league_id,),
    ).fetchall()

    state: dict[str, dict] = {}

    def _get(team: str) -> dict:
        if team not in state:
            state[team] = {
                "matches": 0,
                "odds_count": 0,
                "xg_for_sum": 0.0,
                "xg_ag_sum": 0.0,
            }
        return state[team]

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_exp = row["home_exp"]
        away_exp = row["away_exp"]

        home_state = _get(home)
        away_state = _get(away)

        home_state["matches"] += 1
        away_state["matches"] += 1

        if home_exp is not None and away_exp is not None:
            home_state["odds_count"] += 1
            home_state["xg_for_sum"] += home_exp
            home_state["xg_ag_sum"] += away_exp

            away_state["odds_count"] += 1
            away_state["xg_for_sum"] += away_exp
            away_state["xg_ag_sum"] += home_exp

    result: dict[str, dict] = {}
    for team, values in state.items():
        odds_count = values["odds_count"]
        result[team] = {
            "matches": values["matches"],
            "odds_count": odds_count,
            "avg_for": round(values["xg_for_sum"] / odds_count, 3) if odds_count > 0 else None,
            "avg_ag": round(values["xg_ag_sum"] / odds_count, 3) if odds_count > 0 else None,
        }

    return result
