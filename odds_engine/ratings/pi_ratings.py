"""
ratings/pi_ratings.py
=====================
Replica EXATA do sistema Pi Ratings da planilha (aba pi_ratings).

Cada time possui 2 ratings: home e away.
Para cada partida em ordem cronológica, atualiza os ratings
baseado no erro entre GD previsto e GD real.

Fórmulas:
  gda_pred = if(R>0, 10^(|R|/c)-1, -(10^(|R|/c)-1))     (R = rating do time)
  GD_pred  = gda_pred(home_rating_H) - gdb_pred(away_rating_A)
  GD_real  = home_ft - away_ft
  error    = |GD_pred - GD_real|
  ψH       = if(GD_pred < GD_real, c·log₁₀(1+error), -c·log₁₀(1+error))

  Home team A:
    post_RaH = pre_RaH + ψH × λ
    post_RaA = pre_RaA + (post_RaH - pre_RaH) × γ

  Away team B (simétrico, ψ invertido):
    post_RbA = pre_RbA - ψH × λ
    post_RbH = pre_RbH + (post_RbA - pre_RbA) × γ

Parâmetros:
  λ = 0.03   (learning rate)
  γ = 0.80   (cross-pollination: home↔away)
  c = 3.0    (escala da função de potência)
  rating inicial = 0
"""
from __future__ import annotations

import math
import sqlite3

import pandas as pd


# ── Parâmetros (réplica exata da planilha) ───────────────────────────
LAMBDA = 0.03       # learning rate
GAMMA = 0.80        # cross-pollination factor
C = 3.0             # power scale
INITIAL_RATING = 0  # rating inicial para todos os times


def _gd_pred(rating: float, c: float = C) -> float:
    """
    Converte rating em goal-difference predito.
    gd = if(R>0, 10^(|R|/c)-1, -(10^(|R|/c)-1))
    """
    magnitude = 10 ** (abs(rating) / c) - 1
    return magnitude if rating > 0 else -magnitude


def compute_pi_ratings(
    conn: sqlite3.Connection,
    league_id: int,
) -> pd.DataFrame:
    """
    Calcula Pi Ratings para todas as partidas de uma liga (3 temporadas).

    Processa em ordem cronológica (ASC). Cada partida produz uma linha
    com ratings pré/pós de ambos os times.

    Args:
        conn: conexão SQLite (deve ter row_factory = sqlite3.Row)
        league_id: ID da liga

    Returns:
        DataFrame com colunas:
          timestamp, home, away, home_ft, away_ft,
          pre_RaH, pre_RaA, pre_RbH, pre_RbA,
          gda_pred, gdb_pred, GD_pred, GD_real, error, psi_H,
          post_RaH, post_RaA, post_RbH, post_RbA,
          delta_home, delta_away
    """
    rows = conn.execute("""
        SELECT m.timestamp_unix, m.home_team, m.away_team,
               m.home_ft, m.away_ft
        FROM   matches m
        JOIN   seasons s ON s.season_id = m.season_id
        WHERE  s.league_id = ?
          AND  m.home_ft IS NOT NULL
          AND  m.timestamp_unix IS NOT NULL
        ORDER  BY m.timestamp_unix ASC
    """, (league_id,)).fetchall()

    if not rows:
        return pd.DataFrame()

    # Estado por time: {team_name: [home_rating, away_rating]}
    ratings: dict[str, list[float]] = {}

    def _get(team: str) -> list[float]:
        if team not in ratings:
            ratings[team] = [INITIAL_RATING, INITIAL_RATING]  # [home, away]
        return ratings[team]

    output = []

    for r in rows:
        home = r["home_team"]
        away = r["away_team"]
        home_ft = r["home_ft"]
        away_ft = r["away_ft"]

        ra = _get(home)  # [home_rating, away_rating] do time da casa
        rb = _get(away)  # [home_rating, away_rating] do time de fora

        pre_RaH, pre_RaA = ra[0], ra[1]
        pre_RbH, pre_RbA = rb[0], rb[1]

        # ── Predição ────────────────────────────────────────────────
        gda = _gd_pred(pre_RaH)   # predicted GD do home (usa home rating)
        gdb = _gd_pred(pre_RbA)   # predicted GD do away (usa away rating)
        gd_pred = gda - gdb
        gd_real = home_ft - away_ft
        error = abs(gd_pred - gd_real)

        # ── ψH (ajuste) ────────────────────────────────────────────
        psi_magnitude = C * math.log10(1 + error)
        if gd_pred < gd_real:
            psi_h = psi_magnitude     # home fez melhor que previsto → sobe
        elif gd_pred > gd_real:
            psi_h = -psi_magnitude    # home fez pior que previsto → desce
        else:
            psi_h = 0.0              # acertou exato → sem ajuste

        # ── Update home team (A) ────────────────────────────────────
        post_RaH = pre_RaH + psi_h * LAMBDA
        post_RaA = pre_RaA + (post_RaH - pre_RaH) * GAMMA

        # ── Update away team (B) — simétrico ────────────────────────
        post_RbA = pre_RbA - psi_h * LAMBDA
        post_RbH = pre_RbH + (post_RbA - pre_RbA) * GAMMA

        # Persiste novos ratings
        ra[0], ra[1] = post_RaH, post_RaA
        rb[0], rb[1] = post_RbH, post_RbA

        output.append({
            "timestamp": r["timestamp_unix"],
            "home": home,
            "away": away,
            "home_ft": home_ft,
            "away_ft": away_ft,
            "pre_RaH": pre_RaH,
            "pre_RaA": pre_RaA,
            "pre_RbH": pre_RbH,
            "pre_RbA": pre_RbA,
            "gda_pred": gda,
            "gdb_pred": gdb,
            "GD_pred": gd_pred,
            "GD_real": gd_real,
            "error": error,
            "psi_H": psi_h,
            "post_RaH": post_RaH,
            "post_RaA": post_RaA,
            "post_RbH": post_RbH,
            "post_RbA": post_RbA,
            "delta_home": post_RaH - pre_RaH,
            "delta_away": post_RbA - pre_RbA,
        })

    return pd.DataFrame(output)


def get_latest_pi_ratings(df_pi: pd.DataFrame) -> pd.DataFrame:
    """
    Extrai o último rating de cada time a partir do DataFrame de Pi Ratings.

    Returns:
        DataFrame com colunas: Team, Home Rating, Away Rating
        Ordenado por Home Rating DESC.
    """
    if df_pi.empty:
        return pd.DataFrame()

    latest: dict[str, list[float]] = {}

    for _, row in df_pi.iterrows():
        latest[row["home"]] = [row["post_RaH"], row["post_RaA"]]
        latest[row["away"]] = [row["post_RbH"], row["post_RbA"]]

    rows = [
        {"Team": team, "Home Rating": r[0], "Away Rating": r[1]}
        for team, r in latest.items()
    ]
    result = pd.DataFrame(rows)
    return result.sort_values("Home Rating", ascending=False).reset_index(drop=True)
