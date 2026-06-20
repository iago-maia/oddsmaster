"""
ratings/ppg.py
==============
Replica the spreadsheet logic from the points sheet.
"""
from __future__ import annotations

import sqlite3

import pandas as pd

DIV_ZERO = "#DIV/0!"


def _numeric_or_none(value) -> float | None:
    numeric = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    if pd.isna(numeric):
        return None
    return float(numeric)


def compute_ppg(
    conn: sqlite3.Connection,
    league_id: int,
    max_matches: int = 60,
) -> pd.DataFrame:
    """
    Builds the points-sheet parity dataset for a league.

    The spreadsheet stores the rows in descending order, but each row's
    pre-game values come from older matches below it. To replicate that
    exactly we process matches in the reverse direction and flip the final
    output back to descending order.
    """
    seasons = conn.execute(
        """
        SELECT   s.season_id
        FROM     seasons s
        JOIN     matches m ON m.season_id = s.season_id
        WHERE    s.league_id = ?
          AND    m.home_ft IS NOT NULL
          AND    m.timestamp_unix IS NOT NULL
        GROUP BY s.season_id
        ORDER BY MAX(m.timestamp_unix) ASC
        """,
        (league_id,),
    ).fetchall()

    if not seasons:
        return pd.DataFrame()

    rows = []
    for season_row in seasons:
        season_id = season_row["season_id"]
        rows.extend(
            conn.execute(
                """
                SELECT m.timestamp_unix, m.home_team, m.away_team,
                       m.home_ft, m.away_ft, m.home_exp, m.away_exp
                FROM   matches m
                WHERE  m.season_id = ?
                  AND  m.home_ft IS NOT NULL
                  AND  m.timestamp_unix IS NOT NULL
                  AND  m.home_matches_hist <= ?
                  AND  m.away_matches_hist <= ?
                ORDER  BY m.timestamp_unix ASC, m.rowid DESC
                """,
                (season_id, max_matches - 1, max_matches - 1),
            ).fetchall()
        )

    if not rows:
        return pd.DataFrame()

    state: dict[str, list[int]] = {}

    def _get(team: str) -> list[int]:
        if team not in state:
            state[team] = [0, 0]
        return state[team]

    output: list[dict] = []

    for row in rows:
        home = row["home_team"]
        away = row["away_team"]
        home_ft = row["home_ft"]
        away_ft = row["away_ft"]

        home_state = _get(home)
        away_state = _get(away)

        home_pts_pre, home_matches_pre = home_state
        away_pts_pre, away_matches_pre = away_state

        home_ppg_pre = home_pts_pre / home_matches_pre if home_matches_pre > 0 else DIV_ZERO
        away_ppg_pre = away_pts_pre / away_matches_pre if away_matches_pre > 0 else DIV_ZERO

        if home_ft > away_ft:
            home_points, away_points, away_formula_points = 3, 0, 0
        elif home_ft == away_ft:
            home_points, away_points, away_formula_points = 1, 1, 1
        else:
            home_points, away_points, away_formula_points = 0, 3, 4

        home_ppg_post = (home_pts_pre + home_points) / (home_matches_pre + 1)
        away_ppg_post = (away_pts_pre + away_formula_points) / (away_matches_pre + 1)

        home_state[0] += home_points
        home_state[1] += 1
        away_state[0] += away_points
        away_state[1] += 1

        output.append(
            {
                "timestamp": row["timestamp_unix"],
                "home": home,
                "away": away,
                "home_ft": home_ft,
                "away_ft": away_ft,
                "home_exp": row["home_exp"],
                "away_exp": row["away_exp"],
                "home_pts_pre": home_pts_pre,
                "home_matches_pre": home_matches_pre,
                "home_ppg_pre": home_ppg_pre,
                "away_pts_pre": away_pts_pre,
                "away_matches_pre": away_matches_pre,
                "away_ppg_pre": away_ppg_pre,
                "home_pts_post": home_state[0],
                "home_matches_post": home_state[1],
                "home_ppg_post": home_ppg_post,
                "away_pts_post": away_state[0],
                "away_matches_post": away_state[1],
                "away_ppg_post": away_ppg_post,
            }
        )

    return pd.DataFrame(output[::-1])


def get_latest_ppg(df_ppg: pd.DataFrame) -> pd.DataFrame:
    """
    Returns the latest post-match PPG snapshot for each team.
    """
    if df_ppg.empty:
        return pd.DataFrame()

    latest: dict[str, list] = {}
    df_sorted = df_ppg.sort_values("timestamp", ascending=False, kind="stable")

    for _, row in df_sorted.iterrows():
        if row["home"] not in latest:
            latest[row["home"]] = [row["home_pts_post"], row["home_matches_post"], row["home_ppg_post"]]
        if row["away"] not in latest:
            latest[row["away"]] = [row["away_pts_post"], row["away_matches_post"], row["away_ppg_post"]]

    rows = [
        {"Team": team, "Points": values[0], "Matches": values[1], "PPG": _numeric_or_none(values[2])}
        for team, values in latest.items()
    ]
    result = pd.DataFrame(rows)
    result["PPG"] = pd.to_numeric(result["PPG"], errors="coerce")
    return (
        result.sort_values("PPG", ascending=False, na_position="last")
        .reset_index(drop=True)
    )
