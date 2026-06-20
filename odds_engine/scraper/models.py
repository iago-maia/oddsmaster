"""
scraper/models.py
=================
Dataclasses que representam os dados normalizados de partidas.
Sem I/O — apenas estruturas de dados.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class SeasonInfo:
    """Temporada de uma liga importada."""
    league_url:   str          # ex: 'football/england/premier-league'
    season_label: str          # ex: '2024/2025'
    season_year:  int          # ex: 2025 (ano final da temporada)
    results_url:  str          # URL completa de resultados
    is_current:   bool = False # True = temporada sem sufixo de ano na URL


@dataclass
class MatchRow:
    """Partida extraída da página de resultados."""
    match_id:      str           # stable source match id
    match_date:    str           # ex: '25.05.2025'
    home_team:     str
    away_team:     str
    home_ft:       Optional[int]
    away_ft:       Optional[int]
    match_path:    str           # ex: '/match/football/bournemouth-.../leicester-.../'
    timestamp_unix: Optional[int] = None  # preenchido pelo ninja dc_1
    referee:       Optional[str] = None   # preenchido pelo ninja dc_1


@dataclass
class Odds1X2:
    """Odds de resultado final (1X2)."""
    bookmaker: str
    home:      float
    draw:      float
    away:      float


@dataclass
class OddsOU:
    """Odds Over/Under para uma linha específica."""
    bookmaker: str
    line:      float   # 2.5 ou 3.5
    over:      float
    under:     float


@dataclass
class MatchOdds:
    """Todas as odds brutas de uma partida."""
    match_id:   str
    odds_1x2:   list[Odds1X2] = field(default_factory=list)
    odds_ou:    list[OddsOU]  = field(default_factory=list)


@dataclass
class MatchStats:
    """Estatísticas de jogo extraídas via ninja df_st."""
    match_id:    str
    available:   bool = False   # False = endpoint retornou vazio

    xg_home:                    Optional[float] = None
    xg_away:                    Optional[float] = None
    possession_home:            Optional[float] = None
    possession_away:            Optional[float] = None
    shots_home:                 Optional[int]   = None
    shots_away:                 Optional[int]   = None
    shots_on_target_home:       Optional[int]   = None
    shots_on_target_away:       Optional[int]   = None
    shots_off_target_home:      Optional[int]   = None
    shots_off_target_away:      Optional[int]   = None
    blocked_shots_home:         Optional[int]   = None
    blocked_shots_away:         Optional[int]   = None
    corners_home:               Optional[int]   = None
    corners_away:               Optional[int]   = None
    yellow_home:                Optional[int]   = None
    yellow_away:                Optional[int]   = None
    second_yellow_home:         Optional[int]   = None
    second_yellow_away:         Optional[int]   = None
    red_home:                   Optional[int]   = None
    red_away:                   Optional[int]   = None
    offsides_home:              Optional[int]   = None
    offsides_away:              Optional[int]   = None
    fouls_home:                 Optional[int]   = None
    fouls_away:                 Optional[int]   = None
    free_kicks_home:            Optional[int]   = None
    free_kicks_away:            Optional[int]   = None
    goal_kicks_home:            Optional[int]   = None
    goal_kicks_away:            Optional[int]   = None
    throws_home:                Optional[int]   = None
    throws_away:                Optional[int]   = None
    saves_home:                 Optional[int]   = None
    saves_away:                 Optional[int]   = None
    passes_home:                Optional[int]   = None
    passes_away:                Optional[int]   = None
    passes_pct_home:            Optional[float] = None
    passes_pct_away:            Optional[float] = None
    tackles_home:               Optional[int]   = None
    tackles_away:               Optional[int]   = None
    big_chances_home:           Optional[int]   = None
    big_chances_away:           Optional[int]   = None
    hit_woodwork_home:          Optional[int]   = None
    hit_woodwork_away:          Optional[int]   = None
    penalty_won_home:           Optional[int]   = None
    penalty_won_away:           Optional[int]   = None
    penalty_save_home:          Optional[int]   = None
    penalty_save_away:          Optional[int]   = None
    own_goals_home:             Optional[int]   = None
    own_goals_away:             Optional[int]   = None


@dataclass
class MatchFull:
    """Partida completa com odds, xG e stats — pronta para inserir no DB."""
    row:          MatchRow
    odds:         Optional[MatchOdds]   = None
    stats:        Optional[MatchStats]  = None
    home_exp:     Optional[float]       = None
    away_exp:     Optional[float]       = None
    # Odds selecionadas para salvar (após aplicar prioridade de bookmaker)
    selected_1x2: Optional[Odds1X2]    = None
    selected_ou:  Optional[OddsOU]     = None
