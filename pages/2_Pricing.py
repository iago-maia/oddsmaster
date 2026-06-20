"""
Pricing page: precificacao individual de um jogo da rodada.

Carrega o historico do banco SQLite (gerado por odds_engine.betexplorer_importer),
roda os 5 modelos (SR + Pi + PPG + Elo + Glicko) + Bivariate Poisson e mostra
as odds calculadas lado a lado com as odds de mercado coletadas pelo
scraper_fixtures (Bet365 ou menor margem). Inclui 1X2, Over/Under e Handicap
Asiatico.

Todas as atualizacoes (ingestao do banco e coleta de fixtures) podem ser
disparadas direto pela sidebar.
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


st.set_page_config(page_title="Pricing", layout="wide")
st.title("Pricing — Modelo vs Mercado")
st.caption(
    "Escolha uma liga, depois um jogo futuro coletado pelo scraper de fixtures. "
    "A engine roda os 5 modelos + Poisson e mostra as odds calculadas ao lado das odds Bet365 / menor margem. "
    "Mercados: 1X2, Over/Under e Handicap Asiatico."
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


# ============================================================== #
#  Fixtures helpers
# ============================================================== #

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
        "margin_1x2", "margin_over_under_25", "margin_ah",
        "bookmakers_count_1x2", "bookmakers_count_ou", "bookmakers_count_ah",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # Hide fixtures whose kickoff is already in the past — the CSV may be
    # stale (the user did not re-run the fixtures scraper after the game ended).
    now_ts = int(time.time())
    if "timestamp" in df.columns:
        df = df[df["timestamp"].fillna(0) > now_ts]

    df["match_label"] = df["home_team"] + " - " + df["away_team"]
    if "match_date" in df.columns:
        df = df.sort_values(["match_date", "match_label"]).reset_index(drop=True)
    return df


def _fmt_odd(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "—"
    return f"{float(value):.2f}"


def _fmt_pct(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "—"
    return f"{float(value):+.2f}%"


def _color_ev(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if value > 0:
        return "background-color: rgba(34,197,94,0.20)"
    if value < 0:
        return "background-color: rgba(248,113,113,0.15)"
    return ""


def _resolve_league_config_entry(country: str, league: str) -> tuple[str, int] | None:
    try:
        return resolve_target_from_config(country, league, CONFIG_PATH)
    except (ValueError, FileNotFoundError):
        return None


def _scrape_single_league(
    country: str,
    league: str,
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> Path | None:
    target = _resolve_league_config_entry(country, league)
    if target is None:
        st.error(
            f"Liga `{country} - {league}` nao esta em leagues_config.json. "
            "Adicione na pagina Update CSVs antes de coletar fixtures."
        )
        return None
    fixtures_url, season = target
    progress = st.progress(0.0, text="Iniciando scraper de fixtures...")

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
        st.error(f"Falha ao coletar fixtures: {exc}")
        return None
    progress.empty()
    st.success(f"Fixtures atualizadas: `{path.name}`")
    st.cache_data.clear()
    return path


def _scrape_all_leagues_action(
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> None:
    targets = list_configured_leagues(CONFIG_PATH)
    if not targets:
        st.error("Nenhuma liga configurada em leagues_config.json.")
        return
    league_bar = st.progress(0.0, text="Iniciando coleta de todas as ligas...")
    match_bar = st.progress(0.0, text="...")
    total_leagues = len(targets)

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
    st.success(f"{ok}/{total_leagues} ligas coletadas.")
    for r in results:
        if r["status"] == "ok":
            st.caption(f"  ✅ {r['league']}: {Path(r['path']).name}")
        else:
            st.caption(f"  ❌ {r['league']}: {r.get('error', 'erro desconhecido')}")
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
            "Aplica em DOIS lugares: (1) exibicao — esconde da pagina jogos com menos bookies; "
            "(2) coleta — quando voce roda 'Atualizar fixtures', jogos com menos bookies sao "
            "pulados durante o scrape (acelera muito a coleta)."
        ),
    )
    min_books_ah = st.number_input(
        "Min bookies AH",
        min_value=0,
        value=0,
        step=1,
        help="Filtro adicional pelo mercado de Handicap Asiatico (apenas exibicao). 0 = desligado.",
    )

    st.subheader("Banco de dados")
    if st.button("Rebuild DB (ingerir CSVs historicos)"):
        with st.spinner("Importando CSVs historicos..."):
            summaries = import_all(mode="full")
        st.success(f"{len(summaries)} CSV(s) ingerido(s).")
        for s in summaries:
            st.caption(f"{s.file}: {s.inserted} jogos")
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
            "sem odds 1X2, encerramos a varredura (entramos em jogos futuros sem "
            "mercado aberto). 0 = desligado."
        ),
    )
    st.caption(
        "Coleta jogos futuros do BetExplorer com odds 1X2, O/U 2.5 e AH. "
        f"Pula <{min_books_1x2} bookies em 1X2; encerra apos {stop_after_no_odds} no_odds seguidos."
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
    margin = st.number_input("Margem % (coluna 'c/ margem')", value=DEFAULT_MARGIN, step=0.5, format="%.1f")
    st.caption(
        "As colunas 'Odd justa' usam margem 0%. A coluna 'Odd c/ margem' aplica a margem acima. "
        "EV % compara mercado contra a justa: positivo (verde) = mercado acima do valor justo."
    )


# ============================================================== #
#  UI - main
# ============================================================== #

leagues_df = cached_leagues(str(DB_PATH))

if leagues_df.empty:
    st.warning("Banco vazio. Use o botao 'Rebuild DB' na sidebar para ingerir os CSVs historicos.")
    st.stop()

leagues_df["label"] = leagues_df["country"] + " - " + leagues_df["name"]
league_label = st.selectbox(
    "Liga",
    leagues_df["label"].tolist(),
    key="pricing_league",
)
selected = leagues_df.loc[leagues_df["label"] == league_label].iloc[0]
league_id = int(selected["league_id"])
league_url = str(selected["league_url"])
country = str(selected["country"])
league_name = str(selected["name"])

# Per-league scrape button right below the selector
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
        f"Salva em `csvs/betexplorer_{slug[0]}_{slug[1]}_<season>{FIXTURES_SUFFIX}`. "
        f"Pula <{int(min_books_1x2)} bookies em 1X2 e encerra apos {int(stop_after_no_odds)} jogos sem odds."
    )

fixtures_path = find_fixtures_csv(league_url)
if fixtures_path is None or not fixtures_path.exists():
    slug = _league_slug_from_url(league_url) or ("?", "?")
    st.warning(
        f"Nenhum CSV de fixtures encontrado em `{CSV_DIR}` "
        f"(esperado: `betexplorer_{slug[0]}_{slug[1]}_*{FIXTURES_SUFFIX}`). "
        "Clique em 'Atualizar fixtures desta liga' acima."
    )
    st.stop()

fixtures_df = load_fixtures(fixtures_path)
if fixtures_df.empty:
    st.warning("CSV de fixtures esta vazio.")
    st.stop()

st.caption(f"Fixtures: `{fixtures_path.name}` ({len(fixtures_df)} jogos)")

# Liquidity filter (count of bookmakers per market)
liquid_df = fixtures_df
removed_by_liquidity = 0
if "bookmakers_count_1x2" in liquid_df.columns and min_books_1x2 > 0:
    mask = pd.to_numeric(liquid_df["bookmakers_count_1x2"], errors="coerce").fillna(0) >= min_books_1x2
    removed_by_liquidity += int((~mask).sum())
    liquid_df = liquid_df[mask]
if "bookmakers_count_ah" in liquid_df.columns and min_books_ah > 0:
    mask = pd.to_numeric(liquid_df["bookmakers_count_ah"], errors="coerce").fillna(0) >= min_books_ah
    removed_by_liquidity += int((~mask).sum())
    liquid_df = liquid_df[mask]
liquid_df = liquid_df.reset_index(drop=True)
if min_books_1x2 > 0 or min_books_ah > 0:
    st.caption(
        f"Filtro de liquidez: {len(liquid_df)} jogo(s) com >={min_books_1x2} bookies em 1X2"
        + (f" e >={min_books_ah} em AH" if min_books_ah > 0 else "")
        + f" ({removed_by_liquidity} removidos)."
    )
if liquid_df.empty:
    st.warning("Nenhum jogo passou no filtro de liquidez. Reduza o threshold na sidebar.")
    st.stop()

# Date filter
date_options = ["Todas as datas"] + sorted({d for d in liquid_df["match_date"].astype(str) if d})
selected_date = st.selectbox("Dia", date_options, key="pricing_date")
if selected_date != "Todas as datas":
    filtered = liquid_df[liquid_df["match_date"].astype(str) == selected_date].reset_index(drop=True)
else:
    filtered = liquid_df
st.caption(f"{len(filtered)} jogo(s) apos filtro de data")

if filtered.empty:
    st.info("Nenhum jogo neste dia.")
    st.stop()

match_label = st.selectbox(
    "Jogo",
    filtered["match_label"].tolist(),
    key="pricing_match",
)
fixture = filtered.loc[filtered["match_label"] == match_label].iloc[0]
home_team = str(fixture["home_team"])
away_team = str(fixture["away_team"])

with st.spinner("Carregando ratings + regressoes da liga..."):
    state = cached_state(str(DB_PATH), league_id)

# If we have a market AH line, ensure the model evaluates that exact line too.
market_ah_line = fixture.get("ah_line")
extra_handicap_lines: list[float] = []
if market_ah_line is not None and not pd.isna(market_ah_line):
    extra_handicap_lines.append(float(market_ah_line))

with st.spinner("Precificando o jogo..."):
    result = price_match(
        str(DB_PATH),
        state,
        home_team,
        away_team,
        sr_weight=float(sr_weight),
        h2h_weight=float(h2h_weight),
        margin=float(margin),
        extra_handicap_lines=extra_handicap_lines,
    )

base_main = result["main"]
poisson = result["poisson"]
home_xg = float(base_main["final"]["home_xg"])
away_xg = float(base_main["final"]["away_xg"])
final_sup = float(base_main["final"]["sup"])
final_exp = float(base_main["final"]["exp"])

st.subheader(f"{home_team} x {away_team}")
top_a, top_b, top_c, top_d = st.columns(4)
top_a.metric("home_xg", f"{home_xg:.3f}")
top_b.metric("away_xg", f"{away_xg:.3f}")
top_c.metric("Supremacia", f"{final_sup:+.3f}")
top_d.metric("Expectativa", f"{final_exp:.3f}")

book_1x2 = fixture.get("bookmakers_count_1x2")
book_ou = fixture.get("bookmakers_count_ou")
book_ah = fixture.get("bookmakers_count_ah")


def _fmt_count(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "—"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "—"


bk_a, bk_b, bk_c = st.columns(3)
bk_a.metric("Bookies 1X2", _fmt_count(book_1x2))
bk_b.metric("Bookies O/U 2.5", _fmt_count(book_ou))
bk_c.metric("Bookies AH", _fmt_count(book_ah))

with st.expander("Blend dos 5 modelos", expanded=False):
    model_rows = [
        {
            "Modelo": row["model"],
            "Peso": row["weight"],
            "Sup": row["sup"],
            "Exp (com boost)": row["exp"],
            "Home xG": row["home_xg"],
            "Away xG": row["away_xg"],
        }
        for row in base_main["models"]
    ]
    st.dataframe(pd.DataFrame(model_rows), width="stretch", hide_index=True)


# ---- 1X2 ----
st.subheader("1X2")
mkt_home = fixture.get("home_odd")
mkt_draw = fixture.get("draw_odd")
mkt_away = fixture.get("away_odd")
fair = poisson["fair_odds"]["one_x_two"]
margined = poisson["margin_odds"]["one_x_two"]
df_1x2 = pd.DataFrame([
    {"Mercado": "Home", "Odd justa": fair["home"], "Odd c/ margem": margined["home"],
     "Mercado (Bet365/min)": mkt_home, "EV %": ev_pct(mkt_home, fair["home"])},
    {"Mercado": "Draw", "Odd justa": fair["draw"], "Odd c/ margem": margined["draw"],
     "Mercado (Bet365/min)": mkt_draw, "EV %": ev_pct(mkt_draw, fair["draw"])},
    {"Mercado": "Away", "Odd justa": fair["away"], "Odd c/ margem": margined["away"],
     "Mercado (Bet365/min)": mkt_away, "EV %": ev_pct(mkt_away, fair["away"])},
])
st.dataframe(
    df_1x2.style.format({
        "Odd justa": _fmt_odd, "Odd c/ margem": _fmt_odd,
        "Mercado (Bet365/min)": _fmt_odd, "EV %": _fmt_pct,
    }).map(_color_ev, subset=["EV %"]),
    width="stretch",
    hide_index=True,
)


# ---- Over/Under ----
st.subheader("Over / Under")
mkt_over = fixture.get("over_25_odd")
mkt_under = fixture.get("under_25_odd")
ou_rows = []
for row in poisson["fair_odds"]["over_under"]:
    margined_row = next(
        (m for m in poisson["margin_odds"]["over_under"] if m["line"] == row["line"]),
        {"over": None, "under": None},
    )
    is_25 = abs(float(row["line"]) - 2.5) < 0.001
    ou_rows.append({
        "Linha": row["line"],
        "Over justa": row["over"],
        "Over c/ margem": margined_row["over"],
        "Over mercado": mkt_over if is_25 else None,
        "EV Over %": ev_pct(mkt_over if is_25 else None, row["over"]),
        "Under justa": row["under"],
        "Under c/ margem": margined_row["under"],
        "Under mercado": mkt_under if is_25 else None,
        "EV Under %": ev_pct(mkt_under if is_25 else None, row["under"]),
    })
df_ou = pd.DataFrame(ou_rows)
st.dataframe(
    df_ou.style.format({
        "Linha": "{:.1f}",
        "Over justa": _fmt_odd, "Over c/ margem": _fmt_odd,
        "Over mercado": _fmt_odd, "EV Over %": _fmt_pct,
        "Under justa": _fmt_odd, "Under c/ margem": _fmt_odd,
        "Under mercado": _fmt_odd, "EV Under %": _fmt_pct,
    }).map(_color_ev, subset=["EV Over %", "EV Under %"]),
    width="stretch",
    hide_index=True,
)


# ---- Handicap asiatico ----
st.subheader("Handicap Asiatico")
mkt_ah_line = fixture.get("ah_line")
mkt_home_ah = fixture.get("home_ah_odd")
mkt_away_ah = fixture.get("away_ah_odd")
mkt_ah_bm = str(fixture.get("bookmaker_ah") or "")

if mkt_ah_line is not None and not pd.isna(mkt_ah_line):
    st.caption(
        f"Linha de mercado: **{float(mkt_ah_line):+.2f}** "
        f"(home {_fmt_odd(mkt_home_ah)} / away {_fmt_odd(mkt_away_ah)}) "
        f"— bookmaker: {mkt_ah_bm or '?'}"
    )
else:
    st.caption("Sem linha de mercado coletada para este jogo (re-rode o scraper de fixtures para coletar AH).")

ah_rows = []
for row in poisson["fair_odds"]["handicap"]:
    margined_row = next(
        (m for m in poisson["margin_odds"]["handicap"] if m["line"] == row["line"]),
        {"home": None, "away": None},
    )
    is_market = (
        mkt_ah_line is not None
        and not pd.isna(mkt_ah_line)
        and abs(float(row["line"]) - float(mkt_ah_line)) < 0.01
    )
    ah_rows.append({
        "Linha": row["line"],
        "Home justa": row["home"],
        "Home c/ margem": margined_row["home"],
        "Home mercado": mkt_home_ah if is_market else None,
        "EV Home %": ev_pct(mkt_home_ah, row["home"]) if is_market else None,
        "Away justa": row["away"],
        "Away c/ margem": margined_row["away"],
        "Away mercado": mkt_away_ah if is_market else None,
        "EV Away %": ev_pct(mkt_away_ah, row["away"]) if is_market else None,
        "Linha de mercado": "✓" if is_market else "",
    })
df_ah = pd.DataFrame(ah_rows)
st.dataframe(
    df_ah.style.format({
        "Linha": "{:+.2f}",
        "Home justa": _fmt_odd, "Home c/ margem": _fmt_odd,
        "Home mercado": _fmt_odd, "EV Home %": _fmt_pct,
        "Away justa": _fmt_odd, "Away c/ margem": _fmt_odd,
        "Away mercado": _fmt_odd, "EV Away %": _fmt_pct,
    }).map(_color_ev, subset=["EV Home %", "EV Away %"]),
    width="stretch",
    hide_index=True,
)

st.caption(
    f"Odds justas calculadas com margem 0%. Coluna 'c/ margem' aplica {margin:.0f}%. "
    f"EV % = (mercado / justa - 1) * 100 — positivo (verde) significa entrada de valor. "
    f"Para o handicap, a comparacao acontece somente na linha que o scraper coletou (marcada com ✓)."
)
