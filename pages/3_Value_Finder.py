"""
Value Finder: varre todos os jogos do CSV de fixtures e lista entradas de valor.

Para cada jogo da rodada, calcula odd justa do modelo e compara com a odd de
mercado (Bet365 / menor margem) coletada pelo scraper_fixtures. Suporta os
mercados 1X2, Over/Under 2.5 e Handicap Asiatico. Linhas com EV positivo
acima do threshold sao destacadas.

Todas as atualizacoes (DB e fixtures) podem ser disparadas pela sidebar.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from odds_engine.betexplorer_importer import (  # noqa: E402
    CSV_DIR,
    DB_PATH,
    FIXTURES_SUFFIX,
    import_all,
)
from odds_engine.pricing import (  # noqa: E402
    DEFAULT_H2H_WEIGHT,
    DEFAULT_MARGIN,
    DEFAULT_SR_WEIGHT,
    LeagueState,
    ev_pct,
    load_league_state,
    price_match,
)
from scraper_fixtures import (  # noqa: E402
    list_configured_leagues,
    resolve_target_from_config,
    run_scrape,
    scrape_all_leagues,
)


CONFIG_PATH = ROOT / "leagues_config.json"


st.set_page_config(page_title="Value Finder", layout="wide")
st.title("Value Finder — Jogos com EV positivo")
st.caption(
    "Varre todos os jogos no CSV de fixtures da liga selecionada e lista as "
    "selecoes com EV positivo em 1X2, Over/Under 2.5 e Handicap Asiatico."
)


# ============================================================== #
#  Cached loaders
# ============================================================== #

@st.cache_data(ttl=60)
def cached_leagues(db_path: str) -> pd.DataFrame:
    if not Path(db_path).exists():
        return pd.DataFrame(columns=["league_id", "league_url", "name", "country", "total_matches"])
    conn = sqlite3.connect(db_path)
    try:
        return pd.read_sql(
            """
            SELECT l.league_id, l.league_url, l.name, l.country,
                   COUNT(m.match_id) AS total_matches
            FROM leagues l
            LEFT JOIN seasons s ON s.league_id = l.league_id
            LEFT JOIN matches m ON m.season_id = s.season_id
            GROUP BY l.league_id
            ORDER BY l.country, l.name
            """,
            conn,
        )
    finally:
        conn.close()


@st.cache_resource(ttl=300)
def cached_state(db_path: str, league_id: int) -> LeagueState:
    return load_league_state(db_path, league_id)


def _league_slug_from_url(league_url: str) -> tuple[str, str] | None:
    parts = [p for p in league_url.split("/") if p]
    if len(parts) >= 3 and parts[0] == "betexplorer":
        return parts[1], parts[2]
    return None


def find_fixtures_csv(league_url: str, csv_dir: Path = CSV_DIR) -> Path | None:
    slug = _league_slug_from_url(league_url)
    if slug is None:
        return None
    country_slug, league_slug = slug
    prefix = f"betexplorer_{country_slug}_{league_slug}_"
    candidates = sorted(csv_dir.glob(f"{prefix}*{FIXTURES_SUFFIX}"))
    if not candidates:
        return None
    return candidates[-1]


def load_fixtures(path: Path) -> pd.DataFrame:
    import time

    df = pd.read_csv(path, dtype=str).fillna("")
    if df.empty:
        return df
    numeric_cols = [
        "timestamp",
        "home_odd", "draw_odd", "away_odd",
        "over_25_odd", "under_25_odd",
        "ah_line", "home_ah_odd", "away_ah_odd",
        "bookmakers_count_1x2", "bookmakers_count_ou", "bookmakers_count_ah",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # Hide fixtures whose kickoff already passed (CSV may be stale).
    now_ts = int(time.time())
    if "timestamp" in df.columns:
        df = df[df["timestamp"].fillna(0) > now_ts]

    if "match_date" in df.columns:
        df = df.sort_values(["match_date", "home_team"]).reset_index(drop=True)
    return df


def _ou_25(poisson: dict) -> dict[str, float | None]:
    for row in poisson["fair_odds"]["over_under"]:
        if abs(float(row["line"]) - 2.5) < 0.001:
            return {"over": row["over"], "under": row["under"]}
    return {"over": None, "under": None}


def _handicap_at(poisson: dict, target_line: float | None) -> dict[str, float | None]:
    if target_line is None or pd.isna(target_line):
        return {"home": None, "away": None}
    for row in poisson["fair_odds"]["handicap"]:
        if abs(float(row["line"]) - float(target_line)) < 0.01:
            return {"home": row["home"], "away": row["away"]}
    return {"home": None, "away": None}


def _scrape_single_league(
    country: str,
    league: str,
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> None:
    try:
        fixtures_url, season = resolve_target_from_config(country, league, CONFIG_PATH)
    except (ValueError, FileNotFoundError) as exc:
        st.error(f"Falha ao resolver URL: {exc}")
        return
    progress = st.progress(0.0, text="Iniciando scraper...")

    def _cb(i: int, total: int, label: str) -> None:
        progress.progress(i / max(total, 1), text=f"{i}/{total} — {label}")

    try:
        path = run_scrape(
            country=country,
            league=league,
            fixtures_url=fixtures_url,
            season=season,
            output_dir=CSV_DIR,
            cache_dir=CSV_DIR.parent / "raw_html",
            use_cache=True,
            sleep=1.0,
            progress_callback=_cb,
            min_bookmakers_1x2=min_bookmakers_1x2,
            stop_after_no_odds=stop_after_no_odds,
        )
    except Exception as exc:  # noqa: BLE001
        progress.empty()
        st.error(f"Falha: {exc}")
        return
    progress.empty()
    st.success(f"Fixtures atualizadas: `{path.name}`")
    st.cache_data.clear()


def _scrape_all_leagues_action(
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> None:
    targets = list_configured_leagues(CONFIG_PATH)
    if not targets:
        st.error("Nenhuma liga configurada em leagues_config.json.")
        return
    league_bar = st.progress(0.0, text="...")
    match_bar = st.progress(0.0, text="...")

    def _league_cb(i: int, total: int, label: str) -> None:
        league_bar.progress(i / max(total, 1), text=f"Liga {i}/{total}: {label}")

    def _match_cb(i: int, total: int, label: str) -> None:
        match_bar.progress(i / max(total, 1), text=f"  {i}/{total} — {label}")

    results = scrape_all_leagues(
        config_path=CONFIG_PATH,
        output_dir=CSV_DIR,
        cache_dir=CSV_DIR.parent / "raw_html",
        use_cache=True,
        sleep=1.0,
        league_callback=_league_cb,
        match_callback=_match_cb,
        min_bookmakers_1x2=min_bookmakers_1x2,
        stop_after_no_odds=stop_after_no_odds,
    )
    league_bar.empty()
    match_bar.empty()
    ok = sum(1 for r in results if r["status"] == "ok")
    st.success(f"{ok}/{len(targets)} ligas coletadas.")
    for r in results:
        if r["status"] == "ok":
            st.caption(f"  ✅ {r['league']}")
        else:
            st.caption(f"  ❌ {r['league']}: {r.get('error', '?')}")
    st.cache_data.clear()


# ============================================================== #
#  UI - sidebar
# ============================================================== #

with st.sidebar:
    st.subheader("Filtro de liquidez")
    min_books_1x2 = st.number_input(
        "Min bookies 1X2",
        min_value=0,
        value=10,
        step=1,
        help=(
            "Aplica em DOIS lugares: exibicao (esconde jogos com menos bookies) "
            "e coleta (durante 'Atualizar fixtures' pula esses jogos para acelerar)."
        ),
    )
    min_books_ah = st.number_input(
        "Min bookies AH",
        min_value=0,
        value=0,
        step=1,
        help="Filtro adicional pelo mercado de Handicap Asiatico (apenas exibicao).",
    )

    st.subheader("Banco de dados")
    if st.button("Rebuild DB (ingerir CSVs historicos)"):
        with st.spinner("Importando CSVs historicos..."):
            summaries = import_all(mode="full")
        st.success(f"{len(summaries)} CSV(s) ingerido(s).")
        st.cache_data.clear()
        st.cache_resource.clear()
        st.rerun()

    st.subheader("Fixtures (rodada atual)")
    stop_after_no_odds = st.number_input(
        "Parar apos N jogos sem odds",
        min_value=0,
        value=3,
        step=1,
        help=(
            "BetExplorer lista jogos em ordem cronologica. Apos N jogos consecutivos "
            "sem odds 1X2, encerra a varredura. 0 = desligado."
        ),
    )
    st.caption(
        f"Pula <{int(min_books_1x2)} bookies em 1X2; encerra apos {int(stop_after_no_odds)} no_odds seguidos."
    )
    if st.button("Atualizar fixtures de TODAS as ligas"):
        _scrape_all_leagues_action(
            min_bookmakers_1x2=int(min_books_1x2),
            stop_after_no_odds=int(stop_after_no_odds),
        )
        st.rerun()

    st.subheader("Parametros do modelo")
    sr_weight = st.slider("Peso SR", 0.0, 1.0, DEFAULT_SR_WEIGHT, 0.025)
    h2h_weight = st.slider("Peso H2H", 0.0, 1.0, DEFAULT_H2H_WEIGHT, 0.05)

    st.subheader("Destaque de valor")
    ev_highlight = st.number_input(
        "EV para destacar em verde (%)",
        value=2.0,
        step=0.5,
        format="%.1f",
        help="Linhas com EV acima desse valor sao destacadas. A tabela mostra todas as comparacoes, mesmo com EV negativo.",
    )
    markets = st.multiselect(
        "Mercados a exibir",
        ["1X2 Home", "1X2 Draw", "1X2 Away", "Over 2.5", "Under 2.5", "AH Home", "AH Away"],
        default=["1X2 Home", "1X2 Draw", "1X2 Away", "Over 2.5", "Under 2.5", "AH Home", "AH Away"],
    )


# ============================================================== #
#  UI - main
# ============================================================== #

leagues_df = cached_leagues(str(DB_PATH))
if leagues_df.empty:
    st.warning("Banco vazio. Use 'Rebuild DB' na sidebar primeiro.")
    st.stop()

leagues_df["label"] = leagues_df["country"] + " - " + leagues_df["name"]
league_label = st.selectbox(
    "Liga",
    leagues_df["label"].tolist(),
    key="value_league",
)
selected = leagues_df.loc[leagues_df["label"] == league_label].iloc[0]
league_id = int(selected["league_id"])
league_url = str(selected["league_url"])
country = str(selected["country"])
league_name = str(selected["name"])

col_a, col_b = st.columns([1, 4])
with col_a:
    if st.button("Atualizar fixtures desta liga", type="primary"):
        _scrape_single_league(
            country, league_name,
            min_bookmakers_1x2=int(min_books_1x2),
            stop_after_no_odds=int(stop_after_no_odds),
        )
        st.rerun()
with col_b:
    slug = _league_slug_from_url(league_url) or ("?", "?")
    st.caption(
        f"`csvs/betexplorer_{slug[0]}_{slug[1]}_<season>{FIXTURES_SUFFIX}` "
        f"— pula <{int(min_books_1x2)} bookies em 1X2 e encerra apos {int(stop_after_no_odds)} jogos sem odds."
    )

fixtures_path = find_fixtures_csv(league_url)
if fixtures_path is None or not fixtures_path.exists():
    st.warning(
        f"Nenhum CSV de fixtures encontrado em `{CSV_DIR}`. "
        "Clique em 'Atualizar fixtures desta liga' acima."
    )
    st.stop()

fixtures_df = load_fixtures(fixtures_path)
if fixtures_df.empty:
    st.warning("CSV de fixtures esta vazio.")
    st.stop()

st.caption(f"Fixtures: `{fixtures_path.name}` — {len(fixtures_df)} jogos totais")

# Liquidity filter
liquid_df = fixtures_df
removed = 0
if "bookmakers_count_1x2" in liquid_df.columns and min_books_1x2 > 0:
    mask = pd.to_numeric(liquid_df["bookmakers_count_1x2"], errors="coerce").fillna(0) >= min_books_1x2
    removed += int((~mask).sum())
    liquid_df = liquid_df[mask]
if "bookmakers_count_ah" in liquid_df.columns and min_books_ah > 0:
    mask = pd.to_numeric(liquid_df["bookmakers_count_ah"], errors="coerce").fillna(0) >= min_books_ah
    removed += int((~mask).sum())
    liquid_df = liquid_df[mask]
liquid_df = liquid_df.reset_index(drop=True)
if min_books_1x2 > 0 or min_books_ah > 0:
    st.caption(
        f"Filtro de liquidez: {len(liquid_df)} jogo(s) com >={min_books_1x2} bookies em 1X2"
        + (f" e >={min_books_ah} em AH" if min_books_ah > 0 else "")
        + f" ({removed} removidos)."
    )
if liquid_df.empty:
    st.warning("Nenhum jogo passou no filtro de liquidez. Reduza o threshold na sidebar.")
    st.stop()

# Date filter
date_options = ["Todas as datas"] + sorted({d for d in liquid_df["match_date"].astype(str) if d})
selected_date = st.selectbox("Dia", date_options, key="value_date")
if selected_date != "Todas as datas":
    scan_df = liquid_df[liquid_df["match_date"].astype(str) == selected_date].reset_index(drop=True)
else:
    scan_df = liquid_df
st.caption(f"{len(scan_df)} jogo(s) a varrer")

if scan_df.empty:
    st.info("Nenhum jogo nesta data.")
    st.stop()

if not st.button("Calcular odds para todos os jogos selecionados", type="primary"):
    st.info("Clique acima para rodar a varredura. Pode levar alguns segundos por jogo.")
    st.stop()

with st.spinner("Carregando ratings da liga..."):
    state = cached_state(str(DB_PATH), league_id)

picks: list[dict] = []
errors: list[dict] = []
progress = st.progress(0.0, text="Precificando jogos...")
total = len(scan_df)

for idx, row in scan_df.iterrows():
    home = str(row["home_team"])
    away = str(row["away_team"])
    progress.progress((idx + 1) / total, text=f"{idx + 1}/{total} — {home} x {away}")

    market_ah_line = row.get("ah_line")
    extra_lines = []
    if market_ah_line is not None and not pd.isna(market_ah_line):
        extra_lines.append(float(market_ah_line))

    try:
        result = price_match(
            str(DB_PATH),
            state,
            home,
            away,
            sr_weight=float(sr_weight),
            h2h_weight=float(h2h_weight),
            margin=DEFAULT_MARGIN,
            extra_handicap_lines=extra_lines,
        )
    except Exception as exc:  # noqa: BLE001
        errors.append({"jogo": f"{home} x {away}", "erro": str(exc)})
        continue

    poisson = result["poisson"]
    fair_1x2 = poisson["fair_odds"]["one_x_two"]
    ou25 = _ou_25(poisson)
    fair_ah = _handicap_at(poisson, market_ah_line)
    final = result["main"]["final"]

    bm_1x2 = (row.get("bookmaker_1x2") or "")
    bm_ou = (row.get("bookmaker_over_under_25") or "")
    bm_ah = (row.get("bookmaker_ah") or "")

    candidates = [
        ("1X2 Home", row.get("home_odd"), fair_1x2["home"], None, bm_1x2, "1x2"),
        ("1X2 Draw", row.get("draw_odd"), fair_1x2["draw"], None, bm_1x2, "1x2"),
        ("1X2 Away", row.get("away_odd"), fair_1x2["away"], None, bm_1x2, "1x2"),
        ("Over 2.5", row.get("over_25_odd"), ou25["over"], 2.5, bm_ou, "ou"),
        ("Under 2.5", row.get("under_25_odd"), ou25["under"], 2.5, bm_ou, "ou"),
    ]
    if market_ah_line is not None and not pd.isna(market_ah_line):
        candidates.extend([
            ("AH Home", row.get("home_ah_odd"), fair_ah["home"], market_ah_line, bm_ah, "ah"),
            ("AH Away", row.get("away_ah_odd"), fair_ah["away"], market_ah_line, bm_ah, "ah"),
        ])

    count_map = {
        "1x2": row.get("bookmakers_count_1x2"),
        "ou":  row.get("bookmakers_count_ou"),
        "ah":  row.get("bookmakers_count_ah"),
    }

    for market, market_odd, fair_odd, line, bookie, group in candidates:
        if market not in markets:
            continue
        # Skip rows where we don't have a market odd to compare — nothing useful to show.
        if market_odd is None or (isinstance(market_odd, float) and pd.isna(market_odd)):
            continue
        ev = ev_pct(market_odd, fair_odd)
        bookies_raw = count_map.get(group)
        try:
            bookies = int(bookies_raw) if bookies_raw is not None and not pd.isna(bookies_raw) else None
        except (TypeError, ValueError):
            bookies = None
        picks.append({
            "Data": row.get("match_date", ""),
            "Jogo": f"{home} x {away}",
            "Mercado": market,
            "Linha": line if line is not None and not pd.isna(line) else "",
            "Bookie": str(bookie) if bookie else "—",
            "Bookies": bookies,
            "Odd mercado": round(float(market_odd), 2) if market_odd is not None and not pd.isna(market_odd) else None,
            "Odd justa": round(float(fair_odd), 2) if fair_odd is not None else None,
            "EV %": round(float(ev), 2) if ev is not None else None,
            "Home xG": round(float(final["home_xg"]), 3),
            "Away xG": round(float(final["away_xg"]), 3),
            "Sup": round(float(final["sup"]), 3),
        })

progress.empty()

if errors:
    with st.expander(f"{len(errors)} jogo(s) com erro de calculo", expanded=False):
        st.dataframe(pd.DataFrame(errors), width="stretch", hide_index=True)

if not picks:
    st.info(
        f"Nenhuma comparacao montada nos {total} jogos varridos "
        "(verifique se os CSVs de fixtures tem odds preenchidas)."
    )
    st.stop()

picks_df = pd.DataFrame(picks)
picks_df = picks_df.sort_values(
    "EV %", ascending=False, na_position="last",
).reset_index(drop=True)


def _highlight_ev(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v >= ev_highlight + 5.0:
        return "background-color: rgba(34,197,94,0.50); font-weight: bold"
    if v >= ev_highlight:
        return "background-color: rgba(34,197,94,0.28)"
    if v >= 0:
        return "background-color: rgba(34,197,94,0.08)"
    if v >= -5:
        return "background-color: rgba(248,113,113,0.10)"
    return "background-color: rgba(248,113,113,0.22)"


def _fmt_line(value) -> str:
    if value == "" or value is None:
        return ""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{f:+.2f}" if abs(f) != int(abs(f)) or f != 0 else f"{f:.1f}"


positive = int((picks_df["EV %"] >= ev_highlight).sum())
st.subheader(
    f"{len(picks_df)} comparacoes ({positive} com EV >= {ev_highlight:.1f}%)"
)
st.caption(
    f"Varridos {total} jogo(s). Todas as comparacoes 1X2/O/U/AH aparecem, mesmo com EV negativo. "
    "Ordenacao default: maior EV no topo. Clique no header de qualquer coluna para reordenar."
)
st.dataframe(
    picks_df.style.format({
        "Linha": _fmt_line,
        "Odd mercado": "{:.2f}",
        "Odd justa": "{:.2f}",
        "EV %": "{:+.2f}%",
        "Home xG": "{:.3f}",
        "Away xG": "{:.3f}",
        "Sup": "{:+.3f}",
        "Bookies": "{:.0f}",
    }, na_rep="—").map(_highlight_ev, subset=["EV %"]),
    width="stretch",
    hide_index=True,
)

st.download_button(
    "Baixar CSV completo das comparacoes",
    picks_df.to_csv(index=False).encode("utf-8"),
    file_name=f"value_picks_{selected['country']}_{selected['name']}.csv",
    mime="text/csv",
)
