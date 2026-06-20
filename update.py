from __future__ import annotations

import argparse
from pathlib import Path

from update_manager import (
    CONFIG_PATH,
    get_current_season,
    load_config,
    normalize_config,
    reports_to_dicts,
    update_selected,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Update configured BetExplorer CSVs.")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--country", default=None)
    parser.add_argument("--league", default=None)
    parser.add_argument("--season", action="append", type=int)
    parser.add_argument("--output-dir", default="csvs")
    parser.add_argument("--cache-dir", default="raw_html")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--force-existing", action="store_true")
    parser.add_argument("--sleep", type=float, default=1.0)
    parser.add_argument("--playwright-fallback", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = normalize_config(load_config(Path(args.config)))
    selected = []

    for league in config.get("leagues", []):
        if args.country and league.get("country", "").lower() != args.country.lower():
            continue
        if args.league and league.get("league", "").lower() != args.league.lower():
            continue

        current_season = get_current_season(league)
        for season_config in league.get("seasons", []):
            season = int(season_config["season"])
            if args.season and season not in args.season:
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

    reports = update_selected(
        selected,
        output_dir=Path(args.output_dir),
        cache_dir=Path(args.cache_dir),
        use_cache=not args.no_cache,
        refresh_cache=args.refresh_cache,
        force_existing=args.force_existing,
        sleep=args.sleep,
        playwright_fallback=args.playwright_fallback,
    )

    for report in reports_to_dicts(reports):
        print(report)


if __name__ == "__main__":
    main()
