-- ============================================================
-- odds_compiler v2 — Schema SQLite
-- ============================================================
-- Filosofia: guarda apenas dados brutos das partidas.
-- Ratings, regressões e predições são calculados em memória
-- pela pipeline Python ao selecionar uma liga no Streamlit.
-- ============================================================

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ------------------------------------------------------------
-- leagues: registo de ligas scraped
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS leagues (
    league_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    league_url      TEXT    NOT NULL UNIQUE,   -- ex: 'football/england/premier-league'
    name            TEXT    NOT NULL,          -- ex: 'Premier League'
    country         TEXT    NOT NULL,          -- ex: 'England'
    created_at      TEXT    NOT NULL DEFAULT (datetime('now','utc'))
);

-- ------------------------------------------------------------
-- seasons: temporadas por liga
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS seasons (
    season_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    league_id       INTEGER NOT NULL REFERENCES leagues(league_id),
    season_label    TEXT    NOT NULL,   -- ex: '2024/2025'
    season_year     INTEGER NOT NULL,   -- ex: 2025 (ano de início ou final)
    results_url     TEXT    NOT NULL,   -- URL completa de resultados
    scraped_at      TEXT,               -- última vez que foi scraped
    match_count     INTEGER DEFAULT 0,
    UNIQUE(league_id, season_year)
);

-- ------------------------------------------------------------
-- matches: partidas históricas — núcleo do sistema
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matches (
    -- Identificação
    match_id        TEXT    PRIMARY KEY,   -- stable source match id
    season_id       INTEGER NOT NULL REFERENCES seasons(season_id),
    league_url      TEXT    NOT NULL,
    timestamp_unix  INTEGER NOT NULL,
    match_date      TEXT    NOT NULL,      -- ex: '25.05.2025'

    -- Times e placar
    home_team       TEXT    NOT NULL,
    away_team       TEXT    NOT NULL,
    home_ft         INTEGER,
    away_ft         INTEGER,

    -- Árbitro (da API ninja dc_1)
    referee         TEXT,

    -- Odds brutas salvas (bookmaker usado + valores)
    -- 1X2: bookmaker escolhido por prioridade (Betano > Bet365 > maior)
    odds_bm_1x2     TEXT,
    odds_home       REAL,
    odds_draw       REAL,
    odds_away       REAL,

    -- O/U: linha escolhida (2.5 ou 3.5 conforme planilha)
    odds_bm_ou      TEXT,
    odds_ou_line    REAL,
    odds_over       REAL,
    odds_under      REAL,

    -- xG calculado via Expectedgoals() (replica planilha)
    home_exp        REAL,
    away_exp        REAL,

    -- Colunas hist (average_expectancies — preenchidas após insert)
    -- home: partidas ANTERIORES a este jogo para o home team
    home_matches_hist       INTEGER,
    home_odds_count_hist    INTEGER,
    home_avg_exp_for_hist   REAL,
    home_avg_exp_ag_hist    REAL,

    -- away: partidas ANTERIORES a este jogo para o away team
    away_matches_hist       INTEGER,
    away_odds_count_hist    INTEGER,
    away_avg_exp_for_hist   REAL,
    away_avg_exp_ag_hist    REAL,

    -- avg_diff (diferença de performance entre os dois times)
    avg_diff_hist           REAL,

    -- Stats de jogo (ninja df_st — NULL se não disponível)
    -- Notas: apenas cs (temporada atual) e csm1 (anterior) terão stats
    xg_home             REAL,
    xg_away             REAL,
    possession_home     REAL,
    possession_away     REAL,
    shots_home          INTEGER,
    shots_away          INTEGER,
    shots_on_target_home    INTEGER,
    shots_on_target_away    INTEGER,
    shots_off_target_home   INTEGER,
    shots_off_target_away   INTEGER,
    blocked_shots_home      INTEGER,
    blocked_shots_away      INTEGER,
    corners_home            INTEGER,
    corners_away            INTEGER,
    yellow_home             INTEGER,
    yellow_away             INTEGER,
    second_yellow_home      INTEGER,
    second_yellow_away      INTEGER,
    red_home                INTEGER,
    red_away                INTEGER,
    offsides_home           INTEGER,
    offsides_away           INTEGER,
    fouls_home              INTEGER,
    fouls_away              INTEGER,
    free_kicks_home         INTEGER,
    free_kicks_away         INTEGER,
    goal_kicks_home         INTEGER,
    goal_kicks_away         INTEGER,
    throws_home             INTEGER,
    throws_away             INTEGER,
    saves_home              INTEGER,
    saves_away              INTEGER,
    passes_home             INTEGER,
    passes_away             INTEGER,
    passes_pct_home         REAL,
    passes_pct_away         REAL,
    tackles_home            INTEGER,
    tackles_away            INTEGER,
    big_chances_home        INTEGER,
    big_chances_away        INTEGER,
    hit_woodwork_home       INTEGER,
    hit_woodwork_away       INTEGER,
    penalty_won_home        INTEGER,
    penalty_won_away        INTEGER,
    penalty_save_home       INTEGER,
    penalty_save_away       INTEGER,
    own_goals_home          INTEGER,
    own_goals_away          INTEGER,

    -- Metadata
    scraped_at      TEXT    NOT NULL DEFAULT (datetime('now','utc')),
    stats_scraped   INTEGER DEFAULT 0   -- 0=não, 1=sim, 2=não disponível
);

-- Índices para performance nas queries da pipeline
CREATE INDEX IF NOT EXISTS idx_matches_season   ON matches(season_id);
CREATE INDEX IF NOT EXISTS idx_matches_league   ON matches(league_url);
CREATE INDEX IF NOT EXISTS idx_matches_ts       ON matches(timestamp_unix);
CREATE INDEX IF NOT EXISTS idx_matches_teams    ON matches(home_team, away_team);
