"""
ratings/equations.py
====================
Fase 3: Regressões e equações preditivas.

Replica EXATA da aba 'equations' da planilha original.

DOIS espaços de regressão separados:
  - Espaço xG:   C4:E4 (sup→tot), D5:E5 (avg_diff→sup)  → usado por SR
  - Espaço Real:  K11:M11 (GD_real→tot_real)              → usado por Pi/PPG/Elo/Glicko

As regressões rating→sup (PPG, Elo, Glicko) também operam no espaço REAL:
  Y = home_ft - away_ft (GD real), NÃO xG sup.

Seções:
  3.1 — Per-team regressions (reg_results)
  3.2 — League-level regressions (xG: C4:E4 + D5:E5)
  3.2b — Observed-goals regression (K11:M11) + ajuste S8
  3.3 — Rating regressions (PPG, Elo, Glicko → GD real)
  3.4 — 5 prediction models (SR, Pi, PPG, Elo, Glicko)
  3.5 — team_ratings consolidation
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd

from odds_engine.ratings.pi_ratings import _gd_pred
from odds_engine.ratings.team_context import build_match_prediction_inputs


# ================================================================== #
#  Dataclasses
# ================================================================== #

@dataclass
class TeamRegression:
    """Resultado da regressão por time (3.1)."""
    team: str
    n_matches: int
    # Linear: avg_diff → sup  (avg_diff = diff xG combinada ambos times)
    lin_slope: float
    lin_intercept: float
    # Polinomial grau 2: sup → tot (xG)
    poly_a: float
    poly_b: float
    poly_c: float


@dataclass
class LeagueRegression:
    """Regressões nível liga no espaço xG (3.2) — usadas por SR."""
    # C4:E4 — Quadrática: xg_tot = a·xg_sup² + b·xg_sup + c
    quad_a: float
    quad_b: float
    quad_c: float
    # D5:E5 — Linear: xg_sup = slope·avg_diff + intercept
    sr_slope: float      # era obs_slope — renomeado para clareza
    sr_intercept: float  # era obs_intercept


@dataclass
class ObservedGoalsRegression:
    """Regressão K11:M11 no espaço gols REAIS (3.2b) — usada por Pi/PPG/Elo/Glicko."""
    # K11:M11 — Quadrática: real_tot = a·real_GD² + b·real_GD + c
    obs_a: float
    obs_b: float
    obs_c: float
    # S8 — Ajuste: real_tot_liga - predição no GD médio da liga
    ajuste_s8: float


@dataclass
class RatingRegression:
    """Regressão de um rating → GD real (sup observado)."""
    model_name: str
    # PPG/Elo: linear (slope, intercept)
    slope: Optional[float] = None
    intercept: Optional[float] = None
    # Glicko: multivariada [b0, b1, b2, b3, b4]
    coeffs: Optional[list[float]] = None


@dataclass
class ModelPrediction:
    """Predição de um modelo para um jogo."""
    model_name: str
    sup: float = 0.0
    exp: float = 0.0
    available: bool = True
    fallback_used: bool = False


# ================================================================== #
#  3.1 — Regressões por time (reg_results)
# ================================================================== #

def compute_team_regressions(
    df_data_all: pd.DataFrame,
    min_matches: int = 20,
) -> dict[str, TeamRegression]:
    """
    Para cada time com >= min_matches em data_all (contando TODOS os jogos),
    calcula regressões usando todos os jogos (home + away):
      - Linear:  avg_diff → sup   (diferença xG combinada → match supremacy)
      - Poly grau 2: sup → tot    (match supremacy → match total xG)

    Replica linear_regression.gs original: filtra por (home == team || away == team).
    O x_diff é avg_diff = (home_for - home_ag) - (away_for - away_ag).

    Para predição, o SR usa:
      avg_diff_atual = (home_for - home_ag) - (away_for - away_ag)
      pred_sup_h = slope_h × avg_diff + intercept_h
      pred_sup_a = slope_a × avg_diff + intercept_a
      match_sup = (pred_sup_h + pred_sup_a) / 2
      match_exp = (poly_home(pred_sup_h) + poly_away(pred_sup_a)) / 2
    """
    if df_data_all.empty:
        return {}

    needed = ["avg_diff", "sup", "tot"]
    df = df_data_all.dropna(subset=needed).copy()

    if df.empty:
        return {}

    all_teams = set(df["home"].unique()) | set(df["away"].unique())
    results: dict[str, TeamRegression] = {}

    for team in all_teams:
        # Todos os jogos onde o time participa (home ou away)
        rows = df[(df["home"] == team) | (df["away"] == team)]

        n = len(rows)
        if n < min_matches:
            continue

        x_diff = rows["avg_diff"].values
        x_close = rows["sup"].values
        y_totals = rows["tot"].values

        # Linear: avg_diff → sup
        try:
            lin_coeffs = np.polyfit(x_diff, x_close, 1)
        except (np.linalg.LinAlgError, ValueError):
            continue

        # Polinomial grau 2: sup → tot
        try:
            poly_coeffs = np.polyfit(x_close, y_totals, 2)
        except (np.linalg.LinAlgError, ValueError):
            continue

        results[team] = TeamRegression(
            team=team,
            n_matches=n,
            lin_slope=float(lin_coeffs[0]),
            lin_intercept=float(lin_coeffs[1]),
            poly_a=float(poly_coeffs[0]),
            poly_b=float(poly_coeffs[1]),
            poly_c=float(poly_coeffs[2]),
        )

    return results


# ================================================================== #
#  3.2 — Regressões nível liga (espaço xG) — C4:E4, D5:E5
# ================================================================== #

def compute_league_regressions(
    df_data_all: pd.DataFrame,
) -> Optional[LeagueRegression]:
    """
    Regressões globais sobre data_all no espaço xG:
      C4:E4 — Quadrática: xg_tot = a·xg_sup² + b·xg_sup + c
      D5:E5 — Linear: xg_sup = slope·avg_diff + intercept

    Usadas APENAS pelo SR (team-level fallback + league-level).
    """
    df = df_data_all.dropna(subset=["avg_diff", "sup", "tot"]).copy()
    if len(df) < 3:
        return None

    avg_diff = df["avg_diff"].values
    sup = df["sup"].values
    tot = df["tot"].values

    # C4:E4 — xg_sup → xg_tot
    try:
        quad = np.polyfit(sup, tot, 2)
    except (np.linalg.LinAlgError, ValueError):
        return None

    # D5:E5 — avg_diff → xg_sup
    try:
        lin = np.polyfit(avg_diff, sup, 1)
    except (np.linalg.LinAlgError, ValueError):
        return None

    return LeagueRegression(
        quad_a=float(quad[0]),
        quad_b=float(quad[1]),
        quad_c=float(quad[2]),
        sr_slope=float(lin[0]),
        sr_intercept=float(lin[1]),
    )


# ================================================================== #
#  3.2b — Regressão gols observados (K11:M11) + ajuste S8
# ================================================================== #

def compute_observed_goals_regression(
    conn: sqlite3.Connection,
    league_id: int,
    league_avg_total: float,
    league_avg_gd: float,
) -> Optional[ObservedGoalsRegression]:
    """
    Regressão K11:M11 da planilha: gols REAIS de TODAS as partidas.

    K11:M11 = LINEST(home_ft+away_ft, (home_ft-away_ft)^{1,2})
      → real_tot = a·real_GD² + b·real_GD + c

    Fontes: data_cs!G:H + data_csm1!G:H + data_csm2!G:H (sem filtro de min_matches).

    S8 = league_avg_total - (a·league_avg_gd² + b·league_avg_gd + c)
      = Main!W4 - (K11·(U4-V4)² + L11·(U4-V4) + M11)

    Args:
        conn: conexão SQLite
        league_id: ID da liga
        league_avg_total: Main!W4 (média total gols observados da liga)
        league_avg_gd: Main!U4 - Main!V4 (GD médio da liga)
    """
    rows = conn.execute("""
        SELECT m.home_ft, m.away_ft
        FROM   matches m
        JOIN   seasons s ON s.season_id = m.season_id
        WHERE  s.league_id = ?
          AND  m.home_ft IS NOT NULL
        ORDER  BY m.timestamp_unix ASC
    """, (league_id,)).fetchall()

    if len(rows) < 10:
        return None

    real_gd = np.array([r["home_ft"] - r["away_ft"] for r in rows], dtype=float)
    real_tot = np.array([r["home_ft"] + r["away_ft"] for r in rows], dtype=float)

    try:
        coeffs = np.polyfit(real_gd, real_tot, 2)
    except (np.linalg.LinAlgError, ValueError):
        return None

    obs_a = float(coeffs[0])
    obs_b = float(coeffs[1])
    obs_c = float(coeffs[2])

    # S8 = observado - predito no ponto médio da liga
    predicted_at_avg = obs_a * league_avg_gd**2 + obs_b * league_avg_gd + obs_c
    ajuste_s8 = league_avg_total - predicted_at_avg

    return ObservedGoalsRegression(
        obs_a=obs_a,
        obs_b=obs_b,
        obs_c=obs_c,
        ajuste_s8=ajuste_s8,
    )


# ================================================================== #
#  3.3 — Rating regressions (rating_diff → GD real)
# ================================================================== #

def compute_ppg_regression(
    df_ppg: pd.DataFrame,
    min_matches: int = 5,
) -> Optional[RatingRegression]:
    """
    L21:M21 da planilha.

    LINEST sobre aba points diretamente:
      Y = home_ft - away_ft (GD real)
      X = home_ppg_pre - away_ppg_pre
      Filtro: ambos times com >= min_matches prévios

    NÃO usa data_all. Roda diretamente no DF de points.
    """
    if df_ppg.empty:
        return None

    df = df_ppg.copy()
    df["home_ppg_pre_num"] = pd.to_numeric(df["home_ppg_pre"], errors="coerce")
    df["away_ppg_pre_num"] = pd.to_numeric(df["away_ppg_pre"], errors="coerce")
    df = df.dropna(subset=["home_ppg_pre_num", "away_ppg_pre_num"]).copy()
    # Filtro: ambos times com >= min_matches prévios
    df = df[
        (df["home_matches_pre"] >= min_matches) &
        (df["away_matches_pre"] >= min_matches)
    ]
    if len(df) < 3:
        return None

    x = (df["home_ppg_pre_num"] - df["away_ppg_pre_num"]).values
    y = (df["home_ft"] - df["away_ft"]).astype(float).values

    try:
        coeffs = np.polyfit(x, y, 1)
    except (np.linalg.LinAlgError, ValueError):
        return None

    return RatingRegression(
        model_name="PPG",
        slope=float(coeffs[0]),
        intercept=float(coeffs[1]),
    )


def compute_elo_regression(
    df_elo: pd.DataFrame,
    burn_in: int = 10,
) -> Optional[RatingRegression]:
    """
    L16:M16 da planilha.

    LINEST sobre aba elo_ratings (a partir da row 12 = burn_in 10):
      Y = home_ft - away_ft (GD real)
      X = pre_elo_home - pre_elo_away (Elo diff)

    NÃO usa data_all. Roda diretamente no DF de elo.
    """
    if df_elo.empty or len(df_elo) <= burn_in:
        return None

    df = df_elo.iloc[burn_in:].copy()
    df = df.dropna(subset=["pre_elo_home", "pre_elo_away", "home_ft", "away_ft"])
    if len(df) < 10:
        return None

    x = (df["pre_elo_home"] - df["pre_elo_away"]).values
    y = (df["home_ft"] - df["away_ft"]).astype(float).values

    try:
        coeffs = np.polyfit(x, y, 1)
    except (np.linalg.LinAlgError, ValueError):
        return None

    return RatingRegression(
        model_name="Elo",
        slope=float(coeffs[0]),
        intercept=float(coeffs[1]),
    )


def compute_glicko_regression(
    df_glicko: pd.DataFrame,
    burn_in: int = 10,
) -> Optional[RatingRegression]:
    """
    J32:N32 da planilha.

    LINEST multivariada sobre aba glicko_ratings (a partir da row 12 = burn_in 10):
      Y = home_ft - away_ft (GD real)
      X = [R_home, R_away, RD_home, RD_away]

    NÃO usa data_all. Roda diretamente no DF de glicko.
    """
    if df_glicko.empty or len(df_glicko) <= burn_in:
        return None

    df = df_glicko.iloc[burn_in:].copy()
    cols = ["pre_R_home", "pre_R_away", "pre_RD_home", "pre_RD_away", "home_ft", "away_ft"]
    df = df.dropna(subset=cols)
    if len(df) < 10:
        return None

    X = np.column_stack([
        np.ones(len(df)),
        df["pre_R_home"].values,
        df["pre_R_away"].values,
        df["pre_RD_home"].values,
        df["pre_RD_away"].values,
    ])
    y = (df["home_ft"] - df["away_ft"]).astype(float).values

    try:
        result, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
    except np.linalg.LinAlgError:
        return None

    return RatingRegression(
        model_name="Glicko",
        coeffs=[float(c) for c in result],
    )


# ================================================================== #
#  3.4 — 5 modelos de predição
# ================================================================== #

def predict_match(
    home_team: str,
    away_team: str,
    team_regs: dict[str, TeamRegression],
    league_reg: LeagueRegression,
    obs_reg: Optional[ObservedGoalsRegression],
    xg_state: dict[str, dict],
    latest_pi: dict[str, list[float]],
    latest_ppg: dict[str, list],
    latest_elo: dict[str, float],
    latest_glicko: dict[str, list[float]],
    ppg_reg: Optional[RatingRegression],
    elo_reg: Optional[RatingRegression],
    glicko_reg: Optional[RatingRegression],
    team_context: Optional[dict] = None,
) -> list[ModelPrediction]:
    """
    Roda os 5 modelos de predição para home vs away.

    Args:
        league_reg: Regressão xG (C4:E4, D5:E5) — para SR
        obs_reg: Regressão gols reais (K11:M11 + S8) — para Pi/PPG/Elo/Glicko
        xg_state: {team: {avg_for, avg_ag, matches, odds_count}}
        latest_pi: {team: [home_rating, away_rating]}
        latest_ppg: {team: [points, matches, ppg]}
        latest_elo: {team: elo}
        latest_glicko: {team: [rating, rd]}

    Returns:
        Lista de 5 ModelPrediction.
    """
    predictions = []

    def _obs_exp(sup: float) -> float:
        """K11·sup² + L11·sup + M11 + S8 — para Pi/PPG/Elo/Glicko."""
        if obs_reg is None:
            return 0.0
        return (obs_reg.obs_a * sup**2 + obs_reg.obs_b * sup +
                obs_reg.obs_c + obs_reg.ajuste_s8)

    # ── 1. Score Rate (SR) ──────────────────────────────────────────
    sr = _predict_sr(home_team, away_team, team_regs, league_reg, xg_state, team_context)
    predictions.append(sr)

    # ── 2. Pi Rating ────────────────────────────────────────────────
    pi = ModelPrediction(model_name="Pi")
    if home_team in latest_pi and away_team in latest_pi and obs_reg is not None:
        gda = _gd_pred(latest_pi[home_team][0])   # home team's home rating
        gdb = _gd_pred(latest_pi[away_team][1])    # away team's away rating
        pi.sup = gda - gdb
        pi.exp = _obs_exp(pi.sup)
    else:
        pi.available = False
    predictions.append(pi)

    # ── 3. PPG ──────────────────────────────────────────────────────
    ppg = ModelPrediction(model_name="PPG")
    if (ppg_reg and ppg_reg.slope is not None and obs_reg is not None and
            home_team in latest_ppg and away_team in latest_ppg):
        ppg_diff = _get_ppg_diff(home_team, away_team, latest_ppg, team_context)
        if ppg_diff is not None:
            ppg.sup = ppg_reg.slope * ppg_diff + ppg_reg.intercept
            ppg.exp = _obs_exp(ppg.sup)
        else:
            ppg.available = False
    else:
        ppg.available = False
    predictions.append(ppg)

    # ── 4. Elo ──────────────────────────────────────────────────────
    elo = ModelPrediction(model_name="Elo")
    if (elo_reg and elo_reg.slope is not None and obs_reg is not None and
            home_team in latest_elo and away_team in latest_elo):
        elo_diff = latest_elo[home_team] - latest_elo[away_team]
        elo.sup = elo_reg.slope * elo_diff + elo_reg.intercept
        elo.exp = _obs_exp(elo.sup)
    else:
        elo.available = False
    predictions.append(elo)

    # ── 5. Glicko ───────────────────────────────────────────────────
    gl = ModelPrediction(model_name="Glicko")
    if (glicko_reg and glicko_reg.coeffs is not None and obs_reg is not None and
            home_team in latest_glicko and away_team in latest_glicko):
        b = glicko_reg.coeffs
        rh, rdh = latest_glicko[home_team]
        ra, rda = latest_glicko[away_team]
        gl.sup = b[0] + b[1]*rh + b[2]*ra + b[3]*rdh + b[4]*rda
        gl.exp = _obs_exp(gl.sup)
    else:
        gl.available = False
    predictions.append(gl)

    return predictions


def _predict_sr(
    home_team: str,
    away_team: str,
    team_regs: dict[str, TeamRegression],
    league_reg: LeagueRegression,
    xg_state: dict[str, dict],
    team_context: Optional[dict] = None,
) -> ModelPrediction:
    """
    Score Rate: usa regressões por time ou fallback para liga.

    SR opera INTEIRAMENTE no espaço xG. Nunca usa K11:M11 nem S8.

    Team-level (Q20/R20):
      Q20 = (L3 + L7) / 2   onde L3/L7 = slope·avg_diff + intercept
      R20 = (M3 + M7) / 2   onde M3/M7 = poly(pred_sup)

    Fallback (Q3/R3):
      Q3 = D5·avg_diff + E5   (avg_diff → xg_sup)
      R3 = C4·Q3² + D4·Q3 + E4   (xg_sup → xg_tot, SEM S8)
    """
    sr = ModelPrediction(model_name="SR")

    home_has_reg = home_team in team_regs
    away_has_reg = away_team in team_regs
    home_has_state = home_team in xg_state and xg_state[home_team]["avg_for"] is not None
    away_has_state = away_team in xg_state and xg_state[away_team]["avg_for"] is not None

    sr_inputs = None
    if team_context is not None:
        sr_inputs = build_match_prediction_inputs(home_team, away_team, team_context)
    sr_diff = sr_inputs["sr_diff"] if sr_inputs is not None else None

    if home_has_reg and away_has_reg and sr_diff is not None:
        hr = team_regs[home_team]
        ar = team_regs[away_team]

        # L3/L7: cada regressão recebe o MESMO avg_diff
        pred_sup_h = hr.lin_slope * sr_diff + hr.lin_intercept
        pred_sup_a = ar.lin_slope * sr_diff + ar.lin_intercept

        # Q20 = (L3 + L7) / 2
        sr.sup = (pred_sup_h + pred_sup_a) / 2

        # M3 = poly_home(L3), M7 = poly_away(L7), R20 = (M3+M7)/2
        exp_h = hr.poly_a * pred_sup_h**2 + hr.poly_b * pred_sup_h + hr.poly_c
        exp_a = ar.poly_a * pred_sup_a**2 + ar.poly_b * pred_sup_a + ar.poly_c
        sr.exp = (exp_h + exp_a) / 2
    else:
        # Fallback: league level (Q3/R3)
        sr.fallback_used = True
        if sr_diff is not None:
            sr.sup = league_reg.sr_slope * sr_diff + league_reg.sr_intercept
            sr.exp = (
                league_reg.quad_a * sr.sup**2
                + league_reg.quad_b * sr.sup
                + league_reg.quad_c
            )
        elif home_has_state and away_has_state:
            hs = xg_state[home_team]
            as_ = xg_state[away_team]
            avg_diff = (hs["avg_for"] - hs["avg_ag"]) - (as_["avg_for"] - as_["avg_ag"])
            sr.sup = league_reg.sr_slope * avg_diff + league_reg.sr_intercept
            sr.exp = (
                league_reg.quad_a * sr.sup**2
                + league_reg.quad_b * sr.sup
                + league_reg.quad_c
            )
        else:
            sr.available = False

    return sr


def _get_ppg_diff(
    home_team: str,
    away_team: str,
    latest_ppg: dict[str, list],
    team_context: Optional[dict],
) -> Optional[float]:
    if team_context is not None:
        inputs = build_match_prediction_inputs(home_team, away_team, team_context)
        if inputs["ppg_diff"] is not None:
            return inputs["ppg_diff"]

    if home_team in latest_ppg and away_team in latest_ppg:
        home_ppg = pd.to_numeric(pd.Series([latest_ppg[home_team][2]]), errors="coerce").iloc[0]
        away_ppg = pd.to_numeric(pd.Series([latest_ppg[away_team][2]]), errors="coerce").iloc[0]
        if pd.isna(home_ppg) or pd.isna(away_ppg):
            return None
        return float(home_ppg) - float(away_ppg)

    return None


# ================================================================== #
#  3.5 — team_ratings consolidation
# ================================================================== #

# Pesos atuais (Fase 3: só SR=1, resto=0. Fase 4 mudará para blend final)
MODEL_WEIGHTS = {
    "SR": 1.0,
    "Pi": 0.0,
    "PPG": 0.0,
    "Elo": 0.0,
    "Glicko": 0.0,
}


def consolidate_predictions(
    predictions: list[ModelPrediction],
    home_matches: int = 0,
    away_matches: int = 0,
    weights: Optional[dict[str, float]] = None,
    cs_ramp_rounds: int = 10,
) -> dict:
    """
    Consolida as 5 predições com pesos e confidence score (CS).

    CS = min(1.0, min(home_matches, away_matches) / cs_ramp_rounds)
    weighted_sup = Σ(weight_i × sup_i) / Σ(weight_i)  (só modelos available)
    weighted_exp = Σ(weight_i × exp_i) / Σ(weight_i)

    Returns:
        {
            'weighted_sup': float,
            'weighted_exp': float,
            'cs': float,
            'home_xG': float,
            'away_xG': float,
        }
    """
    if weights is None:
        weights = MODEL_WEIGHTS

    cs = min(1.0, min(home_matches, away_matches) / cs_ramp_rounds) if cs_ramp_rounds > 0 else 1.0

    total_weight = 0.0
    w_sup = 0.0
    w_exp = 0.0

    for p in predictions:
        if not p.available:
            continue
        w = weights.get(p.model_name, 0.0)
        if w <= 0:
            continue
        total_weight += w
        w_sup += w * p.sup
        w_exp += w * p.exp

    if total_weight > 0:
        weighted_sup = round(w_sup / total_weight, 6)
        weighted_exp = round(w_exp / total_weight, 6)
    else:
        weighted_sup = 0.0
        weighted_exp = 0.0

    home_xg = round((weighted_exp + weighted_sup) / 2, 3)
    away_xg = round(weighted_exp - home_xg, 3)

    return {
        "weighted_sup": weighted_sup,
        "weighted_exp": weighted_exp,
        "cs": round(cs, 4),
        "home_xG": home_xg,
        "away_xG": away_xg,
    }


# ================================================================== #
#  Helpers para extrair latest state dos rating DFs
# ================================================================== #

def extract_latest_pi(df_pi: pd.DataFrame) -> dict[str, list[float]]:
    """Extrai {team: [home_rating, away_rating]} do último registro."""
    latest: dict[str, list[float]] = {}
    if df_pi.empty:
        return latest
    for _, row in df_pi.iterrows():
        latest[row["home"]] = [row["post_RaH"], row["post_RaA"]]
        latest[row["away"]] = [row["post_RbH"], row["post_RbA"]]
    return latest


def extract_latest_elo(df_elo: pd.DataFrame) -> dict[str, float]:
    """Extrai {team: elo} do último registro."""
    latest: dict[str, float] = {}
    if df_elo.empty:
        return latest
    for _, row in df_elo.iterrows():
        latest[row["home"]] = row["post_elo_home"]
        latest[row["away"]] = row["post_elo_away"]
    return latest


def extract_latest_glicko(df_glicko: pd.DataFrame) -> dict[str, list[float]]:
    """Extrai {team: [rating, rd]} do último registro."""
    latest: dict[str, list[float]] = {}
    if df_glicko.empty:
        return latest
    for _, row in df_glicko.iterrows():
        latest[row["home"]] = [row["post_R_home"], row["post_RD_home"]]
        latest[row["away"]] = [row["post_R_away"], row["post_RD_away"]]
    return latest


def extract_latest_ppg(df_ppg: pd.DataFrame) -> dict[str, list]:
    """Extrai {team: [points, matches, ppg]} do último registro."""
    latest: dict[str, list] = {}
    if df_ppg.empty:
        return latest
    df_sorted = df_ppg.sort_values("timestamp", ascending=False, kind="stable")
    for _, row in df_sorted.iterrows():
        if row["home"] not in latest:
            home_ppg = pd.to_numeric(pd.Series([row["home_ppg_post"]]), errors="coerce").iloc[0]
            latest[row["home"]] = [
                row["home_pts_post"],
                row["home_matches_post"],
                None if pd.isna(home_ppg) else float(home_ppg),
            ]
        if row["away"] not in latest:
            away_ppg = pd.to_numeric(pd.Series([row["away_ppg_post"]]), errors="coerce").iloc[0]
            latest[row["away"]] = [
                row["away_pts_post"],
                row["away_matches_post"],
                None if pd.isna(away_ppg) else float(away_ppg),
            ]
    return latest
