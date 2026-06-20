"""
db/writer.py
============
Insere dados do scraper no SQLite.

Fluxo por temporada:
  1. Garante que liga e temporada existem
  2. INSERT OR REPLACE partidas novas
  3. Após todas as partidas: recomputa colunas hist via average_expectancies
  4. UPDATE das linhas com hist calculado

Replica a lógica de average_expectancies() de season_functions.gs.
"""
from __future__ import annotations

import sqlite3
import logging
from pathlib import Path
from typing import Optional

from odds_engine.scraper.models import MatchFull, SeasonInfo

logger = logging.getLogger(__name__)


# ================================================================== #
#  Inicialização do banco
# ================================================================== #

def init_db(db_path: str) -> sqlite3.Connection:
    """
    Cria o banco e aplica o schema se necessário.
    Retorna uma conexão aberta.
    """
    schema_path = Path(__file__).parent / "schema.sql"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")

    schema_sql = schema_path.read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    conn.commit()
    return conn


# ================================================================== #
#  Liga e Temporada
# ================================================================== #

def get_or_create_league(
    conn: sqlite3.Connection,
    league_url: str,
    name: str,
    country: str,
) -> int:
    row = conn.execute(
        "SELECT league_id FROM leagues WHERE league_url = ?", (league_url,)
    ).fetchone()
    if row:
        return row["league_id"]

    conn.execute(
        "INSERT INTO leagues (league_url, name, country) VALUES (?, ?, ?)",
        (league_url, name, country),
    )
    conn.commit()
    return conn.execute(
        "SELECT league_id FROM leagues WHERE league_url = ?", (league_url,)
    ).fetchone()["league_id"]


def get_or_create_season(
    conn: sqlite3.Connection,
    league_id: int,
    season: SeasonInfo,
) -> int:
    row = conn.execute(
        "SELECT season_id FROM seasons WHERE league_id = ? AND season_year = ?",
        (league_id, season.season_year),
    ).fetchone()
    if row:
        return row["season_id"]

    conn.execute(
        """INSERT INTO seasons
           (league_id, season_label, season_year, results_url)
           VALUES (?, ?, ?, ?)""",
        (league_id, season.season_label, season.season_year, season.results_url),
    )
    conn.commit()
    return conn.execute(
        "SELECT season_id FROM seasons WHERE league_id = ? AND season_year = ?",
        (league_id, season.season_year),
    ).fetchone()["season_id"]


def get_existing_match_ids(conn: sqlite3.Connection, season_id: int) -> set[str]:
    rows = conn.execute(
        "SELECT match_id FROM matches WHERE season_id = ?", (season_id,)
    ).fetchall()
    return {r["match_id"] for r in rows}


# ================================================================== #
#  Inserção de partidas
# ================================================================== #

def insert_matches(
    conn:      sqlite3.Connection,
    season_id: int,
    league_url: str,
    matches:   list[MatchFull],
) -> dict:
    """
    Insere/substitui partidas em `matches`.
    Não preenche colunas hist — feito depois por recompute_hist().

    Returns:
        {'inserted': int, 'no_xg': int, 'no_stats': int}
    """
    inserted = 0
    no_xg    = 0
    no_stats = 0

    for full in matches:
        row  = full.row
        s1x2 = full.selected_1x2
        sou  = full.selected_ou
        st   = full.stats

        if full.home_exp is None:
            no_xg += 1

        stats_scraped = 0
        if st is not None:
            stats_scraped = 1 if st.available else 2

        if st is None or not st.available:
            no_stats += 1

        conn.execute("""
            INSERT OR REPLACE INTO matches (
                match_id, season_id, league_url, timestamp_unix, match_date,
                home_team, away_team, home_ft, away_ft, referee,
                odds_bm_1x2, odds_home, odds_draw, odds_away,
                odds_bm_ou, odds_ou_line, odds_over, odds_under,
                home_exp, away_exp,
                xg_home, xg_away, possession_home, possession_away,
                shots_home, shots_away, shots_on_target_home, shots_on_target_away,
                shots_off_target_home, shots_off_target_away,
                blocked_shots_home, blocked_shots_away,
                corners_home, corners_away,
                yellow_home, yellow_away,
                second_yellow_home, second_yellow_away,
                red_home, red_away,
                offsides_home, offsides_away,
                fouls_home, fouls_away,
                free_kicks_home, free_kicks_away,
                goal_kicks_home, goal_kicks_away,
                throws_home, throws_away,
                saves_home, saves_away,
                passes_home, passes_away,
                passes_pct_home, passes_pct_away,
                tackles_home, tackles_away,
                big_chances_home, big_chances_away,
                hit_woodwork_home, hit_woodwork_away,
                penalty_won_home, penalty_won_away,
                penalty_save_home, penalty_save_away,
                own_goals_home, own_goals_away,
                stats_scraped
            ) VALUES (
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?,?,
                ?,?,?,?,?,?,?,?,?
            )
        """, (
            row.match_id, season_id, league_url,
            row.timestamp_unix, row.match_date,
            row.home_team, row.away_team,
            row.home_ft, row.away_ft, row.referee,
            # odds 1x2
            s1x2.bookmaker if s1x2 else None,
            s1x2.home      if s1x2 else None,
            s1x2.draw      if s1x2 else None,
            s1x2.away      if s1x2 else None,
            # odds O/U
            sou.bookmaker if sou else None,
            sou.line      if sou else None,
            sou.over      if sou else None,
            sou.under     if sou else None,
            # xG
            full.home_exp, full.away_exp,
            # stats
            _sf(st, "xg_home"),            _sf(st, "xg_away"),
            _sf(st, "possession_home"),     _sf(st, "possession_away"),
            _si(st, "shots_home"),          _si(st, "shots_away"),
            _si(st, "shots_on_target_home"),_si(st, "shots_on_target_away"),
            _si(st, "shots_off_target_home"),_si(st, "shots_off_target_away"),
            _si(st, "blocked_shots_home"),  _si(st, "blocked_shots_away"),
            _si(st, "corners_home"),        _si(st, "corners_away"),
            _si(st, "yellow_home"),         _si(st, "yellow_away"),
            _si(st, "second_yellow_home"),  _si(st, "second_yellow_away"),
            _si(st, "red_home"),            _si(st, "red_away"),
            _si(st, "offsides_home"),       _si(st, "offsides_away"),
            _si(st, "fouls_home"),          _si(st, "fouls_away"),
            _si(st, "free_kicks_home"),     _si(st, "free_kicks_away"),
            _si(st, "goal_kicks_home"),     _si(st, "goal_kicks_away"),
            _si(st, "throws_home"),         _si(st, "throws_away"),
            _si(st, "saves_home"),          _si(st, "saves_away"),
            _si(st, "passes_home"),         _si(st, "passes_away"),
            _sf(st, "passes_pct_home"),     _sf(st, "passes_pct_away"),
            _si(st, "tackles_home"),        _si(st, "tackles_away"),
            _si(st, "big_chances_home"),    _si(st, "big_chances_away"),
            _si(st, "hit_woodwork_home"),   _si(st, "hit_woodwork_away"),
            _si(st, "penalty_won_home"),    _si(st, "penalty_won_away"),
            _si(st, "penalty_save_home"),   _si(st, "penalty_save_away"),
            _si(st, "own_goals_home"),      _si(st, "own_goals_away"),
            stats_scraped,
        ))
        inserted += 1

    conn.commit()
    logger.info(
        f"insert_matches: {inserted} inseridas | sem xG: {no_xg} | sem stats: {no_stats}"
    )
    return {"inserted": inserted, "no_xg": no_xg, "no_stats": no_stats}


def _sf(st, field: str) -> Optional[float]:
    """Extrai float de MatchStats com segurança."""
    if st is None:
        return None
    return getattr(st, field, None)


def _si(st, field: str) -> Optional[int]:
    """Extrai int de MatchStats com segurança."""
    v = _sf(st, field)
    return int(v) if v is not None else None


# ================================================================== #
#  average_expectancies — replica season_functions.gs
# ================================================================== #

def recompute_hist(conn: sqlite3.Connection, season_id: int) -> int:
    """
    Recomputa colunas hist para todas as partidas de uma temporada.

    Replica EXATA de average_expectancies() do GAS (season_functions.gs):

    Para cada partida i (ordenada por timestamp DESC, ou seja, mais recente primeiro):
      Olha TODAS as partidas POSTERIORES (mais antigas no tempo)
      = partidas com timestamp MENOR que a partida i.

      Conta quantas vezes home_team e away_team aparecem nessas partidas,
      e calcula médias de xG for/against.

    NOTA: A planilha ordena partidas DESC (mais recente primeiro) e
    para a partida na linha i olha as linhas i+1 em diante (mais antigas).
    Isso significa que hist = performance futura do time naquela temporada,
    usada como proxy de qualidade do adversário.

    Returns:
        Número de linhas atualizadas.
    """
    # Carrega partidas ordenadas DESC (mais recente primeiro) — igual à planilha
    rows = conn.execute("""
        SELECT match_id, timestamp_unix, home_team, away_team,
               home_ft, away_ft, home_exp, away_exp
        FROM   matches
        WHERE  season_id = ?
        ORDER  BY timestamp_unix DESC, rowid ASC
    """, (season_id,)).fetchall()

    if not rows:
        return 0

    n = len(rows)
    updated = 0

    for i in range(n):
        current = rows[i]
        team_a  = current["home_team"]
        team_b  = current["away_team"]

        # Partidas posteriores na lista = índices i+1 .. n-1
        # (mais antigas no tempo, pois ordenado DESC)
        future = rows[i + 1:]

        # ── Conta aparições e soma xG ────────────────────────────────
        count_a = 0; count_odds_a = 0
        exp_for_a = 0.0; exp_ag_a = 0.0

        count_b = 0; count_odds_b = 0
        exp_for_b = 0.0; exp_ag_b = 0.0

        for f in future:
            f_home = f["home_team"]
            f_away = f["away_team"]
            f_h_exp = f["home_exp"]
            f_a_exp = f["away_exp"]

            # Team A aparece nesta partida?
            if team_a == f_home or team_a == f_away:
                count_a += 1
                if f_h_exp is not None and f_a_exp is not None:
                    count_odds_a += 1
                    if team_a == f_home:
                        exp_for_a += f_h_exp
                        exp_ag_a  += f_a_exp
                    else:
                        exp_for_a += f_a_exp
                        exp_ag_a  += f_h_exp

            # Team B aparece nesta partida?
            if team_b == f_home or team_b == f_away:
                count_b += 1
                if f_h_exp is not None and f_a_exp is not None:
                    count_odds_b += 1
                    if team_b == f_home:
                        exp_for_b += f_h_exp
                        exp_ag_b  += f_a_exp
                    else:
                        exp_for_b += f_a_exp
                        exp_ag_b  += f_h_exp

        # ── Calcula médias ───────────────────────────────────────────
        avg_for_a  = round(exp_for_a / count_odds_a, 3) if count_odds_a > 0 else None
        avg_ag_a   = round(exp_ag_a  / count_odds_a, 3) if count_odds_a > 0 else None
        avg_for_b  = round(exp_for_b / count_odds_b, 3) if count_odds_b > 0 else None
        avg_ag_b   = round(exp_ag_b  / count_odds_b, 3) if count_odds_b > 0 else None

        # avg_diff = (for_A - ag_A) - (for_B - ag_B)
        avg_diff: Optional[float] = None
        if avg_for_a is not None and avg_ag_a is not None and \
           avg_for_b is not None and avg_ag_b is not None:
            avg_diff = round(
                (avg_for_a - avg_ag_a) - (avg_for_b - avg_ag_b), 3
            )

        # ── UPDATE ───────────────────────────────────────────────────
        conn.execute("""
            UPDATE matches SET
                home_matches_hist     = ?,
                home_odds_count_hist  = ?,
                home_avg_exp_for_hist = ?,
                home_avg_exp_ag_hist  = ?,
                away_matches_hist     = ?,
                away_odds_count_hist  = ?,
                away_avg_exp_for_hist = ?,
                away_avg_exp_ag_hist  = ?,
                avg_diff_hist         = ?
            WHERE match_id = ?
        """, (
            count_a, count_odds_a, avg_for_a, avg_ag_a,
            count_b, count_odds_b, avg_for_b, avg_ag_b,
            avg_diff,
            current["match_id"],
        ))
        updated += 1

    conn.commit()
    logger.info(f"recompute_hist: {updated} linhas atualizadas para season_id={season_id}")
    return updated


# ================================================================== #
#  Pipeline principal
# ================================================================== #

def ingest_season(
    db_path:    str,
    league_url: str,
    league_name: str,
    country:    str,
    season:     SeasonInfo,
    matches:    list[MatchFull],
    mode:       str = "update",   # "update" | "full"
) -> dict:
    """
    Ingesta completa de uma temporada no DB.

    mode="update":  só insere partidas novas
    mode="full":    apaga e reinserere tudo

    Returns:
        Estatísticas {'inserted', 'no_xg', 'no_stats', 'hist_updated'}
    """
    conn = init_db(db_path)
    try:
        league_id = get_or_create_league(conn, league_url, league_name, country)
        season_id = get_or_create_season(conn, league_id, season)

        if mode == "full":
            deleted = conn.execute(
                "DELETE FROM matches WHERE season_id = ?", (season_id,)
            ).rowcount
            conn.commit()
            logger.info(f"Modo full: {deleted} partidas removidas para season_id={season_id}")

        stats = insert_matches(conn, season_id, league_url, matches)

        # Recomputa hist para toda a temporada
        hist_updated = recompute_hist(conn, season_id)
        stats["hist_updated"] = hist_updated
        stats["season_id"]    = season_id
        stats["league_id"]    = league_id

        # Atualiza contagem e data de scraping
        conn.execute("""
            UPDATE seasons SET
                match_count = (SELECT COUNT(*) FROM matches WHERE season_id = ?),
                scraped_at  = datetime('now','utc')
            WHERE season_id = ?
        """, (season_id, season_id))
        conn.commit()

        return stats
    finally:
        conn.close()


def get_existing_ids_by_season(
    db_path:    str,
    league_url: str,
) -> dict[int, set[str]]:
    """
    Retorna {season_year: set_of_match_ids} para evitar re-scraping.
    """
    conn = init_db(db_path)
    try:
        rows = conn.execute("""
            SELECT s.season_year, m.match_id
            FROM   matches m
            JOIN   seasons s ON s.season_id = m.season_id
            JOIN   leagues l ON l.league_id = s.league_id
            WHERE  l.league_url = ?
        """, (league_url,)).fetchall()

        result: dict[int, set[str]] = {}
        for r in rows:
            year = r["season_year"]
            if year not in result:
                result[year] = set()
            result[year].add(r["match_id"])
        return result
    finally:
        conn.close()
