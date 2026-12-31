"""
日次グローバル洪水トラッカー エントリーポイント。
Route A (GDACS 0トークン) + Route B (多言語ニュース -> Gemini最小抽出 -> 無料ジオコーダ)
-> Natural Earth 空間結合 -> 日次JSON出力
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.extractor import extract_flood_locations
from src.fetchers import fetch_all
from src.geocoder import FreeGeocoder
from src.spatial_matcher import NaturalEarthSpatialMatcher, ensure_natural_earth_shapefile

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def merge_and_deduplicate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_code: dict[str, dict[str, Any]] = {}
    for row in rows:
        code = row["adm1_code"]
        if code not in by_code:
            by_code[code] = {
                "location": row["location"],
                "adm1_code": code,
                "country": row["country"],
                "source_url": row["source_url"],
                "ne_iso_3166_2": row["ne_iso_3166_2"],
                "ne_admin1_name": row["ne_admin1_name"],
                "sources": [row["source_url"]],
            }
        else:
            existing = by_code[code]
            if row["source_url"] not in existing["sources"]:
                existing["sources"].append(row["source_url"])
            if row["location"] not in existing["location"] and len(existing["location"]) < 120:
                existing["location"] = f"{existing['location']}; {row['location']}"

    return sorted(by_code.values(), key=lambda x: (x["country"], x["adm1_code"]))


def run() -> None:
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_dir = Path("output") / today_str
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Natural Earth ポリゴンの準備と空間インデックス構築
    shp_path = ensure_natural_earth_shapefile("data")
    matcher = NaturalEarthSpatialMatcher(shp_path)

    # 2. 一次情報・多言語ニュース収集
    route_a_events, route_b_articles = fetch_all()

    matched_rows: list[dict[str, Any]] = []
    unmatched_rows: list[dict[str, Any]] = []

    # 3. Route A (ジオメトリ付きソース: 0トークンでそのまま空間結合)
    for ev in route_a_events:
        hits = matcher.match_geometry(ev["geometry"])
        if not hits:
            unmatched_rows.append({"route": ev["route"], "event": ev, "reason": "no_spatial_hit"})
            continue
        for h in hits:
            matched_rows.append({
                "location": ev["location"],
                "adm1_code": h["adm1_code"],
                "ne_iso_3166_2": h["ne_iso_3166_2"],
                "ne_admin1_name": h["ne_admin1_name"],
                "country": h["admin"] or ev["country"],
                "source_url": ev["source_url"],
            })

    # 4. Route B (テキスト系ソース: Gemini最小抽出 -> 無料ジオコーダ -> 空間結合)
    extracted = extract_flood_locations(route_b_articles)
    geocoder = FreeGeocoder(cache_path="data/geocode_cache.json")

    try:
        for item in extracted:
            geom = geocoder.geocode(item["location_query"], item["country"])
            if not geom:
                unmatched_rows.append({"route": "B_NEWS", "event": item, "reason": "geocode_failed"})
                continue

            hits = matcher.match_geometry(geom)
            if not hits:
                unmatched_rows.append({
                    "route": "B_NEWS",
                    "event": item,
                    "geometry": geom,
                    "reason": "no_spatial_hit",
                })
                continue

            for h in hits:
                matched_rows.append({
                    "location": item["location_query"],
                    "adm1_code": h["adm1_code"],
                    "ne_iso_3166_2": h["ne_iso_3166_2"],
                    "ne_admin1_name": h["ne_admin1_name"],
                    "country": h["admin"] or item["country"],
                    "source_url": item["source_url"],
                })
    finally:
        geocoder.save_cache()

    # 5. 重複排除とJSON書き出し
    final_records = merge_and_deduplicate(matched_rows)

    daily_path = out_dir / "floods.json"
    latest_path = Path("output/latest.json")
    unmatched_path = out_dir / "unmatched.json"

    daily_path.write_text(json.dumps(final_records, ensure_ascii=False, indent=2), encoding="utf-8")
    latest_path.write_text(json.dumps(final_records, ensure_ascii=False, indent=2), encoding="utf-8")
    unmatched_path.write_text(json.dumps(unmatched_rows, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info(
        "Done! Saved %d adm1 flood records to %s (unmatched: %d)",
        len(final_records),
        daily_path,
        len(unmatched_rows),
    )


if __name__ == "__main__":
    run()
