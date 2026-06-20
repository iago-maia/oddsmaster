from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scraper import season_output_path  # noqa: E402

from odds_engine.betexplorer_importer import (  # noqa: E402
    build_league_url,
    import_csv_files,
    last_match_dates_by_season,
    parse_file_info,
)
from update_manager import (  # noqa: E402
    CONFIG_PATH,
    add_or_update_league,
    csv_status_for_season,
    get_current_season,
    league_label,
    load_config,
    normalize_config,
    parse_season_links,
    reports_to_dicts,
    save_config,
    update_selected,
)


ALL_LEAGUES_LABEL = "Todas as ligas no banco"
SCOPE_CURRENT = "Apenas temporada atual"
SCOPE_ALL = "Todas as temporadas"
CSV_DIR = Path("csvs")


st.set_page_config(page_title="Update CSVs", layout="wide")
st.title("Update CSVs")

config = normalize_config(load_config(CONFIG_PATH))
leagues = config.get("leagues", [])


# ============================================================== #
#  Helpers
# ============================================================== #

def _seasons_in_scope(league: dict, scope: str) -> list[int]:
    current_season = get_current_season(league)
    all_seasons = [int(item["season"]) for item in league.get("seasons", [])]
    if scope == SCOPE_CURRENT and current_season is not None:
        return [current_season] if current_season in all_seasons else []
    return all_seasons


def _build_selected(leagues_to_run: list[dict], scope: str) -> list[dict]:
    """Builds (country, league, season, url) tuples for update_selected."""
    selected: list[dict] = []
    for league in leagues_to_run:
        current_season = get_current_season(league)
        for season_config in league.get("seasons", []):
            season = int(season_config["season"])
            if scope == SCOPE_CURRENT and season != current_season:
                continue
            selected.append(
                {
                    "country": league["country"],
                    "league": league["league"],
                    "current_season": current_season,
                    "season": season,
                    "url": season_config["url"],
                }
            )
    return selected


def _existing_csvs_for_selection(
    leagues_to_run: list[dict], scope: str
) -> tuple[list[Path], list[tuple[str, int]]]:
    """
    Returns ([existing CSV paths], [missing (league_label, season)]) for the
    current Liga/Escopo selection. Used by the 'Reingerir' button to know
    which CSVs are on disk for this slice.
    """
    found: list[Path] = []
    missing: list[tuple[str, int]] = []
    for league in leagues_to_run:
        seasons = _seasons_in_scope(league, scope)
        for season in seasons:
            csv_path = season_output_path(CSV_DIR, league["country"], league["league"], season)
            if csv_path.exists() and parse_file_info(csv_path) is not None:
                found.append(csv_path)
            else:
                missing.append((league_label(league), season))
    return found, missing


# ============================================================== #
#  Available leagues / seasons table
# ============================================================== #

if not leagues:
    st.info("No leagues configured yet. Add one below.")
else:
    st.subheader("Available leagues and seasons")
    db_index = last_match_dates_by_season()
    status_rows = []
    for league in leagues:
        current_season = get_current_season(league)
        league_url = build_league_url(league["country"], league["league"])
        for season_config in league.get("seasons", []):
            season = int(season_config["season"])
            status = csv_status_for_season(league["country"], league["league"], season)
            db_info = db_index.get((league_url, season), {})
            status_rows.append(
                {
                    "country": league["country"],
                    "league": league["league"],
                    "season": season,
                    "current": season == current_season,
                    "csv_exists": status["exists"],
                    "rows": status["rows"],
                    "incomplete_rows": status["incomplete_rows"],
                    "matches_in_db": db_info.get("match_count", 0),
                    "last_match_in_db": db_info.get("last_match_date_iso", "-") or "-",
                    "url": season_config["url"],
                    "csv_path": status["csv_path"],
                }
            )
    st.dataframe(pd.DataFrame(status_rows), width="stretch")


# ============================================================== #
#  Run actions
# ============================================================== #

st.subheader("Selecao")

if not leagues:
    st.caption("Adicione uma liga abaixo antes de rodar updates.")
else:
    col_league, col_scope = st.columns(2)
    league_options = [ALL_LEAGUES_LABEL] + [league_label(league) for league in leagues]
    selected_league_label = col_league.selectbox(
        "Liga",
        league_options,
        help="Selecione uma liga especifica ou 'Todas as ligas no banco' para um update geral.",
        key="update_league_select",
    )
    scope = col_scope.radio(
        "Escopo",
        [SCOPE_CURRENT, SCOPE_ALL],
        horizontal=True,
        help=(
            f"'{SCOPE_CURRENT}' afeta somente a temporada atual de cada liga (rapido — uso semanal). "
            f"'{SCOPE_ALL}' afeta todas as temporadas (uso na primeira ingesta ou refazendo o banco)."
        ),
        key="update_scope_radio",
    )

    if selected_league_label == ALL_LEAGUES_LABEL:
        leagues_to_run = leagues
    else:
        leagues_to_run = [
            league for league in leagues if league_label(league) == selected_league_label
        ]

    selected = _build_selected(leagues_to_run, scope)
    existing_csvs, missing_csvs = _existing_csvs_for_selection(leagues_to_run, scope)

    st.caption(
        f"Selecao atual abrange **{len(selected)}** combinacao(oes) liga/temporada. "
        f"CSVs ja em disco: **{len(existing_csvs)}** | sem CSV ainda: **{len(missing_csvs)}**."
    )

    # ------------------------------------------------------------ #
    #  Action 1: Scrape CSVs from BetExplorer
    # ------------------------------------------------------------ #
    st.markdown("---")
    st.markdown("### 1) Atualizar CSVs (scrape do BetExplorer)")
    st.caption(
        "Baixa jogos novos / completa odds que estavam faltando. NAO mexe no banco. "
        "Para a temporada atual, so re-fetcha jogos novos ou ainda sem odds. "
        "Para temporadas passadas, pula se o CSV ja existe — marque a opcao abaixo para forcar."
    )

    col_a, col_b = st.columns(2)
    force_existing = col_a.checkbox(
        "Forcar reprocessar temporadas passadas",
        value=False,
        disabled=(scope == SCOPE_CURRENT),
        help=(
            "So tem efeito quando 'Escopo = Todas as temporadas'. "
            "Quando ligado, refaz CSVs de temporadas passadas mesmo se ja existem."
        ),
        key="update_force_existing",
    )
    auto_ingest_after_scrape = col_b.checkbox(
        "Ja reingerir os CSVs alterados no banco depois do scrape",
        value=True,
        help="Quando ligado, em seguida chama o reingest do passo 2 nos CSVs que tiveram mudancas.",
        key="update_auto_ingest",
    )
    sleep = st.number_input(
        "Delay entre requests (s)",
        min_value=0.0,
        max_value=10.0,
        value=1.0,
        step=0.25,
        key="update_sleep",
    )

    if st.button("Atualizar CSVs", type="primary", disabled=not selected, key="btn_scrape"):
        with st.spinner(f"Atualizando {len(selected)} CSV(s) do BetExplorer..."):
            reports = update_selected(
                selected,
                output_dir=CSV_DIR,
                # Cache fixo: salva paginas em raw_html/ para acelerar re-runs
                # (so afeta a pagina de listagem da liga; detalhes de cada jogo
                # vao continuar sendo refetchados pelo scraper a cada chamada).
                cache_dir=Path("raw_html"),
                use_cache=True,
                refresh_cache=False,
                force_existing=force_existing,
                sleep=float(sleep),
            )

        ok_count = sum(1 for r in reports if r.status not in ("skipped", "failed"))
        skipped_count = sum(1 for r in reports if r.status == "skipped")
        failed_count = sum(1 for r in reports if r.status == "failed")

        if skipped_count == len(reports):
            st.info(
                f"Nenhuma novidade no scrape — {skipped_count}/{len(reports)} CSV(s) sem mudancas."
            )
        else:
            st.success(
                f"Scrape concluido: {ok_count} processado(s), {skipped_count} sem mudancas, "
                f"{failed_count} com falha."
            )
        st.dataframe(pd.DataFrame(reports_to_dicts(reports)), width="stretch")

        # Optional auto-ingest of CSVs that actually changed
        if auto_ingest_after_scrape:
            changed_paths = [
                Path(r.csv_path)
                for r in reports
                if r.status not in ("skipped", "failed") and r.rows_after > 0 and r.csv_path
            ]
            changed_paths = [p for p in changed_paths if parse_file_info(p) is not None]
            if not changed_paths:
                st.caption("Auto-ingest: nada para reingerir (nenhum CSV foi alterado).")
            else:
                with st.spinner(f"Reingerindo {len(changed_paths)} CSV(s) no banco..."):
                    try:
                        summaries = import_csv_files(changed_paths, mode="full")
                        st.success(f"DB atualizado: {len(summaries)} temporada(s) reingerida(s).")
                        st.dataframe(
                            pd.DataFrame(
                                [
                                    {
                                        "file": s.file,
                                        "league": s.league,
                                        "season": s.season,
                                        "rows": s.rows,
                                        "inserted": s.inserted,
                                        "skipped_no_score": s.skipped_no_score,
                                        "missing_odds": s.missing_odds,
                                    }
                                    for s in summaries
                                ]
                            ),
                            width="stretch",
                        )
                    except Exception as exc:  # noqa: BLE001
                        st.error(f"Falha ao reingerir CSVs: {exc}")

        st.cache_data.clear()
        st.cache_resource.clear()

    # ------------------------------------------------------------ #
    #  Action 2: Re-ingest existing CSVs into the SQLite DB
    # ------------------------------------------------------------ #
    st.markdown("---")
    st.markdown("### 2) Reingerir CSVs no DB (ingestao no SQLite)")
    st.caption(
        "Pega os CSVs ja em disco da selecao acima e reinsere no banco SQLite "
        "(recalcula colunas historicas e xG implicito a partir das odds). "
        "Roda em modo 'full' para a(s) temporada(s) escolhida(s) — substitui o conteudo no DB. "
        "Independente do scrape: use isso quando voce ja tem os CSVs e so quer "
        "alimentar o precificador (caso classico: liga nova com CSV ja baixado)."
    )

    if existing_csvs:
        st.caption(
            "CSVs que serao ingeridos: " + ", ".join(p.name for p in existing_csvs)
        )
    if missing_csvs:
        st.warning(
            "CSVs ausentes para a selecao (rode o scrape antes): "
            + ", ".join(f"{lbl} ({s})" for lbl, s in missing_csvs)
        )

    if st.button(
        "Reingerir CSVs no DB",
        type="primary",
        disabled=not existing_csvs,
        key="btn_ingest",
    ):
        with st.spinner(f"Reingerindo {len(existing_csvs)} CSV(s) no banco..."):
            try:
                summaries = import_csv_files(existing_csvs, mode="full")
                st.success(
                    f"DB atualizado: {len(summaries)} temporada(s) reingerida(s)."
                )
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "file": s.file,
                                "league": s.league,
                                "season": s.season,
                                "rows": s.rows,
                                "inserted": s.inserted,
                                "skipped_no_score": s.skipped_no_score,
                                "missing_odds": s.missing_odds,
                            }
                            for s in summaries
                        ]
                    ),
                    width="stretch",
                )
            except Exception as exc:  # noqa: BLE001
                st.error(f"Falha ao reingerir CSVs: {exc}")
        st.cache_data.clear()
        st.cache_resource.clear()


# ============================================================== #
#  Add or update league
# ============================================================== #

st.markdown("---")
st.subheader("Add or update league")

with st.form("add_league_form"):
    country = st.text_input("Country", placeholder="Brazil")
    league_name = st.text_input("League", placeholder="Serie B")
    current_season = st.number_input(
        "Current season", min_value=1900, max_value=2100, value=2026, step=1
    )
    season_links = st.text_area(
        "Season links",
        placeholder=(
            "2026, https://www.betexplorer.com/football/brazil/serie-b/results/\n"
            "2025, https://www.betexplorer.com/football/brazil/serie-b-superbet-2025/\n"
            "2024, https://www.betexplorer.com/football/brazil/serie-b-2024/"
        ),
        height=140,
    )
    submitted = st.form_submit_button("Save league")

if submitted:
    try:
        parsed_seasons = parse_season_links(season_links)
        if not country.strip() or not league_name.strip():
            st.error("Country and league are required.")
        elif not parsed_seasons:
            st.error("Add at least one season link.")
        else:
            config = add_or_update_league(
                config,
                country=country.strip(),
                league_name=league_name.strip(),
                seasons=parsed_seasons,
                current_season=int(current_season),
            )
            save_config(config, CONFIG_PATH)
            st.success(
                "League saved. Em sequencia: rode '1) Atualizar CSVs' para baixar e "
                "depois '2) Reingerir CSVs no DB' para alimentar o precificador."
            )
            st.rerun()
    except ValueError as exc:
        st.error(str(exc))
