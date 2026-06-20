"""
ratings/poisson_grid.py
=======================
Workbook-faithful replica of the poisson_grid sheet.
"""
from __future__ import annotations

import math
from typing import Any

import pandas as pd


MAX_GOALS = 20
OU_LINES = (0.5, 1.5, 2.5, 3.5, 4.5, 5.5)
DEFAULT_MARGIN = 105.0


def build_poisson_grid(
    home_xg: float,
    away_xg: float,
    handicap_lines: list[float] | None = None,
    margin: float = DEFAULT_MARGIN,
    max_goals: int = MAX_GOALS,
) -> dict[str, Any]:
    theta = min(home_xg, away_xg) * 0.15
    lambda_home = home_xg - theta
    lambda_away = away_xg - theta

    grid_records: list[dict[str, float]] = []
    matrix_values: list[list[float]] = []
    for home_goals in range(max_goals + 1):
        row_values = []
        for away_goals in range(max_goals + 1):
            probability = bivariate_poisson(
                lambda_home,
                lambda_away,
                theta,
                home_goals,
                away_goals,
            )
            row_values.append(probability)
            grid_records.append(
                {
                    "home_goals": home_goals,
                    "away_goals": away_goals,
                    "probability": probability,
                }
            )
        matrix_values.append(row_values)

    matrix = pd.DataFrame(
        matrix_values,
        index=list(range(max_goals + 1)),
        columns=list(range(max_goals + 1)),
    )
    flat_grid = pd.DataFrame(grid_records)

    probabilities = _derive_probabilities(matrix)

    if handicap_lines is None:
        handicap_lines = build_default_handicap_lines(home_xg - away_xg)

    over_under = _derive_over_under(matrix, OU_LINES)
    handicap = _derive_handicap(matrix, handicap_lines)

    fair_odds = {
        "one_x_two": {
            "home": _fair_odd(probabilities["home_win"]),
            "draw": _fair_odd(probabilities["draw"]),
            "away": _fair_odd(probabilities["away_win"]),
        },
        "gg_ng": {
            "gg": _fair_odd(probabilities["gg"]),
            "ng": _fair_odd(probabilities["ng"]),
        },
        "over_under": [
            {
                "line": row["line"],
                "over": _fair_odd(row["over"]),
                "under": _fair_odd(row["under"]),
            }
            for row in over_under
        ],
        "handicap": [
            {
                "line": row["line"],
                "home": _fair_odd(row["home"]),
                "away": _fair_odd(row["away"]),
            }
            for row in handicap
        ],
    }

    margin_odds = {
        "margin": margin,
        "one_x_two": {
            "home": _margin_odd(fair_odds["one_x_two"]["home"], margin),
            "draw": _margin_odd(fair_odds["one_x_two"]["draw"], margin),
            "away": _margin_odd(fair_odds["one_x_two"]["away"], margin),
        },
        "gg_ng": {
            "gg": _margin_odd(fair_odds["gg_ng"]["gg"], margin),
            "ng": _margin_odd(fair_odds["gg_ng"]["ng"], margin),
        },
        "over_under": [
            {
                "line": row["line"],
                "over": _margin_odd(row["over"], margin),
                "under": _margin_odd(row["under"], margin),
            }
            for row in fair_odds["over_under"]
        ],
        "handicap": [
            {
                "line": row["line"],
                "home": _margin_odd(row["home"], margin),
                "away": _margin_odd(row["away"], margin),
            }
            for row in fair_odds["handicap"]
        ],
    }

    return {
        "theta": theta,
        "lambda_home": lambda_home,
        "lambda_away": lambda_away,
        "matrix": matrix,
        "flat_grid": flat_grid,
        "probabilities": probabilities,
        "over_under": over_under,
        "handicap": handicap,
        "fair_odds": fair_odds,
        "margin_odds": margin_odds,
    }


def build_default_handicap_lines(supremacy: float) -> list[float]:
    """Gera 21 linhas de handicap centradas em ``-supremacy``.

    Inclui inteiras (.0), meias (.5) e quartos (.25 / .75) — passo de 0.25,
    range total de 5.0.
    """
    center_line = round(-float(supremacy) * 4.0) / 4.0
    first_line = center_line - 2.5
    return [round(first_line + 0.25 * offset, 2) for offset in range(21)]


def bivariate_poisson(x1: float, x2: float, x3: float, a: int, b: int) -> float:
    sum_item = 0.0
    for index in range(min(a, b) + 1):
        sum_item += (
            _combination(a, index)
            * _combination(b, index)
            * _factorial(index)
            * ((x3 / (x1 * x2)) ** index)
        )

    return (
        math.exp(-x1 - x2 - x3)
        * (x1**a / _factorial(a))
        * (x2**b / _factorial(b))
        * sum_item
    )


def _factorial(value: int) -> int:
    result = 1
    for number in range(1, value + 1):
        result *= number
    return result


def _combination(n_value: int, j_value: int) -> float:
    result = 1.0
    for index in range(j_value):
        result = result * (n_value - index) / (j_value - index)
    return result


def _derive_probabilities(matrix: pd.DataFrame) -> dict[str, float]:
    home_win = 0.0
    draw = 0.0
    away_win = 0.0

    max_goals = len(matrix.index) - 1
    for home_goals in range(max_goals + 1):
        for away_goals in range(max_goals + 1):
            probability = float(matrix.iat[home_goals, away_goals])
            if home_goals > away_goals:
                home_win += probability
            elif home_goals == away_goals:
                draw += probability
            else:
                away_win += probability

    ng = float(matrix.iloc[0, :].sum() + matrix.iloc[1:, 0].sum())
    gg = 1.0 - ng

    return {
        "home_win": home_win,
        "draw": draw,
        "away_win": away_win,
        "gg": gg,
        "ng": ng,
    }


def _derive_over_under(matrix: pd.DataFrame, lines: tuple[float, ...]) -> list[dict[str, float]]:
    rows = []
    max_goals = len(matrix.index) - 1
    for line in lines:
        under = 0.0
        for home_goals in range(max_goals + 1):
            for away_goals in range(max_goals + 1):
                if home_goals + away_goals < line:
                    under += float(matrix.iat[home_goals, away_goals])
        rows.append(
            {
                "line": line,
                "over": 1.0 - under,
                "under": under,
            }
        )
    return rows


def _is_quarter_line(line: float) -> bool:
    """True para linhas em quartos (.25 ou .75)."""
    return int(round(float(line) * 4.0)) % 2 != 0


def _raw_handicap_outcomes(matrix: pd.DataFrame, line: float) -> dict[str, float]:
    """Soma as probabilidades de cobertura home/away/push para uma linha .0 ou .5."""
    home = 0.0
    away = 0.0
    push = 0.0
    max_goals = len(matrix.index) - 1
    for home_goals in range(max_goals + 1):
        for away_goals in range(max_goals + 1):
            margin = home_goals - away_goals + line
            probability = float(matrix.iat[home_goals, away_goals])
            if margin > 0:
                home += probability
            elif margin < 0:
                away += probability
            else:
                push += probability
    return {"home_raw": home, "away_raw": away, "push": push}


def _quarter_handicap_row(matrix: pd.DataFrame, line: float) -> dict[str, float | None]:
    """Calcula handicap em linha quarter (.25 ou .75).

    Metade da aposta vai em cada linha adjacente (uma .0 e outra .5). A linha
    inteira pode produzir push (devolução parcial); a meia, não. A fair prob
    fica ``cover_total / (2 - push_total)``.
    """
    low_line = round((float(line) - 0.25) * 2.0) / 2.0
    high_line = round((float(line) + 0.25) * 2.0) / 2.0
    low = _raw_handicap_outcomes(matrix, low_line)
    high = _raw_handicap_outcomes(matrix, high_line)

    home_cover = low["home_raw"] + high["home_raw"]
    away_cover = low["away_raw"] + high["away_raw"]
    push_total = low["push"] + high["push"]  # apenas a inteira contribui

    denom = 2.0 - push_total
    home_prob = (home_cover / denom) if denom > 0 and home_cover > 0 else None
    away_prob = (away_cover / denom) if denom > 0 and away_cover > 0 else None

    return {
        "line": line,
        "home": home_prob,
        "away": away_prob,
        "push": push_total / 2.0,
    }


def _derive_handicap(matrix: pd.DataFrame, lines: list[float]) -> list[dict[str, float]]:
    rows = []
    for line in lines:
        if _is_quarter_line(line):
            rows.append(_quarter_handicap_row(matrix, line))
            continue

        raw = _raw_handicap_outcomes(matrix, line)
        active = raw["home_raw"] + raw["away_raw"]
        if active > 0:
            home_probability = raw["home_raw"] / active
            away_probability = raw["away_raw"] / active
        else:
            home_probability = None
            away_probability = None
        rows.append(
            {
                "line": line,
                "home": home_probability,
                "away": away_probability,
                "push": raw["push"],
            }
        )
    return rows


def _fair_odd(probability: float | None) -> float | None:
    if probability is None or probability <= 0:
        return None
    return round(1.0 / probability, 2)


def _margin_odd(fair_odd: float | None, margin: float) -> float | None:
    if fair_odd is None:
        return None
    return round((100.0 / margin) * fair_odd, 2)
