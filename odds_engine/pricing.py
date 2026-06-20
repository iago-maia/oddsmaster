"""
High-level pricing orchestrator (Streamlit-agnostic).

Wraps the per-league heavy state (ratings, regressions, team context) and the
per-match prediction pipeline so the Pricing and Value Finder pages share the
same code path without duplicating the orchestration.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

import pandas as pd

from odds_engine.ratings.data_all import build_data_all, get_current_team_xg_state
from odds_engine.ratings.elo import compute_elo_ratings
from odds_engine.ratings.equations import (
    compute_elo_regression,
    compute_glicko_regression,
    compute_league_regressions,
    compute_observed_goals_regression,
    compute_ppg_regression,
    compute_team_regressions,
    extract_latest_elo,
    extract_latest_glicko,
    extract_latest_pi,
    extract_latest_ppg,
    predict_match,
)
from odds_engine.ratings.glicko import compute_glicko_ratings
from odds_engine.ratings.main_sheet import build_main_sheet
from odds_engine.ratings.pi_ratings import compute_pi_ratings
from odds_engine.ratings.poisson_grid import (
    build_default_handicap_lines,
    build_poisson_grid,
)
from odds_engine.ratings.ppg import compute_ppg
from odds_engine.ratings.team_context import build_team_context


DEFAULT_SR_WEIGHT = 0.70
DEFAULT_H2H_WEIGHT = 0.75
DEFAULT_MARGIN = 105.0


@dataclass
class LeagueState:
    league_id: int
    df_data_all: pd.DataFrame
    xg_state: dict
    df_pi: pd.DataFrame
    df_elo: pd.DataFrame
    df_glicko: pd.DataFrame
    df_ppg: pd.DataFrame
    team_context: dict
    team_regs: dict
    league_reg: Any
    obs_reg: Any
    ppg_reg: Any
    elo_reg: Any
    glicko_reg: Any
    latest_pi: dict
    latest_elo: dict
    latest_glicko: dict
    latest_ppg: dict


def load_league_state(db_path: str, league_id: int) -> LeagueState:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    df_data_all = build_data_all(conn, league_id, min_matches=5, max_matches=60)
    xg_state = get_current_team_xg_state(conn, league_id)
    df_pi = compute_pi_ratings(conn, league_id)
    df_elo = compute_elo_ratings(conn, league_id)
    df_glicko = compute_glicko_ratings(conn, league_id)
    df_ppg = compute_ppg(conn, league_id)
    team_context = build_team_context(conn, league_id)

    rows = conn.execute(
        """
        SELECT m.home_ft, m.away_ft
        FROM matches m
        JOIN seasons s ON s.season_id = m.season_id
        WHERE s.league_id = ? AND m.home_ft IS NOT NULL
        """,
        (league_id,),
    ).fetchall()
    n = len(rows)
    avg_total = sum(r["home_ft"] + r["away_ft"] for r in rows) / n if n else 0.0
    avg_gd = sum(r["home_ft"] - r["away_ft"] for r in rows) / n if n else 0.0
    obs_reg = compute_observed_goals_regression(
        conn, league_id, league_avg_total=avg_total, league_avg_gd=avg_gd,
    )
    conn.close()

    return LeagueState(
        league_id=league_id,
        df_data_all=df_data_all,
        xg_state=xg_state,
        df_pi=df_pi,
        df_elo=df_elo,
        df_glicko=df_glicko,
        df_ppg=df_ppg,
        team_context=team_context,
        team_regs=compute_team_regressions(df_data_all),
        league_reg=compute_league_regressions(df_data_all),
        obs_reg=obs_reg,
        ppg_reg=compute_ppg_regression(df_ppg),
        elo_reg=compute_elo_regression(df_elo),
        glicko_reg=compute_glicko_regression(df_glicko),
        latest_pi=extract_latest_pi(df_pi),
        latest_elo=extract_latest_elo(df_elo),
        latest_glicko=extract_latest_glicko(df_glicko),
        latest_ppg=extract_latest_ppg(df_ppg),
    )


def price_match(
    db_path: str,
    state: LeagueState,
    home_team: str,
    away_team: str,
    *,
    sr_weight: float = DEFAULT_SR_WEIGHT,
    h2h_weight: float = DEFAULT_H2H_WEIGHT,
    margin: float = DEFAULT_MARGIN,
    extra_handicap_lines: list[float] | None = None,
) -> dict[str, Any]:
    predictions = predict_match(
        home_team,
        away_team,
        state.team_regs,
        state.league_reg,
        state.obs_reg,
        state.xg_state,
        state.latest_pi,
        state.latest_ppg,
        state.latest_elo,
        state.latest_glicko,
        state.ppg_reg,
        state.elo_reg,
        state.glicko_reg,
        team_context=state.team_context,
    )
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    base = build_main_sheet(
        conn,
        state.league_id,
        home_team,
        away_team,
        predictions,
        state.team_context,
        sr_weight=sr_weight,
        h2h_weight=h2h_weight,
    )
    conn.close()

    final = base["final"]
    handicap_lines = build_default_handicap_lines(final["sup"])
    if extra_handicap_lines:
        for raw_line in extra_handicap_lines:
            try:
                line = round(float(raw_line), 2)
            except (TypeError, ValueError):
                continue
            if all(abs(line - existing) > 0.005 for existing in handicap_lines):
                handicap_lines.append(line)
        handicap_lines = sorted(set(handicap_lines))
    poisson = build_poisson_grid(
        float(final["home_xg"]),
        float(final["away_xg"]),
        handicap_lines=handicap_lines,
        margin=margin,
    )
    return {
        "predictions": predictions,
        "main": base,
        "poisson": poisson,
    }


def ev_pct(market_odd: float | None, fair_odd: float | None) -> float | None:
    """EV % for a back bet. Positive means market overpriced vs model."""
    if market_odd in (None, 0) or fair_odd in (None, 0):
        return None
    try:
        m = float(market_odd)
        f = float(fair_odd)
    except (TypeError, ValueError):
        return None
    if m != m or f != f:  # NaN
        return None
    return (m / f - 1.0) * 100.0
