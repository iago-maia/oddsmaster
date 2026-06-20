"""
BetExplorer football scraper.

Internal endpoints found in the public BetExplorer JavaScript on 2026-06-08:
- /gres/ajax/betting-type-tabs.php?... returns available market tabs.
- /gres/ajax/match-content.php?... returns match components.
- /match-odds/{match_id}/{1|0}/{bet_type}/bestOdds/?lang=en returns JSON with
  HTML odds for 1x2 and over/under.
- /match-odds-old/{match_id}/{1|0}/{bet_type}/{0|1}/{lang}/ returns JSON with
  HTML odds for older market layouts. It was verified during discovery, but
  Asian Handicap is intentionally not collected in the current CSV layout.

The scraper uses those internal endpoints first. League and match metadata are
parsed from static HTML. If an odds endpoint is unavailable, it tries HTML
parsing and can optionally use Playwright as the last fallback.
"""

from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup


BASE_URL = "https://www.betexplorer.com"
DEFAULT_OUTPUT_DIR = "csvs"
DEFAULT_CACHE_DIR = "raw_html"

CSV_COLUMNS = [
    "timestamp",
    "country",
    "league",
    "season",
    "match_date",
    "home_team",
    "away_team",
    "home_score",
    "away_score",
    "home_odd",
    "draw_odd",
    "away_odd",
    "over_25_odd",
    "under_25_odd",
    "bookmaker_1x2",
    "bookmaker_1x2_selection_reason",
    "margin_1x2",
    "bookmaker_over_under_25",
    "bookmaker_over_under_25_selection_reason",
    "margin_over_under_25",
    "match_url",
    "match_id",
]


@dataclass
class MatchInfo:
    timestamp: str
    country: str
    league: str
    season: int
    match_date: str
    home_team: str
    away_team: str
    final_score: str
    home_score: str
    away_score: str
    match_url: str
    match_id: str


@dataclass
class OddsCandidate:
    bookmaker: str
    odds: tuple[float, ...]
    line: str | None = None
    margin: float | None = None


def build_logger() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger("betexplorer")


def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "get_text"):
        value = value.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", str(value).replace("\xa0", " ")).strip()


def absolute_url(href: str) -> str:
    return urljoin(BASE_URL, href.split("#", 1)[0])


def cache_path_for(url: str, cache_dir: Path) -> Path:
    parsed = urlparse(url)
    readable = re.sub(r"[^A-Za-z0-9]+", "_", parsed.path.strip("/"))[:120] or "home"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"{readable}_{digest}.html"


def fetch_text(
    session: requests.Session,
    url: str,
    *,
    referer: str | None = None,
    cache_dir: Path | None = None,
    use_cache: bool = False,
    refresh_cache: bool = False,
    timeout: int = 30,
) -> str:
    cache_file = cache_path_for(url, cache_dir) if cache_dir else None
    if use_cache and cache_file and cache_file.exists() and not refresh_cache:
        return cache_file.read_text(encoding="utf-8", errors="ignore")

    headers = {}
    if referer:
        headers["Referer"] = referer

    response = session.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    response.encoding = response.encoding or "utf-8"
    text = response.text

    if use_cache and cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(text, encoding="utf-8")

    return text


def fetch_json(
    session: requests.Session,
    url: str,
    *,
    referer: str,
    timeout: int = 30,
) -> dict[str, Any] | None:
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": referer,
        "X-Requested-With": "XMLHttpRequest",
    }
    response = session.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def infer_current_season(html: str, fallback: int | None = None) -> int:
    soup = BeautifulSoup(html, "html.parser")
    text = clean_text(soup.find("h1")) or clean_text(soup.find("title"))
    match = re.search(r"\b(20\d{2})\b", text)
    if match:
        return int(match.group(1))
    return fallback or date.today().year


def normalize_match_date(raw_value: str, season: int) -> str:
    value = clean_text(raw_value)
    if not value:
        return ""

    if value.lower() == "today":
        return date.today().isoformat()
    if value.lower() == "yesterday":
        return (date.today() - timedelta(days=1)).isoformat()

    iso_match = re.search(r"\d{4}-\d{2}-\d{2}", value)
    if iso_match:
        return iso_match.group(0)

    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", value)
    if match:
        day, month, year = map(int, match.groups())
        return date(year, month, day).isoformat()

    match = re.search(r"(\d{1,2})\.(\d{1,2})\.", value)
    if match:
        day, month = map(int, match.groups())
        return date(int(season), month, day).isoformat()

    return value


def timestamp_from_datetime(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return str(int(value.timestamp()))


def parse_match_datetime(raw_value: str, season: int) -> datetime | None:
    value = clean_text(raw_value)
    if not value:
        return None

    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)
    except ValueError:
        pass

    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(?:(\d{4}))?", value)
    if match:
        day = int(match.group(1))
        month = int(match.group(2))
        year = int(match.group(3) or season)
        return datetime(year, month, day)

    return None


def timestamp_from_date_text(raw_value: str, season: int) -> str:
    parsed = parse_match_datetime(raw_value, season)
    return timestamp_from_datetime(parsed)


def datetime_from_data_dt(data_dt: str) -> datetime | None:
    try:
        parts = [int(part) for part in data_dt.split(",")]
    except ValueError:
        return None
    if len(parts) < 3:
        return None
    day, month, year = parts[:3]
    hour = parts[3] if len(parts) > 3 else 0
    minute = parts[4] if len(parts) > 4 else 0
    return datetime(year, month, day, hour, minute)


def extract_score(text: str) -> tuple[str, str, str]:
    match = re.search(r"(?<!\d)(\d+)\s*:\s*(\d+)(?!\d)", text)
    if not match:
        return "", "", ""
    home, away = match.groups()
    return f"{home}:{away}", home, away


def match_id_from_url(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    match = re.search(r"/([A-Za-z0-9]{8})$", path)
    return match.group(1) if match else ""


def parse_teams(label: str) -> tuple[str, str]:
    for separator in (" - ", " – ", " v ", " vs "):
        if separator in label:
            home, away = label.split(separator, 1)
            return clean_text(home), clean_text(away)
    return clean_text(label), ""


def closest_match_container(link: Any) -> Any:
    for tag_name in ("tr", "li", "tbody", "div"):
        parent = link.find_parent(tag_name)
        if parent is not None:
            return parent
    return link.parent or link


def resolve_results_url(
    session: requests.Session,
    url: str,
    *,
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
) -> str:
    if "/results/" in url:
        return url

    fallback_url = url.rstrip("/") + "/results/"
    base_path = urlparse(url).path.rstrip("/")

    try:
        html = fetch_text(
            session,
            url,
            cache_dir=cache_dir,
            use_cache=use_cache,
            refresh_cache=refresh_cache,
        )
    except requests.RequestException:
        return fallback_url

    soup = BeautifulSoup(html, "html.parser")
    for anchor in soup.find_all("a", href=True):
        text = clean_text(anchor)
        href = anchor["href"]
        candidate = absolute_url(href)
        candidate_path = urlparse(candidate).path.rstrip("/")
        if text.lower() != "results" and not candidate_path.endswith("/results"):
            continue
        if candidate_path.startswith(base_path) and candidate_path.endswith("/results"):
            return candidate

    return fallback_url


def discover_season_urls(
    session: requests.Session,
    league_url: str,
    *,
    current_season: int | None,
    previous_seasons: int,
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
) -> list[tuple[int, str]]:
    html = fetch_text(
        session,
        league_url,
        cache_dir=cache_dir,
        use_cache=use_cache,
        refresh_cache=refresh_cache,
    )
    inferred_current = current_season or infer_current_season(html)
    wanted = [inferred_current - offset for offset in range(previous_seasons + 1)]

    soup = BeautifulSoup(html, "html.parser")
    year_links: dict[int, str] = {inferred_current: league_url}

    for anchor in soup.find_all("a", href=True):
        year_text = clean_text(anchor)
        if re.fullmatch(r"20\d{2}", year_text):
            year_links[int(year_text)] = absolute_url(anchor["href"])

    seasons: list[tuple[int, str]] = []
    for year in wanted:
        url = year_links.get(year)
        if not url:
            continue
        seasons.append(
            (
                year,
                resolve_results_url(
                    session,
                    url,
                    cache_dir=cache_dir,
                    use_cache=use_cache,
                    refresh_cache=refresh_cache,
                ),
            )
        )

    return seasons


def extract_matches_from_season(
    session: requests.Session,
    season: int,
    season_url: str,
    *,
    country: str,
    league: str,
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
) -> list[MatchInfo]:
    html = fetch_text(
        session,
        season_url,
        cache_dir=cache_dir,
        use_cache=use_cache,
        refresh_cache=refresh_cache,
    )
    soup = BeautifulSoup(html, "html.parser")
    matches: dict[str, MatchInfo] = {}
    season_path = urlparse(season_url).path.rstrip("/")
    if season_path.endswith("/results"):
        season_path = season_path[: -len("/results")]

    for anchor in soup.find_all("a", href=True):
        label = clean_text(anchor)
        href = absolute_url(anchor["href"])
        match_id = match_id_from_url(href)
        match_path = urlparse(href).path.rstrip("/")

        if not match_id or " - " not in label:
            continue
        if season_path and not match_path.startswith(season_path + "/"):
            continue

        home_team, away_team = parse_teams(label)
        if not home_team or not away_team:
            continue

        container = closest_match_container(anchor)
        container_text = clean_text(container)
        final_score, home_score, away_score = extract_score(container_text)

        date_match = (
            re.search(r"\bToday\b|\bYesterday\b", container_text, re.I)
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
            final_score=final_score,
            home_score=home_score,
            away_score=away_score,
            match_url=href,
            match_id=match_id,
        )

    return list(matches.values())


def parse_json_ld_objects(soup: BeautifulSoup) -> Iterable[dict[str, Any]]:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    yield item
        elif isinstance(payload, dict):
            yield payload


def enrich_match_from_detail(match: MatchInfo, detail_html: str) -> MatchInfo:
    soup = BeautifulSoup(detail_html, "html.parser")
    values = match.__dict__.copy()

    for obj in parse_json_ld_objects(soup):
        if obj.get("@type") != "SportsEvent":
            continue
        start_date = str(obj.get("startDate", ""))
        values["match_date"] = normalize_match_date(start_date, match.season)
        values["timestamp"] = timestamp_from_datetime(parse_match_datetime(start_date, match.season)) or values.get(
            "timestamp", ""
        )
        values["home_team"] = clean_text((obj.get("homeTeam") or {}).get("name")) or match.home_team
        values["away_team"] = clean_text((obj.get("awayTeam") or {}).get("name")) or match.away_team
        organizer = (obj.get("organizer") or {}).get("name")
        if organizer:
            values["league"] = clean_text(organizer)

    score_node = soup.select_one("#js-score")
    final_score, home_score, away_score = extract_score(clean_text(score_node))
    if final_score:
        values["final_score"] = final_score
        values["home_score"] = home_score
        values["away_score"] = away_score

    date_node = soup.select_one("#match-date")
    if date_node and date_node.get("data-dt"):
        parsed = datetime_from_data_dt(date_node["data-dt"])
        if parsed:
            day, month, year = parsed.day, parsed.month, parsed.year
            values["match_date"] = date(year, month, day).isoformat()
            values["timestamp"] = timestamp_from_datetime(parsed)

    return MatchInfo(**values)


def extract_match_load_tabs(detail_html: str) -> list[Any]:
    match = re.search(r"match_load_tabs\((.*?)\);", detail_html, flags=re.S)
    if not match:
        return []
    raw_args = match.group(1).replace("true", "True").replace("false", "False")
    try:
        parsed = ast.literal_eval(f"[{raw_args}]")
    except (ValueError, SyntaxError):
        return []
    return list(parsed)


def log_discovered_endpoints(logger: logging.Logger, match_id: str, detail_html: str) -> None:
    args = extract_match_load_tabs(detail_html)
    if args:
        logger.info(
            "API discovery for %s: match_load_tabs found; odds endpoints will use /match-odds",
            match_id,
        )
        return
    logger.info("API discovery for %s: match_load_tabs not found; using odds endpoint fallback probes", match_id)


def normalize_betexplorer_fragment(html: str) -> str:
    # BetExplorer sometimes emits attributes without a separating space.
    html = re.sub(r'""\s+', '" ', html)
    html = re.sub(r'(?<=")(data-[A-Za-z0-9_-]+=)', r" \1", html)
    html = re.sub(r"(?<=')\s*(data-[A-Za-z0-9_-]+=)", r" \1", html)
    return html


def parse_decimal(raw: Any) -> float | None:
    if raw is None:
        return None
    text = clean_text(raw).replace(",", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    if value <= 1.0:
        return None
    return value


def format_decimal(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.6f}".rstrip("0").rstrip(".")


def format_line(value: str | float | None) -> str:
    if value is None:
        return ""
    number = parse_decimal(str(value).lstrip("+")) if not str(value).startswith("-") else None
    try:
        number = float(str(value).replace(",", "."))
    except ValueError:
        return clean_text(value)
    return f"{number:.2f}".rstrip("0").rstrip(".")


def bookmaker_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def is_bet365(name: str) -> bool:
    return "bet365" in bookmaker_key(name)


def extract_bookmaker_name(row: Any, cells: list[Any]) -> str:
    for cell in cells:
        value = cell.get("data-bookie")
        if value:
            return clean_text(value)

    for anchor in row.find_all("a"):
        text = clean_text(anchor)
        if text and not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
            return text

    title_node = row.find(attrs={"title": True})
    if title_node:
        return clean_text(title_node.get("title"))

    return ""


def valid_odd_cells(row: Any) -> list[Any]:
    cells = []
    for cell in row.find_all(["td", "div"], attrs={"data-odd": True}):
        classes = set(cell.get("class") or [])
        if "inactive" in classes or "h-display-none" in classes:
            continue
        odd = parse_decimal(cell.get("data-odd"))
        if odd is not None:
            cells.append(cell)
    return cells


def table_headers(table: Any) -> list[str]:
    return [clean_text(th).lower() for th in table.find_all("th")]


def find_1x2_tables(soup: BeautifulSoup) -> list[Any]:
    tables = []
    for table in soup.find_all("table"):
        headers = table_headers(table)
        if {"1", "x", "2"}.issubset(set(headers)):
            tables.append(table)
    return tables


def find_ou_25_tables(soup: BeautifulSoup) -> list[Any]:
    tables = []
    for table in soup.find_all("table"):
        line = table.get("data-handicap")
        try:
            if line is not None and abs(float(line) - 2.5) < 0.001:
                tables.append(table)
        except ValueError:
            continue
    return tables


def line_from_hcp(value: str) -> str:
    match = re.search(r"E-\d+-\d+-\d+-(-?\d+(?:\.\d+)?)-\d+$", value or "")
    if not match:
        return ""
    return format_line(match.group(1))


def ah_line_for_table(table: Any) -> str:
    if table.get("data-handicap") is not None:
        return format_line(table.get("data-handicap"))
    first_cell = table.find(attrs={"data-hcp": True})
    if first_cell:
        return line_from_hcp(first_cell.get("data-hcp", ""))
    return ""


def find_ah_tables(soup: BeautifulSoup) -> list[Any]:
    tables = []
    for table in soup.find_all("table"):
        headers = table_headers(table)
        if "handicap" in headers and {"1", "2"}.issubset(set(headers)):
            tables.append(table)
    return tables


def candidates_from_table(table: Any, expected_odds: int, line: str | None = None) -> list[OddsCandidate]:
    candidates: list[OddsCandidate] = []
    for row in table.find_all("tr"):
        if not row.get("data-bid"):
            continue
        cells = valid_odd_cells(row)
        if len(cells) < expected_odds:
            continue
        odds = tuple(parse_decimal(cell.get("data-odd")) for cell in cells[:expected_odds])
        if any(odd is None for odd in odds):
            continue
        bookmaker = extract_bookmaker_name(row, cells)
        if not bookmaker:
            continue
        candidates.append(OddsCandidate(bookmaker=bookmaker, odds=odds, line=line))
    return candidates


def parse_1x2_candidates(odds_html: str) -> list[OddsCandidate]:
    soup = BeautifulSoup(normalize_betexplorer_fragment(odds_html), "html.parser")
    candidates: list[OddsCandidate] = []
    for table in find_1x2_tables(soup):
        candidates.extend(candidates_from_table(table, 3))
    return candidates


def parse_ou_25_candidates(odds_html: str) -> list[OddsCandidate]:
    soup = BeautifulSoup(normalize_betexplorer_fragment(odds_html), "html.parser")
    candidates: list[OddsCandidate] = []
    for table in find_ou_25_tables(soup):
        candidates.extend(candidates_from_table(table, 2, line="2.5"))
    return candidates


def parse_ah_candidates_by_line(odds_html: str) -> dict[str, list[OddsCandidate]]:
    soup = BeautifulSoup(normalize_betexplorer_fragment(odds_html), "html.parser")
    grouped: dict[str, list[OddsCandidate]] = {}
    for table in find_ah_tables(soup):
        line = ah_line_for_table(table)
        if not line:
            continue
        grouped.setdefault(line, []).extend(candidates_from_table(table, 2, line=line))
    return grouped


def margin_1x2(odds: tuple[float, ...]) -> float:
    return sum(1.0 / odd for odd in odds[:3]) - 1.0


def margin_two_way(odds: tuple[float, ...]) -> float:
    return (1.0 / odds[0]) + (1.0 / odds[1]) - 1.0


def select_candidate(
    candidates: list[OddsCandidate],
    margin_func: Callable[[tuple[float, ...]], float],
) -> tuple[OddsCandidate | None, str]:
    valid: list[OddsCandidate] = []
    for candidate in candidates:
        candidate.margin = margin_func(candidate.odds)
        if candidate.margin is not None:
            valid.append(candidate)

    if not valid:
        return None, "not_available"

    bet365_candidates = [candidate for candidate in valid if is_bet365(candidate.bookmaker)]
    if bet365_candidates:
        return min(bet365_candidates, key=lambda item: item.margin or 999), "bet365"

    return min(valid, key=lambda item: item.margin or 999), "lowest_margin_fallback"


def base_output_row(match: MatchInfo) -> dict[str, Any]:
    row = {column: "" for column in CSV_COLUMNS}
    row.update(
        {
            "timestamp": match.timestamp,
            "country": match.country,
            "league": match.league,
            "season": match.season,
            "match_date": match.match_date,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "home_score": match.home_score,
            "away_score": match.away_score,
            "match_url": match.match_url,
            "match_id": match.match_id,
        }
    )
    return row


def set_1x2_values(row: dict[str, Any], candidate: OddsCandidate | None, reason: str) -> None:
    row["bookmaker_1x2_selection_reason"] = reason
    if candidate:
        row["home_odd"], row["draw_odd"], row["away_odd"] = [format_decimal(odd) for odd in candidate.odds]
        row["bookmaker_1x2"] = candidate.bookmaker
        row["margin_1x2"] = format_decimal(candidate.margin)


def set_ou_values(row: dict[str, Any], candidate: OddsCandidate | None, reason: str) -> None:
    row["bookmaker_over_under_25_selection_reason"] = reason
    if candidate:
        row["over_25_odd"], row["under_25_odd"] = [format_decimal(odd) for odd in candidate.odds]
        row["bookmaker_over_under_25"] = candidate.bookmaker
        row["margin_over_under_25"] = format_decimal(candidate.margin)


def fetch_new_odds_html(
    session: requests.Session,
    match_id: str,
    bet_type: str,
    referer: str,
    logger: logging.Logger,
) -> tuple[str, str]:
    for flag in ("1", "0"):
        endpoint = f"{BASE_URL}/match-odds/{match_id}/{flag}/{bet_type}/bestOdds/?lang=en"
        try:
            payload = fetch_json(session, endpoint, referer=referer)
        except (requests.RequestException, ValueError) as exc:
            logger.debug("API failed %s: %s", endpoint, exc)
            continue
        odds_html = str((payload or {}).get("odds", ""))
        if odds_html:
            return odds_html, endpoint
    return "", ""


def fetch_old_odds_html(
    session: requests.Session,
    match_id: str,
    bet_type: str,
    referer: str,
    logger: logging.Logger,
) -> tuple[str, str]:
    for flag in ("1", "0"):
        for full_tabs in ("0", "1"):
            endpoint = f"{BASE_URL}/match-odds-old/{match_id}/{flag}/{bet_type}/{full_tabs}/en/"
            try:
                payload = fetch_json(session, endpoint, referer=referer)
            except (requests.RequestException, ValueError) as exc:
                logger.debug("API failed %s: %s", endpoint, exc)
                continue
            odds_html = str((payload or {}).get("odds", ""))
            if odds_html:
                return odds_html, endpoint
    return "", ""


def fetch_playwright_html(url: str, logger: logging.Logger) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.info("Playwright fallback skipped: package is not installed")
        return ""

    logger.info("Trying Playwright fallback for %s", url)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url, wait_until="networkidle", timeout=45000)
        html = page.content()
        browser.close()
    return html


def update_selection_stats(stats: dict[str, int], reason: str) -> None:
    if reason == "bet365":
        stats["bet365"] += 1
    elif reason == "lowest_margin_fallback":
        stats["fallback"] += 1
    elif reason == "not_available":
        stats["not_available"] += 1


def extract_odds_row_for_match(
    session: requests.Session,
    match: MatchInfo,
    *,
    logger: logging.Logger,
    stats: dict[str, int],
    cache_dir: Path | None,
    use_cache: bool,
    refresh_cache: bool,
    playwright_fallback: bool,
) -> dict[str, Any]:
    try:
        detail_html = fetch_text(
            session,
            match.match_url,
            cache_dir=cache_dir,
            use_cache=use_cache,
            refresh_cache=refresh_cache,
        )
    except requests.RequestException as exc:
        logger.warning("Match page failed %s: %s", match.match_url, exc)
        detail_html = ""

    if detail_html:
        match = enrich_match_from_detail(match, detail_html)
        log_discovered_endpoints(logger, match.match_id, detail_html)

    row = base_output_row(match)

    odds_html, endpoint = fetch_new_odds_html(session, match.match_id, "1x2", match.match_url, logger)
    if endpoint:
        logger.info("1x2 via API: %s", endpoint)
    candidates_1x2 = parse_1x2_candidates(odds_html or detail_html)
    if not candidates_1x2 and playwright_fallback:
        candidates_1x2 = parse_1x2_candidates(fetch_playwright_html(match.match_url, logger))
    selected, reason = select_candidate(candidates_1x2, margin_1x2)
    update_selection_stats(stats, reason)
    set_1x2_values(row, selected, reason)

    odds_html, endpoint = fetch_new_odds_html(session, match.match_id, "ou", match.match_url, logger)
    if endpoint:
        logger.info("Over/Under via API: %s", endpoint)
    candidates_ou = parse_ou_25_candidates(odds_html or detail_html)
    if not candidates_ou and playwright_fallback:
        candidates_ou = parse_ou_25_candidates(fetch_playwright_html(match.match_url + "#ou", logger))
    selected, reason = select_candidate(candidates_ou, margin_two_way)
    update_selection_stats(stats, reason)
    set_ou_values(row, selected, reason)

    return row


def save_csv(rows: list[dict[str, Any]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def slugify(value: str) -> str:
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", "_", value)
    return value.strip("_") or "league"


def season_output_path(output_dir: Path, country: str, league: str, season: int) -> Path:
    filename = f"betexplorer_{slugify(country)}_{slugify(league)}_{season}.csv"
    return output_dir / filename


def save_csvs_by_season(rows: list[dict[str, Any]], output_dir: Path, country: str, league: str) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    rows_by_season: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            season = int(row["season"])
        except (TypeError, ValueError):
            continue
        rows_by_season.setdefault(season, []).append(row)

    for season, season_rows in sorted(rows_by_season.items()):
        output_path = season_output_path(output_dir, country, league, season)
        save_csv(season_rows, output_path)
        saved_paths.append(output_path)

    return saved_paths


def run_scraper(args: argparse.Namespace) -> None:
    logger = build_logger()
    session = build_session()
    cache_dir = Path(args.cache_dir) if args.use_cache else None

    if args.season_url:
        seasons = [
            (
                args.current_season - index if args.current_season else date.today().year - index,
                resolve_results_url(
                    session,
                    url,
                    cache_dir=cache_dir,
                    use_cache=args.use_cache,
                    refresh_cache=args.refresh_cache,
                ),
            )
            for index, url in enumerate(args.season_url)
        ]
    else:
        seasons = discover_season_urls(
            session,
            args.league_url,
            current_season=args.current_season,
            previous_seasons=args.previous_seasons,
            cache_dir=cache_dir,
            use_cache=args.use_cache,
            refresh_cache=args.refresh_cache,
        )

    logger.info("Season pages selected: %s", seasons)
    all_matches: list[MatchInfo] = []

    for season, season_url in seasons:
        matches = extract_matches_from_season(
            session,
            season,
            season_url,
            country=args.country,
            league=args.league,
            cache_dir=cache_dir,
            use_cache=args.use_cache,
            refresh_cache=args.refresh_cache,
        )
        logger.info("Season %s: %s matches found", season, len(matches))
        all_matches.extend(matches)

    if args.max_matches:
        all_matches = all_matches[: args.max_matches]

    stats = {"bet365": 0, "fallback": 0, "not_available": 0}
    rows: list[dict[str, Any]] = []
    failures = 0

    for index, match in enumerate(all_matches, start=1):
        logger.info("Processing %s/%s: %s - %s", index, len(all_matches), match.home_team, match.away_team)
        try:
            rows.append(
                extract_odds_row_for_match(
                    session,
                    match,
                    logger=logger,
                    stats=stats,
                    cache_dir=cache_dir,
                    use_cache=args.use_cache,
                    refresh_cache=args.refresh_cache,
                    playwright_fallback=args.playwright_fallback,
                )
            )
        except Exception as exc:  # noqa: BLE001 - log and keep the scrape moving.
            failures += 1
            logger.warning("Match failed %s: %s", match.match_url, exc)
        time.sleep(args.sleep)

    output_paths = save_csvs_by_season(rows, Path(args.output_dir), args.country, args.league)

    logger.info("CSV folder: %s", args.output_dir)
    for output_path in output_paths:
        logger.info("CSV saved: %s", output_path)
    logger.info("Matches found: %s", len(all_matches))
    logger.info("Matches processed: %s", len(all_matches) - failures)
    logger.info("Matches failed: %s", failures)
    logger.info("Markets with Bet365: %s", stats["bet365"])
    logger.info("Markets with lowest-margin fallback: %s", stats["fallback"])
    logger.info("Markets not available: %s", stats["not_available"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape BetExplorer matches and odds into one CSV.")
    parser.add_argument("--league-url", default="https://www.betexplorer.com/football/brazil/serie-b/results/")
    parser.add_argument("--country", default="Brazil")
    parser.add_argument("--league", default="Serie B")
    parser.add_argument("--current-season", type=int, default=None)
    parser.add_argument("--previous-seasons", type=int, default=3)
    parser.add_argument("--season-url", action="append", help="Optional explicit season URL; repeat as needed.")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--sleep", type=float, default=1.0)
    parser.add_argument("--max-matches", type=int, default=None, help="Optional limit for testing.")
    parser.add_argument("--use-cache", action="store_true", help="Cache HTML pages in raw_html/.")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR)
    parser.add_argument("--playwright-fallback", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    run_scraper(parse_args())
