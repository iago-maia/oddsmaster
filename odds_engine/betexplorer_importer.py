"""
BetExplorer CSV -> Odds Compiler SQLite importer.

Adapts oddsmaster historical CSVs (betexplorer_{country}_{league}_{season}.csv)
into the MatchFull contract expected by the odds_engine ratings pipeline,
then delegates to odds_engine.db.writer.ingest_season for persistence.

Only finished matches (with home_score and away_score) are ingested.
Unplayed rows present in the CSV are skipped here -- those are handled by
the fixtures scraper and the pricing pages, not by the historical DB.
"""
from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable

from odds_engine.db.writer import ingest_season
from odds_engine.scraper.models import (
    MatchFull,
    MatchOdds,
    MatchRow,
    MatchStats,
    Odds1X2,
    OddsOU,
    SeasonInfo,
)
from odds_engine.scraper.xg_calculator import compute_xg

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
CSV_DIR = REPO_ROOT / "csvs"
DB_PATH = REPO_ROOT / "data" / "compiler.db"
LEAGUES_CONFIG_PATH = REPO_ROOT / "leagues_config.json"

CSV_NAME_RE = re.compile(r"^betexplorer_(?P<body>.+)_(?P<year>\d{4})\.csv$")
FIXTURES_SUFFIX = "_fixtures.csv"
REQUIRED_COLUMNS = {
    "timestamp",
    "country",
    "league",
    "season",
    "home_team",
    "away_team",
    "home_odd",
    "draw_odd",
    "away_odd",
    "over_25_odd",
    "under_25_odd",
    "match_id",
}


@dataclass(frozen=True)
class LeagueFileInfo:
    path: Path
    country: str          # canonical display name, e.g., "Brazil"
    league: str           # canonical display name, e.g., "Serie B"
    country_slug: str     # e.g., "brazil"
    league_slug: str      # e.g., "serie_b"
    league_url: str       # e.g., "betexplorer/brazil/serie_b"
    season_year: int


@dataclass
class ImportSummary:
    file: str
    league: str
    season: int
    rows: int
    inserted: int
    skipped_no_score: int
    skipped_invalid: int
    missing_odds: int
    no_xg: int
    hist_updated: int


def _slugify(value: str) -> str:
    text = (value or "").lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return text.strip("_")


def _titleize(slug: str) -> str:
    return " ".join(part.capitalize() for part in slug.split("_") if part)


def build_league_url(country: str, league: str) -> str:
    """
    Returns the canonical league_url used in the DB for a given (country, league)
    pair from leagues_config.json. Mirrors the slug logic used by the importer.
    """
    return f"betexplorer/{_slugify(country)}/{_slugify(league)}"


def last_match_dates_by_season(
    db_path: str | Path = DB_PATH,
) -> dict[tuple[str, int], dict]:
    """
    Returns a mapping {(league_url, season_year): {...}} with the most recent
    completed match in the DB for every (league, season) pair.

    Values are dicts with:
      - last_match_date_iso: "YYYY-MM-DD"
      - last_timestamp:      int (unix)
      - match_count:         int (completed matches with home_ft NOT NULL)
    """
    import sqlite3
    from datetime import UTC, datetime

    path = Path(db_path)
    if not path.exists():
        return {}
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            """
            SELECT l.league_url,
                   s.season_year,
                   MAX(m.timestamp_unix) AS last_ts,
                   COUNT(m.match_id)     AS match_count
            FROM matches m
            JOIN seasons s ON s.season_id = m.season_id
            JOIN leagues l ON l.league_id = s.league_id
            WHERE m.home_ft IS NOT NULL
              AND m.timestamp_unix IS NOT NULL
            GROUP BY l.league_url, s.season_year
            """
        ).fetchall()
    finally:
        conn.close()

    result: dict[tuple[str, int], dict] = {}
    for url, year, last_ts, count in rows:
        date_iso = ""
        if last_ts:
            try:
                date_iso = datetime.fromtimestamp(int(last_ts), UTC).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                date_iso = ""
        result[(str(url), int(year))] = {
            "last_match_date_iso": date_iso,
            "last_timestamp": int(last_ts) if last_ts else 0,
            "match_count": int(count or 0),
        }
    return result


def _load_config_index() -> dict[tuple[str, str], dict[str, str]]:
    if not LEAGUES_CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(LEAGUES_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read leagues_config.json: %s", exc)
        return {}
    index: dict[tuple[str, str], dict[str, str]] = {}
    for entry in data.get("leagues", []):
        country = (entry.get("country") or "").strip()
        league = (entry.get("league") or "").strip()
        if not country or not league:
            continue
        index[(_slugify(country), _slugify(league))] = {
            "country": country,
            "league": league,
        }
    return index


def parse_file_info(
    path: str | Path,
    config_index: dict[tuple[str, str], dict[str, str]] | None = None,
) -> LeagueFileInfo | None:
    csv_path = Path(path)
    if csv_path.name.endswith(FIXTURES_SUFFIX):
        return None
    match = CSV_NAME_RE.match(csv_path.name)
    if not match:
        return None

    body = match.group("body")
    season_year = int(match.group("year"))
    if config_index is None:
        config_index = _load_config_index()

    tokens = body.split("_")
    for cut in range(1, len(tokens)):
        country_slug = "_".join(tokens[:cut])
        league_slug = "_".join(tokens[cut:])
        if (country_slug, league_slug) in config_index:
            meta = config_index[(country_slug, league_slug)]
            return LeagueFileInfo(
                path=csv_path,
                country=meta["country"],
                league=meta["league"],
                country_slug=country_slug,
                league_slug=league_slug,
                league_url=f"betexplorer/{country_slug}/{league_slug}",
                season_year=season_year,
            )

    country_slug = tokens[0]
    league_slug = "_".join(tokens[1:])
    if not country_slug or not league_slug:
        return None
    return LeagueFileInfo(
        path=csv_path,
        country=_titleize(country_slug),
        league=_titleize(league_slug),
        country_slug=country_slug,
        league_slug=league_slug,
        league_url=f"betexplorer/{country_slug}/{league_slug}",
        season_year=season_year,
    )


def find_historical_csvs(csv_dir: Path = CSV_DIR) -> list[Path]:
    if not csv_dir.exists():
        return []
    config_index = _load_config_index()
    matches: list[Path] = []
    for path in sorted(csv_dir.glob("betexplorer_*.csv")):
        if path.name.endswith(FIXTURES_SUFFIX):
            continue
        if parse_file_info(path, config_index) is None:
            continue
        matches.append(path)
    return matches


def _to_int(value: str | None) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _to_float(value: str | None) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number <= 0:
        return None
    return number


def build_match(row: dict[str, str], info: LeagueFileInfo) -> MatchFull | None:
    timestamp = _to_int(row.get("timestamp"))
    home_team = (row.get("home_team") or "").strip()
    away_team = (row.get("away_team") or "").strip()
    match_id = (row.get("match_id") or "").strip()
    if timestamp is None or timestamp <= 0 or not home_team or not away_team or not match_id:
        return None

    home_ft = _to_int(row.get("home_score"))
    away_ft = _to_int(row.get("away_score"))

    home_odd = _to_float(row.get("home_odd"))
    draw_odd = _to_float(row.get("draw_odd"))
    away_odd = _to_float(row.get("away_odd"))
    over_odd = _to_float(row.get("over_25_odd"))
    under_odd = _to_float(row.get("under_25_odd"))

    bm_1x2 = (row.get("bookmaker_1x2") or "").strip() or "BetExplorer"
    bm_ou = (row.get("bookmaker_over_under_25") or "").strip() or "BetExplorer"

    odds_1x2: list[Odds1X2] = []
    odds_ou: list[OddsOU] = []
    home_exp = away_exp = None
    selected_1x2 = selected_ou = None

    if home_odd and draw_odd and away_odd:
        odds_1x2 = [Odds1X2(bookmaker=bm_1x2, home=home_odd, draw=draw_odd, away=away_odd)]
    if over_odd and under_odd:
        odds_ou = [OddsOU(bookmaker=bm_ou, line=2.5, over=over_odd, under=under_odd)]

    if odds_1x2 and odds_ou:
        try:
            home_exp, away_exp, selected_1x2, selected_ou = compute_xg(odds_1x2, odds_ou)
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            logger.debug("xG calc failed for %s: %s", match_id, exc)

    match_date = datetime.fromtimestamp(timestamp, UTC).strftime("%d.%m.%Y")
    match_row = MatchRow(
        match_id=match_id,
        match_date=match_date,
        home_team=home_team,
        away_team=away_team,
        home_ft=home_ft,
        away_ft=away_ft,
        match_path=(row.get("match_url") or "").strip(),
        timestamp_unix=timestamp,
        referee=None,
    )
    stats = MatchStats(match_id=match_id, available=False)
    return MatchFull(
        row=match_row,
        odds=MatchOdds(match_id=match_id, odds_1x2=odds_1x2, odds_ou=odds_ou),
        stats=stats,
        home_exp=home_exp,
        away_exp=away_exp,
        selected_1x2=selected_1x2,
        selected_ou=selected_ou,
    )


def load_matches(path: Path, info: LeagueFileInfo) -> tuple[list[MatchFull], dict[str, int]]:
    matches: list[MatchFull] = []
    counters = {
        "rows": 0,
        "skipped_no_score": 0,
        "skipped_invalid": 0,
        "missing_odds": 0,
    }
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED_COLUMNS.difference(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"{path.name} is missing required columns: {sorted(missing)}"
            )
        for row in reader:
            counters["rows"] += 1
            match = build_match(row, info)
            if match is None:
                counters["skipped_invalid"] += 1
                continue
            if match.row.home_ft is None or match.row.away_ft is None:
                counters["skipped_no_score"] += 1
                continue
            if match.selected_1x2 is None or match.selected_ou is None:
                counters["missing_odds"] += 1
            matches.append(match)
    matches.sort(key=lambda item: item.row.timestamp_unix or 0)
    return matches, counters


def import_csv_files(
    csv_paths: Iterable[str | Path],
    db_path: str | Path = DB_PATH,
    mode: str = "full",
) -> list[ImportSummary]:
    summaries: list[ImportSummary] = []
    config_index = _load_config_index()
    for csv_path in csv_paths:
        path = Path(csv_path)
        info = parse_file_info(path, config_index)
        if info is None:
            raise ValueError(f"Unsupported BetExplorer file name: {path.name}")
        matches, counters = load_matches(path, info)
        season = SeasonInfo(
            league_url=info.league_url,
            season_label=str(info.season_year),
            season_year=info.season_year,
            results_url=f"betexplorer://{path.name}",
            is_current=False,
        )
        stats = ingest_season(
            db_path=str(db_path),
            league_url=info.league_url,
            league_name=info.league,
            country=info.country,
            season=season,
            matches=matches,
            mode=mode,
        )
        summaries.append(
            ImportSummary(
                file=path.name,
                league=info.league,
                season=info.season_year,
                rows=counters["rows"],
                inserted=int(stats.get("inserted", 0) or 0),
                skipped_no_score=counters["skipped_no_score"],
                skipped_invalid=counters["skipped_invalid"],
                missing_odds=counters["missing_odds"],
                no_xg=int(stats.get("no_xg", 0) or 0),
                hist_updated=int(stats.get("hist_updated", 0) or 0),
            )
        )
    return summaries


def import_all(
    db_path: str | Path = DB_PATH,
    mode: str = "full",
    csv_dir: Path = CSV_DIR,
) -> list[ImportSummary]:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    paths = find_historical_csvs(csv_dir)
    if not paths:
        logger.warning("No BetExplorer historical CSVs found in %s", csv_dir)
        return []
    return import_csv_files(paths, db_path=db_path, mode=mode)
