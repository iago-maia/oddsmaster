from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st


CSV_DIR = Path("csvs")
LEGACY_CSV_PATH = Path("betexplorer_matches_odds.csv")


st.set_page_config(page_title="BetExplorer Odds Dashboard", layout="wide")
st.title("BetExplorer Matches & Odds")


@st.cache_data
def load_data(csv_dir: Path, legacy_path: Path) -> pd.DataFrame:
    # Skip *_fixtures.csv files: those hold upcoming-game state captured before
    # kickoff and would duplicate matches that the historical CSV later picks
    # up with the final score.
    if csv_dir.exists():
        files = sorted(p for p in csv_dir.glob("*.csv") if not p.name.endswith("_fixtures.csv"))
    else:
        files = []
    if not files and legacy_path.exists():
        files = [legacy_path]
    frames = []
    for file in files:
        frame = pd.read_csv(file)
        frame["source_file"] = file.name
        frames.append(frame)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


df = load_data(CSV_DIR, LEGACY_CSV_PATH)

if df.empty:
    st.info("CSV not found or empty. Run the scraper first to populate the csvs/ folder.")
    st.stop()

filter_columns = [
    "country",
    "league",
    "season",
    "home_team",
    "away_team",
    "bookmaker_1x2",
    "bookmaker_1x2_selection_reason",
    "bookmaker_over_under_25",
    "bookmaker_over_under_25_selection_reason",
]

for column in filter_columns:
    if column not in df.columns:
        df[column] = ""

st.sidebar.header("Filters")
filtered = df.copy()

for column in filter_columns:
    values = sorted(filtered[column].dropna().astype(str).unique())
    selected = st.sidebar.multiselect(column, values)
    if selected:
        filtered = filtered[filtered[column].astype(str).isin(selected)]

reason_columns = [
    "bookmaker_1x2_selection_reason",
    "bookmaker_over_under_25_selection_reason",
]

total_games = filtered["match_id"].nunique() if "match_id" in filtered.columns else len(filtered)
total_rows = len(filtered)
bet365_rows = filtered[reason_columns].eq("bet365").any(axis=1).sum()
fallback_rows = filtered[reason_columns].eq("lowest_margin_fallback").any(axis=1).sum()
not_available_rows = filtered[reason_columns].eq("not_available").any(axis=1).sum()

metric_cols = st.columns(5)
metric_cols[0].metric("Unique games", int(total_games))
metric_cols[1].metric("CSV rows", int(total_rows))
metric_cols[2].metric("Rows with Bet365", int(bet365_rows))
metric_cols[3].metric("Rows with fallback", int(fallback_rows))
metric_cols[4].metric("Rows with no odds", int(not_available_rows))

st.subheader("Filtered data")
st.dataframe(filtered, width="stretch")

chart_cols = st.columns(2)

with chart_cols[0]:
    st.subheader("Games by season")
    games_by_season = filtered.groupby("season")["match_id"].nunique().sort_index()
    st.bar_chart(games_by_season)

with chart_cols[1]:
    st.subheader("Rows by source CSV")
    st.bar_chart(filtered["source_file"].value_counts())

margin_frames = []
for market_name, margin_column in [
    ("1x2", "margin_1x2"),
    ("over_under_2.5", "margin_over_under_25"),
]:
    if margin_column in filtered.columns:
        market_frame = filtered[[margin_column]].copy()
        market_frame["odds_type"] = market_name
        market_frame["margin"] = pd.to_numeric(market_frame[margin_column], errors="coerce")
        margin_frames.append(market_frame[["odds_type", "margin"]])

bookmaker_frames = []
for market_name, bookmaker_column in [
    ("1x2", "bookmaker_1x2"),
    ("over_under_2.5", "bookmaker_over_under_25"),
]:
    if bookmaker_column in filtered.columns:
        market_frame = filtered[[bookmaker_column]].copy()
        market_frame["odds_type"] = market_name
        market_frame["bookmaker"] = market_frame[bookmaker_column]
        bookmaker_frames.append(market_frame[["odds_type", "bookmaker"]])

chart_cols = st.columns(2)

with chart_cols[0]:
    st.subheader("Average margin by odds type")
    if margin_frames:
        margins = pd.concat(margin_frames, ignore_index=True)
        st.bar_chart(margins.groupby("odds_type")["margin"].mean().dropna())
    else:
        st.info("No margin columns found.")

with chart_cols[1]:
    st.subheader("Odds by bookmaker")
    if bookmaker_frames:
        bookmakers = pd.concat(bookmaker_frames, ignore_index=True)
        counts = bookmakers["bookmaker"].replace("", pd.NA).dropna().value_counts().head(30)
        st.bar_chart(counts)
    else:
        st.info("No bookmaker columns found.")

st.download_button(
    "Download filtered CSV",
    filtered.to_csv(index=False).encode("utf-8"),
    file_name="betexplorer_matches_odds_filtered.csv",
    mime="text/csv",
)
