"""
BetExplorer fixtures scraper.

Collects UPCOMING matches (not yet played) from the BetExplorer /fixtures/
page, fetches pre-match odds for each (reusing the same Bet365-priority and
lowest-margin-fallback selection logic as scraper.py), and writes to
csvs/betexplorer_{country}_{league}_{season}_fixtures.csv.

In addition to the standard 1X2 and Over/Under 2.5 markets collected by the
historical scraper, this module also collects the main Asian Handicap line
(the line with the most bookmakers offering it). For each match the CSV
gets `ah_line`, `home_ah_odd`, `away_ah_odd`, `bookmaker_ah`,
`bookmaker_ah_selection_reason`, `margin_ah`.

Output uses an extended column set; home_score and away_score are kept empty.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from scraper import (
    BASE_URL,
    CSV_COLUMNS,
    DEFAULT_CACHE_DIR,
    DEFAULT_OUTPUT_DIR,
    MatchInfo,
    OddsCandidate,
    absolute_url,
    base_output_row,
    build_logger,
    build_session,
    clean_text,
    closest_match_container,
    enrich_match_from_detail,
    fetch_json,
    fetch_new_odds_html,
    fetch_playwright_html,
    fetch_text,
    format_decimal,
    log_discovered_endpoints,
    margin_1x2,
    margin_two_way,
    match_id_from_url,
    normalize_match_date,
    parse_1x2_candidates,
    parse_ah_candidates_by_line,
    parse_ou_25_candidates,
    parse_teams,
    select_candidate,
    set_1x2_values,
    set_ou_values,
    slugify,
    timestamp_from_date_text,
    update_selection_stats,
)


FIXTURES_SUFFIX = "_fixtures.csv"

AH_EXTRA_COLUMNS = [
    "ah_line",
    "home_ah_odd",
    "away_ah_odd",
    "bookmaker_ah",
    "bookmaker_ah_selection_reason",
    "margin_ah",
]
COUNT_COLUMNS = [
    "bookmakers_count_1x2",
    "bookmakers_count_ou",
    "bookmakers_count_ah",
]
FIXTURES_CSV_COLUMNS = CSV_COLUMNS + AH_EXTRA_COLUMNS + COUNT_COLUMNS


# ============================================================== #
#  Filename helpers
# ============================================================== #

def fixtures_output_path(output_dir: Path, country: str, league: str, season: int) -> Path:
    filename = f"betexplorer_{slugify(country)}_{slugify(league)}_{season}{FIXTURES_SUFFIX}"
    return output_dir / filename


def _strip_betexplorer_suffix(path: str) -> str:
    for suffix in ("/fixtures", "/results"):
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


def _build_fixtures_url(season_url: str) -> str:
    """Derives the /fixtures/ URL from a season URL (with /results/ or no suffix)."""
    base = season_url.rstrip("/")
    base = re.sub(r"/(results|fixtures)$", "", base)
    return f"{base}/fixtures/"


# ============================================================== #
#  Fixtures discovery
# ============================================================== #

def extract_fixtures(
    session,
    season: int,
    fixtures_url: str,
    *,
    country: str,
    league: str,
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
) -> list[MatchInfo]:
    html = fetch_text(
        session,
        fixtures_url,
        cache_dir=cache_dir,
        use_cache=use_cache,
        refresh_cache=refresh_cache,
    )
    soup = BeautifulSoup(html, "html.parser")
    matches: dict[str, MatchInfo] = {}

    base_path = _strip_betexplorer_suffix(urlparse(fixtures_url).path.rstrip("/"))

    for anchor in soup.find_all("a", href=True):
        label = clean_text(anchor)
        href = absolute_url(anchor["href"])
        match_id = match_id_from_url(href)
        match_path = urlparse(href).path.rstrip("/")

        if not match_id or " - " not in label:
            continue
        if base_path and not match_path.startswith(base_path + "/"):
            continue

        home_team, away_team = parse_teams(label)
        if not home_team or not away_team:
            continue

        container = closest_match_container(anchor)
        container_text = clean_text(container)
        date_match = (
            re.search(r"\bToday\b|\bTomorrow\b|\bYesterday\b", container_text, re.I)
            or re.search(r"\d{1,2}\.\d{1,2}\.(?:\d{4})?", container_text)
        )
        raw_date = date_match.group(0) if date_match else ""
        match_date = normalize_match_date(raw_date, season) if raw_date else ""

        matches[match_id] = MatchInfo(
            timestamp=timestamp_from_date_text(raw_date, season),
            country=country,
            league=league,
            season=season,
            match_date=match_date,
            home_team=home_team,
            away_team=away_team,
            final_score="",
            home_score="",
            away_score="",
            match_url=href,
            match_id=match_id,
        )

    return list(matches.values())


# ============================================================== #
#  Asian Handicap helpers
# ============================================================== #

def fetch_ah_odds_html(
    session: requests.Session,
    match_id: str,
    referer: str,
    logger: logging.Logger,
) -> tuple[str, str]:
    """Fetches the AH bestOdds HTML fragment from BetExplorer's internal API."""
    for flag in ("1", "0"):
        endpoint = f"{BASE_URL}/match-odds/{match_id}/{flag}/ah/bestOdds/?lang=en"
        try:
            payload = fetch_json(session, endpoint, referer=referer)
        except (requests.RequestException, ValueError) as exc:
            logger.debug("AH API failed %s: %s", endpoint, exc)
            continue
        odds_html = str((payload or {}).get("odds", ""))
        if odds_html:
            return odds_html, endpoint
    return "", ""


def select_main_ah_line(
    candidates_by_line: dict[str, list[OddsCandidate]],
) -> tuple[str | None, list[OddsCandidate]]:
    """Picks the line with the most bookmakers (most liquid main market).

    Tie-break by smallest absolute value (closest to balanced line).
    """
    if not candidates_by_line:
        return None, []
    try:
        best_line = max(
            candidates_by_line.keys(),
            key=lambda line: (len(candidates_by_line[line]), -abs(float(line))),
        )
    except ValueError:
        # If the line strings can't be parsed as float, fall back to count only.
        best_line = max(candidates_by_line.keys(), key=lambda line: len(candidates_by_line[line]))
    return best_line, candidates_by_line[best_line]


STATUS_OK = "ok"
STATUS_LOW_LIQUIDITY = "skipped_low_liquidity"
STATUS_NO_ODDS = "no_odds"


def extract_fixture_row(
    session: requests.Session,
    match: MatchInfo,
    *,
    logger: logging.Logger,
    stats: dict[str, int],
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
    playwright_fallback: bool,
    min_bookmakers_1x2: int = 0,
) -> tuple[dict | None, str]:
    """
    Per-match odds extractor that also captures the bookmaker count for each
    market (1X2 / O/U 2.5 / AH).

    The 1X2 endpoint is hit FIRST. Three outcomes are possible:
    - "no_odds":            the 1X2 endpoint returned 0 candidates. Used by the
                            run_scrape loop as a stop signal (BetExplorer lists
                            fixtures chronologically, so several no_odds in a
                            row means we've crossed into matches the books
                            haven't priced yet).
    - "skipped_low_liquidity": the count is below ``min_bookmakers_1x2``.
    - "ok":                 the row was fully extracted.
    """
    # ---- 1X2 (gate) ----
    odds_html_1x2, endpoint_1x2 = fetch_new_odds_html(
        session, match.match_id, "1x2", match.match_url, logger,
    )
    if endpoint_1x2:
        logger.info("1x2 via API: %s", endpoint_1x2)
    candidates_1x2 = parse_1x2_candidates(odds_html_1x2 or "")

    if len(candidates_1x2) == 0:
        logger.info(
            "No odds for %s - %s (provavelmente jogo futuro sem mercado aberto)",
            match.home_team, match.away_team,
        )
        return None, STATUS_NO_ODDS

    if min_bookmakers_1x2 > 0 and len(candidates_1x2) < min_bookmakers_1x2:
        logger.info(
            "Skipping %s - %s: %d bookies em 1X2 (<%d)",
            match.home_team, match.away_team, len(candidates_1x2), min_bookmakers_1x2,
        )
        return None, STATUS_LOW_LIQUIDITY

    # ---- Detail page (only for liquid games) ----
    # Match-detail HTML is ALWAYS fetched fresh: it embeds the live score
    # and date, which the cache would otherwise freeze at the moment of the
    # first scrape. The /fixtures listing page caching above is fine — its
    # content is more stable.
    try:
        detail_html = fetch_text(
            session,
            match.match_url,
            cache_dir=None,
            use_cache=False,
            refresh_cache=False,
        )
    except requests.RequestException as exc:
        logger.warning("Match page failed %s: %s", match.match_url, exc)
        detail_html = ""

    if detail_html:
        match = enrich_match_from_detail(match, detail_html)
        log_discovered_endpoints(logger, match.match_id, detail_html)

    # Re-parse 1X2 from detail page only if API returned a partial result we want
    # to extend (not common; the API is usually authoritative). Playwright fallback
    # is intentionally NOT used here because by this point we already know we have
    # >= min_bookmakers_1x2 candidates from the API.

    row = base_output_row(match)
    for col in AH_EXTRA_COLUMNS + COUNT_COLUMNS:
        row.setdefault(col, "")
    row["bookmakers_count_1x2"] = str(len(candidates_1x2))
    selected, reason = select_candidate(candidates_1x2, margin_1x2)
    update_selection_stats(stats, reason)
    set_1x2_values(row, selected, reason)

    # ---- Over/Under 2.5 ----
    odds_html, endpoint = fetch_new_odds_html(session, match.match_id, "ou", match.match_url, logger)
    if endpoint:
        logger.info("Over/Under via API: %s", endpoint)
    candidates_ou = parse_ou_25_candidates(odds_html or detail_html)
    if not candidates_ou and playwright_fallback:
        candidates_ou = parse_ou_25_candidates(fetch_playwright_html(match.match_url + "#ou", logger))
    row["bookmakers_count_ou"] = str(len(candidates_ou))
    selected, reason = select_candidate(candidates_ou, margin_two_way)
    update_selection_stats(stats, reason)
    set_ou_values(row, selected, reason)

    # ---- AH (main line) ----
    odds_html, endpoint = fetch_ah_odds_html(session, match.match_id, match.match_url, logger)
    if endpoint:
        logger.info("AH via API: %s", endpoint)
    candidates_by_line = parse_ah_candidates_by_line(odds_html or "")
    if not candidates_by_line and playwright_fallback:
        candidates_by_line = parse_ah_candidates_by_line(
            fetch_playwright_html(match.match_url + "#ah", logger)
        )
    main_line, ah_candidates = select_main_ah_line(candidates_by_line)
    row["bookmakers_count_ah"] = str(len(ah_candidates))
    if not ah_candidates:
        update_selection_stats(stats, "not_available")
        row["bookmaker_ah_selection_reason"] = "not_available"
    else:
        selected, reason = select_candidate(ah_candidates, margin_two_way)
        update_selection_stats(stats, reason)
        row["bookmaker_ah_selection_reason"] = reason
        if selected:
            row["ah_line"] = main_line
            row["home_ah_odd"] = format_decimal(selected.odds[0])
            row["away_ah_odd"] = format_decimal(selected.odds[1])
            row["bookmaker_ah"] = selected.bookmaker
            row["margin_ah"] = format_decimal(selected.margin)

    return row, STATUS_OK


# ============================================================== #
#  CSV I/O
# ============================================================== #

def save_fixtures_csv(rows: list[dict], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIXTURES_CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            for col in FIXTURES_CSV_COLUMNS:
                row.setdefault(col, "")
            writer.writerow(row)


# ============================================================== #
#  Main scrape routine
# ============================================================== #

ProgressCallback = Callable[[int, int, str], None]


def run_scrape(
    *,
    country: str,
    league: str,
    fixtures_url: str,
    season: int,
    output_dir: Path,
    cache_dir: Path | None = None,
    use_cache: bool = False,
    refresh_cache: bool = False,
    playwright_fallback: bool = False,
    sleep: float = 1.0,
    max_matches: int | None = None,
    logger: logging.Logger | None = None,
    progress_callback: ProgressCallback | None = None,
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> Path:
    if logger is None:
        logger = build_logger()
    session = build_session()

    fixtures = extract_fixtures(
        session,
        season,
        fixtures_url,
        country=country,
        league=league,
        cache_dir=cache_dir,
        use_cache=use_cache,
        refresh_cache=refresh_cache,
    )
    logger.info("Fixtures discovered: %d", len(fixtures))
    if max_matches:
        fixtures = fixtures[:max_matches]
    if min_bookmakers_1x2 > 0:
        logger.info(
            "Liquidity gate ativa: pulando jogos com <%d bookies em 1X2",
            min_bookmakers_1x2,
        )
    if stop_after_no_odds > 0:
        logger.info(
            "Stop-after-no-odds ativo: encerra apos %d jogos consecutivos sem odds",
            stop_after_no_odds,
        )

    stats = {"bet365": 0, "fallback": 0, "not_available": 0}
    rows: list[dict] = []
    failures = 0
    skipped = 0
    no_odds_total = 0
    consecutive_no_odds = 0
    stopped_early = False
    processed_count = 0
    total = len(fixtures)

    for index, match in enumerate(fixtures, start=1):
        label = f"{match.home_team} - {match.away_team}"
        logger.info("Processing fixture %d/%d: %s", index, total, label)
        if progress_callback is not None:
            try:
                progress_callback(index, total, label)
            except Exception:  # noqa: BLE001 - never break the scrape because of UI glitches
                pass
        was_skipped = False
        was_no_odds = False
        try:
            row, status = extract_fixture_row(
                session,
                match,
                logger=logger,
                stats=stats,
                cache_dir=cache_dir,
                use_cache=use_cache,
                refresh_cache=refresh_cache,
                playwright_fallback=playwright_fallback,
                min_bookmakers_1x2=min_bookmakers_1x2,
            )
            if status == STATUS_NO_ODDS:
                no_odds_total += 1
                consecutive_no_odds += 1
                was_skipped = True
                was_no_odds = True
            elif status == STATUS_LOW_LIQUIDITY:
                skipped += 1
                was_skipped = True
                consecutive_no_odds = 0
            else:  # STATUS_OK
                if row is not None:
                    rows.append(row)
                consecutive_no_odds = 0
        except Exception as exc:  # noqa: BLE001
            failures += 1
            consecutive_no_odds = 0
            logger.warning("Fixture failed %s: %s", match.match_url, exc)

        processed_count = index

        if (
            stop_after_no_odds > 0
            and consecutive_no_odds >= stop_after_no_odds
        ):
            logger.info(
                "Encerrando varredura: %d jogos consecutivos sem odds — provavelmente "
                "entramos na zona de jogos futuros sem mercado aberto.",
                consecutive_no_odds,
            )
            stopped_early = True
            break

        # Skipped fixtures only spent 1 API call; sleep a fraction to stay polite but stay fast.
        time.sleep(sleep * 0.25 if was_skipped else sleep)

    # Defensive: ensure score columns stay empty for fixtures
    for row in rows:
        row["home_score"] = ""
        row["away_score"] = ""

    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = fixtures_output_path(output_dir, country, league, season)
    save_fixtures_csv(rows, output_path)
    logger.info("Fixtures CSV saved: %s", output_path)
    logger.info(
        "Fixtures processed: %d ok | %d skipped (low liquidity) | %d no_odds | %d failed | %d/%d examinados%s",
        len(rows), skipped, no_odds_total, failures, processed_count, total,
        " (parou cedo)" if stopped_early else "",
    )
    logger.info("Markets with Bet365: %d", stats["bet365"])
    logger.info("Markets with lowest-margin fallback: %d", stats["fallback"])
    logger.info("Markets not available: %d", stats["not_available"])
    return output_path


# ============================================================== #
#  Config-driven entry points
# ============================================================== #

def _load_league_config(country: str, league: str, config_path: Path) -> dict:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    for entry in data.get("leagues", []):
        if entry.get("country") == country and entry.get("league") == league:
            return entry
    raise ValueError(f"League not found in {config_path.name}: {country} / {league}")


def _resolve_fixtures_url_from_config(entry: dict) -> tuple[str, int]:
    current = entry.get("current_season")
    if current is None:
        raise ValueError(f"League entry has no current_season: {entry}")
    for season_cfg in entry.get("seasons", []):
        if int(season_cfg["season"]) == int(current):
            return _build_fixtures_url(season_cfg["url"]), int(current)
    raise ValueError(f"Could not find a current-season URL for {entry}")


def resolve_target_from_config(
    country: str,
    league: str,
    config_path: Path,
) -> tuple[str, int]:
    """Returns (fixtures_url, season) for the league's current season."""
    entry = _load_league_config(country, league, config_path)
    return _resolve_fixtures_url_from_config(entry)


def list_configured_leagues(config_path: Path) -> list[tuple[str, str, str, int]]:
    """Returns a list of (country, league, fixtures_url, season) for all leagues
    in the config that have a resolvable current season URL."""
    if not config_path.exists():
        return []
    data = json.loads(config_path.read_text(encoding="utf-8"))
    targets: list[tuple[str, str, str, int]] = []
    for entry in data.get("leagues", []):
        country = entry.get("country") or ""
        league = entry.get("league") or ""
        try:
            url, season = _resolve_fixtures_url_from_config(entry)
        except ValueError:
            continue
        targets.append((country, league, url, season))
    return targets


def scrape_all_leagues(
    *,
    config_path: Path,
    output_dir: Path,
    cache_dir: Path | None = None,
    use_cache: bool = False,
    refresh_cache: bool = False,
    playwright_fallback: bool = False,
    sleep: float = 1.0,
    max_matches: int | None = None,
    logger: logging.Logger | None = None,
    league_callback: Callable[[int, int, str], None] | None = None,
    match_callback: ProgressCallback | None = None,
    min_bookmakers_1x2: int = 0,
    stop_after_no_odds: int = 3,
) -> list[dict]:
    """Scrapes fixtures for every configured league.

    Returns a list of {league, path, status, error?} dicts.
    """
    if logger is None:
        logger = build_logger()
    targets = list_configured_leagues(config_path)
    results: list[dict] = []
    total = len(targets)
    for idx, (country, league, url, season) in enumerate(targets, start=1):
        label = f"{country} - {league}"
        if league_callback is not None:
            try:
                league_callback(idx, total, label)
            except Exception:  # noqa: BLE001
                pass
        try:
            path = run_scrape(
                country=country,
                league=league,
                fixtures_url=url,
                season=season,
                output_dir=output_dir,
                cache_dir=cache_dir,
                use_cache=use_cache,
                refresh_cache=refresh_cache,
                playwright_fallback=playwright_fallback,
                sleep=sleep,
                max_matches=max_matches,
                logger=logger,
                progress_callback=match_callback,
                min_bookmakers_1x2=min_bookmakers_1x2,
                stop_after_no_odds=stop_after_no_odds,
            )
            results.append({"league": label, "path": str(path), "status": "ok"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("League scrape failed %s: %s", label, exc)
            results.append({"league": label, "path": None, "status": "error", "error": str(exc)})
    return results


# ============================================================== #
#  CLI
# ============================================================== #

def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape BetExplorer fixtures (upcoming matches).")
    parser.add_argument("--country", default=None)
    parser.add_argument("--league", default=None)
    parser.add_argument("--all-leagues", action="store_true",
                        help="Scrape every league in leagues_config.json.")
    parser.add_argument(
        "--fixtures-url",
        default=None,
        help="Optional explicit URL ending in /fixtures/. Resolved from leagues_config.json when omitted.",
    )
    parser.add_argument("--season", type=int, default=None)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR)
    parser.add_argument("--use-cache", action="store_true")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--playwright-fallback", action="store_true")
    parser.add_argument("--sleep", type=float, default=1.0)
    parser.add_argument("--max-matches", type=int, default=None)
    parser.add_argument("--config", default="leagues_config.json")
    parser.add_argument(
        "--min-books-1x2",
        type=int,
        default=0,
        help="Pula jogos com menos de N bookies no 1X2 (default 0 = sem filtro).",
    )
    parser.add_argument(
        "--stop-after-no-odds",
        type=int,
        default=3,
        help=(
            "Encerra a varredura apos N jogos consecutivos sem nenhuma odd 1X2 "
            "(default 3). BetExplorer lista jogos em ordem cronologica, entao "
            "muitos no_odds seguidos = entramos em jogos sem mercado aberto. "
            "Use 0 para desligar."
        ),
    )
    args = parser.parse_args()

    if args.all_leagues:
        results = scrape_all_leagues(
            config_path=Path(args.config),
            output_dir=Path(args.output_dir),
            cache_dir=Path(args.cache_dir) if args.use_cache else None,
            use_cache=args.use_cache,
            refresh_cache=args.refresh_cache,
            playwright_fallback=args.playwright_fallback,
            sleep=args.sleep,
            max_matches=args.max_matches,
            min_bookmakers_1x2=args.min_books_1x2,
            stop_after_no_odds=args.stop_after_no_odds,
        )
        for r in results:
            print(f"  {r['league']}: {r['status']} -> {r.get('path') or r.get('error')}")
        return

    if not args.country or not args.league:
        parser.error("Either pass --all-leagues or both --country and --league.")

    fixtures_url = args.fixtures_url
    season = args.season
    if fixtures_url is None or season is None:
        url_from_cfg, season_from_cfg = resolve_target_from_config(
            args.country, args.league, Path(args.config)
        )
        if fixtures_url is None:
            fixtures_url = url_from_cfg
        if season is None:
            season = season_from_cfg

    run_scrape(
        country=args.country,
        league=args.league,
        fixtures_url=fixtures_url,
        season=season,
        output_dir=Path(args.output_dir),
        cache_dir=Path(args.cache_dir) if args.use_cache else None,
        use_cache=args.use_cache,
        refresh_cache=args.refresh_cache,
        playwright_fallback=args.playwright_fallback,
        sleep=args.sleep,
        max_matches=args.max_matches,
        min_bookmakers_1x2=args.min_books_1x2,
        stop_after_no_odds=args.stop_after_no_odds,
    )


if __name__ == "__main__":
    main()
