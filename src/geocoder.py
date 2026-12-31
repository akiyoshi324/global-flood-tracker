"""
無料ジオコーダモジュール (0トークン):
1. 永続JSONキャッシュ (data/geocode_cache.json)
2. OSM Nominatim API (1req/sec、座標取得)
3. Photon API (Komoot・無料フォールバック)
"""

from __future__ import annotations

import json
import logging
import time
import unicodedata
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

USER_AGENT = "GlobalFloodTracker/1.2 (https://github.com/your-org/global-flood-tracker)"
HEADERS = {"User-Agent": USER_AGENT}
TIMEOUT = 15


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).strip().lower()


class FreeGeocoder:
    def __init__(self, cache_path: str = "data/geocode_cache.json") -> None:
        self.cache_path = Path(cache_path)
        self.cache: dict[str, dict[str, Any] | None] = {}
        self._last_nominatim_ts: float = 0.0
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_path.exists():
            try:
                self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
                logger.info("Loaded geocode cache: %d entries", len(self.cache))
            except Exception as e:
                logger.warning("Failed to load geocode cache: %s", e)

    def save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps(self.cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _rate_limit_nominatim(self) -> None:
        elapsed = time.time() - self._last_nominatim_ts
        if elapsed < 1.1:
            time.sleep(1.1 - elapsed)
        self._last_nominatim_ts = time.time()

    def _query_nominatim(self, query: str) -> dict[str, Any] | None:
        self._rate_limit_nominatim()
        url = "https://nominatim.openstreetmap.org/search"
        params = {
            "q": query,
            "format": "jsonv2",
            "limit": 1,
            "polygon_geojson": 0,
        }
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code == 429:
                logger.warning("Nominatim rate limited. Sleeping 3s...")
                time.sleep(3.0)
                return None
            resp.raise_for_status()
            results = resp.json()
            if not results:
                return None
            top = results[0]
            lon, lat = float(top["lon"]), float(top["lat"])
            return {"type": "Point", "coordinates": [lon, lat]}
        except Exception as e:
            logger.debug("Nominatim error for '%s': %s", query, e)
            return None

    def _query_photon(self, query: str) -> dict[str, Any] | None:
        url = "https://photon.komoot.io/api/"
        params = {"q": query, "limit": 1}
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            features = resp.json().get("features", [])
            if not features:
                return None
            return features[0].get("geometry")
        except Exception as e:
            logger.debug("Photon error for '%s': %s", query, e)
            return None

    def geocode(self, location_query: str, country: str = "") -> dict[str, Any] | None:
        """地名文字列を GeoJSON Geometry (Point) へ変換する。"""
        full_query = location_query.strip()
        if country and _norm(country) not in _norm(full_query):
            full_query = f"{full_query}, {country.strip()}"

        cache_key = _norm(full_query)
        if cache_key in self.cache:
            return self.cache[cache_key]

        geom = self._query_nominatim(full_query)
        if geom is None:
            geom = self._query_photon(full_query)

        # 細かい市区町村でヒットしない場合、先頭要素を落として上位地名で再試行
        if geom is None and "," in full_query:
            broader = ",".join(p.strip() for p in full_query.split(",")[1:])
            if broader and _norm(broader) != _norm(country):
                geom = self._query_nominatim(broader) or self._query_photon(broader)

        self.cache[cache_key] = geom
        return geom
