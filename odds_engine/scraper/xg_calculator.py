"""
scraper/xg_calculator.py
========================
Replica EXATA das funções matemáticas da planilha original:
  - BivariatePoisson()
  - HomeAndUnderProbs()
  - Expectedgoals()
  - get_bookmaker_odds() — lógica de seleção de bookmaker e linha O/U

Conforme poisson_functions.gs e get_bookmaker_odds.gs.
Sem alterações nos algoritmos — apenas tradução JS → Python.
"""
from __future__ import annotations

import math
import logging
from typing import Optional

from .models import Odds1X2, OddsOU

logger = logging.getLogger(__name__)

# Ordem de prioridade de bookmakers
BOOKMAKER_PRIORITY = [
    "pinnacle",
    "bet365",
    "betano",
    "sbobet",
]


# ================================================================== #
#  Funções matemáticas (réplica fiel do GAS)
# ================================================================== #

def _factorial(n: int) -> int:
    """Réplica de Factorial(f) do GAS."""
    result = 1
    for i in range(1, n + 1):
        result *= i
    return result


def _combination(n: int, j: int) -> float:
    """Réplica de Combination(n, j) do GAS."""
    b = 1.0
    for i in range(j):
        b = b * (n - i) / (j - i)
    return b


def bivariate_poisson(x1: float, x2: float, x3: float, a: int, b: int) -> float:
    """
    Réplica exata de BivariatePoisson(x1, x2, x3, a, b) do GAS.

    x1 = lambda_home - theta
    x2 = lambda_away - theta
    x3 = theta (covariance)
    a  = home goals
    b  = away goals
    """
    sum_item = 0.0
    for i in range(min(a, b) + 1):
        sum_item += (
            _combination(a, i)
            * _combination(b, i)
            * _factorial(i)
            * ((x3 / (x1 * x2)) ** i)
        )

    biv = (
        math.exp(-x1 - x2 - x3)
        * (x1 ** a / _factorial(a))
        * (x2 ** b / _factorial(b))
        * sum_item
    )
    return biv


def home_and_under_probs(
    home_exp: float,
    away_exp: float,
    theta: float,
    goal_line: float,
) -> tuple[float, float]:
    """
    Réplica exata de HomeAndUnderProbs() do GAS.

    Returns:
        (out_home, out_under) — probabilidades normalizadas
    """
    home  = 0.0
    away  = 0.0
    under = 0.0
    over  = 0.0

    for i in range(21):      # 0..20 gols home
        for j in range(21):  # 0..20 gols away
            prob = bivariate_poisson(home_exp, away_exp, theta, i, j)

            if i > j:
                home += prob
            elif j > i:
                away += prob

            if i + j < goal_line:
                under += prob
            elif i + j > goal_line:
                over += prob

    out_home  = home / (home + away) if (home + away) > 0 else 0.5
    out_under = under / (under + over) if (under + over) > 0 else 0.5

    return out_home, out_under


def expected_goals(
    over_price:  float,
    under_price: float,
    home_price:  float,
    away_price:  float,
    line:        float,
    theta:       float = 0.0,
) -> tuple[float, float]:
    """
    Réplica EXATA de Expectedgoals() do GAS (poisson_functions.gs).

    Resolve iterativamente home_exp e away_exp a partir das odds.

    Fase 1: ajusta totalGoals até que under_prob ≈ normalisedUnder
    Fase 2: ajusta supremacy até que home_prob  ≈ normalisedHome

    Returns:
        (home_exp, away_exp)

    Raises:
        ValueError se os valores resultantes forem ≤ 0.
    """
    # Normaliza probabilidades (remove overround)
    normalised_under = (1 / under_price) / ((1 / over_price) + (1 / under_price))
    normalised_home  = (1 / home_price)  / ((1 / away_price) + (1 / home_price))

    total_goals  = line
    supremacy    = 0.0
    home_exp     = total_goals / 2 + supremacy / 2
    away_exp     = total_goals / 2 - supremacy / 2

    increment    = 0.0
    error        = 0.0
    previous_error = 1.0

    output = home_and_under_probs(home_exp, away_exp, theta, line)

    # ── Fase 1: ajusta total de gols ────────────────────────────────
    increment = 0.01 if output[1] > normalised_under else -0.01

    error = abs(output[1] - normalised_under)

    while error < previous_error:
        total_goals  += increment
        home_exp      = total_goals / 2 + supremacy / 2
        away_exp      = total_goals / 2 - supremacy / 2
        output        = home_and_under_probs(home_exp, away_exp, theta, line)
        previous_error = error
        error          = abs(output[1] - normalised_under)

    total_goals -= increment
    home_exp     = total_goals / 2 + supremacy / 2
    away_exp     = total_goals / 2 - supremacy / 2

    # ── Fase 2: ajusta supremacy ─────────────────────────────────────
    increment      = -0.01 if output[0] > normalised_home else 0.01
    error          = abs(output[0] - normalised_home)
    previous_error = 1.0

    while error < previous_error:
        supremacy    += increment
        home_exp      = total_goals / 2 + supremacy / 2
        away_exp      = total_goals / 2 - supremacy / 2
        output        = home_and_under_probs(home_exp, away_exp, theta, line)
        previous_error = error
        error          = abs(output[0] - normalised_home)

    supremacy -= increment
    home_exp   = total_goals / 2 + supremacy / 2
    away_exp   = total_goals / 2 - supremacy / 2

    if home_exp <= 0 or away_exp <= 0:
        raise ValueError(
            f"Expectedgoals retornou valores inválidos: "
            f"home={home_exp:.4f} away={away_exp:.4f} "
            f"[line={line}, over={over_price}, under={under_price}, "
            f"home_price={home_price}, away_price={away_price}]"
        )

    return home_exp, away_exp


# ================================================================== #
#  Seleção de bookmaker e linha O/U
# ================================================================== #

def _bm_priority(name: str) -> int:
    """Retorna índice de prioridade (menor = maior prioridade)."""
    lower = name.lower()
    for i, pref in enumerate(BOOKMAKER_PRIORITY):
        if pref in lower:
            return i
    return len(BOOKMAKER_PRIORITY)  # não encontrado = prioridade mínima


def select_1x2(odds_list: list[Odds1X2]) -> Optional[Odds1X2]:
    """
    Seleciona odds 1X2 por prioridade de bookmaker.
    Ordem: Betano.br → Bet365 → maior odds disponível (pela soma home+draw+away).
    """
    if not odds_list:
        return None

    # Ordena por prioridade
    by_priority = sorted(odds_list, key=lambda o: _bm_priority(o.bookmaker))
    best_priority = _bm_priority(by_priority[0].bookmaker)

    # Se top prioridade encontrado, usa
    if best_priority < len(BOOKMAKER_PRIORITY):
        return by_priority[0]

    # Fallback: maior soma de odds (mais justo / sem margem)
    return max(odds_list, key=lambda o: o.home + o.draw + o.away)


def select_ou_line(
    ou_list: list[OddsOU],
    bookmaker: Optional[str] = None,
) -> Optional[OddsOU]:
    """
    Replica exata da lógica get_bookmaker_odds.gs para seleção de linha O/U.

    Regras da planilha:
    1. Se só tem 2.5 → usa 2.5
    2. Se só tem 3.5 → usa 3.5
    3. Se tem ambas → usa a que tem MAIOR diferença abs(over - under)

    Se bookmaker especificado, filtra primeiro por ele.
    Caso contrário, usa melhor disponível por prioridade.

    Returns:
        OddsOU selecionado ou None se lista vazia.
    """
    if not ou_list:
        return None

    # Agrupa por linha
    at_25 = [o for o in ou_list if abs(o.line - 2.5) < 0.01]
    at_35 = [o for o in ou_list if abs(o.line - 3.5) < 0.01]

    def best_in_group(group: list[OddsOU]) -> Optional[OddsOU]:
        """Dentro de um grupo de linhas, escolhe pelo bookmaker prioritário."""
        if not group:
            return None
        by_priority = sorted(group, key=lambda o: _bm_priority(o.bookmaker))
        return by_priority[0]

    o25 = best_in_group(at_25)
    o35 = best_in_group(at_35)

    # Réplica EXATA da lógica get_bookmaker_odds.gs (linhas 40-65)
    if o25 is None and o35 is None:
        # Sem 2.5 nem 3.5 — usa linha mais próxima de 2.5
        if ou_list:
            by_prio = sorted(ou_list, key=lambda o: (_bm_priority(o.bookmaker), abs(o.line - 2.5)))
            return by_prio[0]
        return None

    if o25 is None and o35 is not None:
        return o35

    if o25 is not None and o35 is None:
        return o25

    # Tem ambas — usa a com MAIOR diferença abs(over - under)
    diff25 = abs(o25.over - o25.under)
    diff35 = abs(o35.over - o35.under)

    return o25 if diff25 >= diff35 else o35


# ================================================================== #
#  Interface principal
# ================================================================== #

def compute_xg(
    odds_1x2: list[Odds1X2],
    odds_ou:  list[OddsOU],
) -> tuple[Optional[float], Optional[float], Optional[Odds1X2], Optional[OddsOU]]:
    """
    Ponto de entrada: seleciona odds e calcula xG via Expectedgoals().

    Returns:
        (home_exp, away_exp, selected_1x2, selected_ou)
        Qualquer elemento pode ser None se os dados forem insuficientes.
    """
    sel_1x2 = select_1x2(odds_1x2)
    sel_ou  = select_ou_line(odds_ou)

    if sel_1x2 is None:
        logger.debug("compute_xg: sem odds 1X2 válidas")
        return None, None, None, None

    if sel_ou is None:
        logger.debug("compute_xg: sem odds O/U válidas")
        return None, None, sel_1x2, None

    try:
        h_exp, a_exp = expected_goals(
            over_price  = sel_ou.over,
            under_price = sel_ou.under,
            home_price  = sel_1x2.home,
            away_price  = sel_1x2.away,
            line        = sel_ou.line,
            theta       = 0.0,  # replica planilha: theta=0 no cálculo histórico
        )
        return round(h_exp, 3), round(a_exp, 3), sel_1x2, sel_ou

    except (ValueError, ZeroDivisionError, OverflowError) as e:
        logger.warning(
            f"compute_xg: Expectedgoals falhou "
            f"[{sel_1x2.bookmaker} {sel_ou.bookmaker} L{sel_ou.line}]: {e}"
        )
        return None, None, sel_1x2, sel_ou
