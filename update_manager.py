from __future__ import annotations

import csv
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from scraper import (
    CSV_COLUMNS,
    DEFAULT_CACHE_DIR,
    DEFAULT_OUTPUT_DIR,
    build_logger,
    build_session,
    extract_matches_from_season,
    extract_odds_row_for_match,
    resolve_results_url,
    save_csv,
    season_output_path,
)


CONFIG_PATH = Path("leagues_config.json")


@dataclass
class SeasonConfig:
    season: int
    url: str


@dataclass
class LeagueConfig:
    country: str
    league: str
    seasons: list[SeasonConfig]
    current_season: int | None = None


@dataclass
class UpdateReport:
    country: str
    league: str
    season: int
    csv_path: str
    status: str
    matches_found: int
    rows_before: int
    rows_after: int
    processed: int
    failures: int
    message: str


def default_config() -> dict[str, Any]:
    return {
        "leagues": [
            {
                "country": "Brazil",
                "league": "Serie B",
                "current_season": 2026,
                "seasons": [
                    {
                        "season": 2026,
                        "url": "https://www.betexplorer.com/football/brazil/serie-b/results/",
                    },
                    {
                        "season": 2025,
                        "url": "https://www.betexplorer.com/football/brazil/serie-b-superbet-2025/",
                    },
                    {
                        "season": 2024,
                        "url": "https://www.betexplorer.com/football/brazil/serie-b-2024/",
                    },
                ],
            }
        ]
    }


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not path.exists():
        config = default_config()
        save_config(config, path)
        return config
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def save_config(config: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    config.setdefault("leagues", [])
    for league in config["leagues"]:
        league.setdefault("country", "")
        league.setdefault("league", "")
        league.setdefault("current_season", None)
        league.setdefault("seasons", [])
        league["seasons"] = sorted(
            league["seasons"],
            key=lambda item: int(item.get("season", 0)),
            reverse=True,
        )
    return config


def league_label(league: dict[str, Any]) -> str:
    return f"{league.get('country', '')} - {league.get('league', '')}".strip(" -")


def get_current_season(league: dict[str, Any]) -> int | None:
    if league.get("current_season"):
        return int(league["current_season"])
    seasons = [int(item["season"]) for item in league.get("seasons", []) if item.get("season")]
    return max(seasons) if seasons else None


def find_league(config: dict[str, Any], country: str, league_name: str) -> dict[str, Any] | None:
    for league in config.get("leagues", []):
        if league.get("country", "").lower() == country.lower() and league.get("league", "").lower() == league_name.lower():
            return league
    return None


def add_or_update_league(
    config: dict[str, Any],
    *,
    country: str,
    league_name: str,
    seasons: list[dict[str, Any]],
    current_season: int | None,
) -> dict[str, Any]:
    config = normalize_config(config)
    league = find_league(config, country, league_name)
    if league is None:
        league = {"country": country, "league": league_name, "seasons": []}
        config["leagues"].append(league)

    if current_season:
        league["current_season"] = current_season

    by_season = {int(item["season"]): item for item in league.get("seasons", [])}
    for season in seasons:
        by_season[int(season["season"])] = {
            "season": int(season["season"]),
            "url": season["url"].strip(),
        }
    league["seasons"] = sorted(by_season.values(), key=lambda item: int(item["season"]), reverse=True)

    return normalize_config(config)


def parse_season_links(text: str) -> list[dict[str, Any]]:
    seasons: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "," in line:
            season_text, url = line.split(",", 1)
        else:
            parts = line.split(maxsplit=1)
            if len(parts) != 2:
                raise ValueError(f"Invalid season line: {raw_line}")
            season_text, url = parts
        seasons.append({"season": int(season_text.strip()), "url": url.strip()})
    return seasons


def read_csv_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        return [normalize_row(row) for row in reader]


def normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {column: row.get(column, "") for column in CSV_COLUMNS}


def has_value(row: dict[str, Any], column: str) -> bool:
    value = row.get(column, "")
    return value is not None and str(value).strip() != ""


def row_needs_update(existing_row: dict[str, Any], latest_score_row: Any | None = None) -> bool:
    required_columns = [
        "home_score",
        "away_score",
        "home_odd",
        "draw_odd",
        "away_odd",
        "over_25_odd",
        "under_25_odd",
    ]
    if any(not has_value(existing_row, column) for column in required_columns):
        return True
    if existing_row.get("bookmaker_1x2_selection_reason") == "not_available":
        return True
    if existing_row.get("bookmaker_over_under_25_selection_reason") == "not_available":
        return True
    if latest_score_row and latest_score_row.home_score and latest_score_row.away_score:
        if existing_row.get("home_score") != latest_score_row.home_score:
            return True
        if existing_row.get("away_score") != latest_score_row.away_score:
            return True
    return False


def sort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(row: dict[str, Any]) -> tuple[int, str]:
        try:
            timestamp = int(float(row.get("timestamp") or 0))
        except ValueError:
            timestamp = 0
        return timestamp, row.get("match_id", "")

    return sorted(rows, key=key)


def csv_status_for_season(country: str, league: str, season: int, output_dir: Path = Path(DEFAULT_OUTPUT_DIR)) -> dict[str, Any]:
    path = season_output_path(output_dir, country, league, season)
    rows = read_csv_rows(path)
    return {
        "season": season,
        "csv_path": str(path),
        "exists": path.exists(),
        "rows": len(rows),
        "incomplete_rows": sum(row_needs_update(row) for row in rows),
    }


def update_season(
    *,
    country: str,
    league: str,
    season: int,
    url: str,
    current_season: int | None,
    output_dir: Path = Path(DEFAULT_OUTPUT_DIR),
    cache_dir: Path | None = Path(DEFAULT_CACHE_DIR),
    use_cache: bool = True,
    refresh_cache: bool = False,
    force_existing: bool = False,
    sleep: float = 1.0,
    playwright_fallback: bool = False,
    logger: logging.Logger | None = None,
) -> UpdateReport:
    logger = logger or build_logger()
    session = build_session()
    output_path = season_output_path(output_dir, country, league, season)
    existing_rows = read_csv_rows(output_path)
    existing_by_id = {row["match_id"]: row for row in existing_rows if row.get("match_id")}
    is_current = current_season is not None and int(season) == int(current_season)

    if output_path.exists() and not is_current and not force_existing:
        return UpdateReport(
            country=country,
            league=league,
            season=season,
            csv_path=str(output_path),
            status="skipped",
            matches_found=0,
            rows_before=len(existing_rows),
            rows_after=len(existing_rows),
            processed=0,
            failures=0,
            message="CSV already exists for a past season.",
        )

    try:
        season_url = resolve_results_url(
            session,
            url,
            cache_dir=cache_dir,
            use_cache=use_cache,
            refresh_cache=refresh_cache,
        )
        matches = extract_matches_from_season(
            session,
            season,
            season_url,
            country=country,
            league=league,
            cache_dir=cache_dir,
            use_cache=use_cache,
            refresh_cache=refresh_cache,
        )
    except requests.RequestException as exc:
        return UpdateReport(
            country=country,
            league=league,
            season=season,
            csv_path=str(output_path),
            status="failed",
            matches_found=0,
            rows_before=len(existing_rows),
            rows_after=len(existing_rows),
            processed=0,
            failures=1,
            message=str(exc),
        )

    if not output_path.exists() or force_existing:
        target_matches = matches
        mode = "created" if not output_path.exists() else "refreshed"
    elif is_current:
        target_matches = [
            match
            for match in matches
            if match.match_id not in existing_by_id or row_needs_update(existing_by_id[match.match_id], match)
        ]
        mode = "updated"
    else:
        target_matches = []
        mode = "skipped"

    stats = {"bet365": 0, "fallback": 0, "not_available": 0}
    processed = 0
    failures = 0

    for index, match in enumerate(target_matches, start=1):
        logger.info(
            "Updating %s %s (%s/%s): %s - %s",
            league,
            season,
            index,
            len(target_matches),
            match.home_team,
            match.away_team,
        )
        try:
            row = extract_odds_row_for_match(
                session,
                match,
                logger=logger,
                stats=stats,
                cache_dir=cache_dir,
                use_cache=use_cache,
                refresh_cache=refresh_cache,
                playwright_fallback=playwright_fallback,
            )
            existing_by_id[row["match_id"]] = row
            processed += 1
        except Exception as exc:  # noqa: BLE001 - keep the update moving.
            logger.warning("Failed match %s: %s", match.match_url, exc)
            failures += 1
        time.sleep(sleep)

    final_rows = sort_rows(list(existing_by_id.values()))
    if target_matches or not output_path.exists():
        save_csv(final_rows, output_path)

    if mode == "updated" and not target_matches:
        message = "No new or incomplete current-season matches found."
    else:
        message = (
            f"{mode}: processed={processed}, failures={failures}, "
            f"bet365_markets={stats['bet365']}, fallback_markets={stats['fallback']}, "
            f"not_available_markets={stats['not_available']}"
        )

    return UpdateReport(
        country=country,
        league=league,
        season=season,
        csv_path=str(output_path),
        status=mode,
        matches_found=len(matches),
        rows_before=len(existing_rows),
        rows_after=len(final_rows),
        processed=processed,
        failures=failures,
        message=message,
    )


def update_selected(
    selected: list[dict[str, Any]],
    *,
    output_dir: Path = Path(DEFAULT_OUTPUT_DIR),
    cache_dir: Path | None = Path(DEFAULT_CACHE_DIR),
    use_cache: bool = True,
    refresh_cache: bool = False,
    force_existing: bool = False,
    sleep: float = 1.0,
    playwright_fallback: bool = False,
    logger: logging.Logger | None = None,
) -> list[UpdateReport]:
    reports: list[UpdateReport] = []
    for item in selected:
        reports.append(
            update_season(
                country=item["country"],
                league=item["league"],
                season=int(item["season"]),
                url=item["url"],
                current_season=item.get("current_season"),
                output_dir=output_dir,
                cache_dir=cache_dir,
                use_cache=use_cache,
                refresh_cache=refresh_cache,
                force_existing=force_existing,
                sleep=sleep,
                playwright_fallback=playwright_fallback,
                logger=logger,
            )
        )
    return reports


def reports_to_dicts(reports: list[UpdateReport]) -> list[dict[str, Any]]:
    return [asdict(report) for report in reports]
