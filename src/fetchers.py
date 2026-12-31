"""
Route A (ジオメトリ付き・LLM不使用) と Route B (テキスト系・最小LLM抽出対象) の
一次情報・多言語ニュース収集モジュール。
"""

from __future__ import annotations

import logging
import os
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import requests

logger = logging.getLogger(__name__)

USER_AGENT = "GlobalFloodTracker/1.2 (+https://github.com/your-org/global-flood-tracker)"
HEADERS = {"User-Agent": USER_AGENT}
TIMEOUT = 25

# Google News RSS 用の多言語・多地域検索クエリ (直近1日)
GOOGLE_NEWS_QUERIES: list[tuple[str, str, str]] = [
    ('flood OR flooding OR "flash flood" when:1d', "en", "US"),
    ('flood OR flooding OR "flash flood" when:1d', "en-GB", "GB"),
    ('flood OR flooding OR "flash flood" when:1d', "en-AU", "AU"),
    ('flood OR flooding OR "flash flood" when:1d', "en-IN", "IN"),
    ("inundaciones OR inundación when:1d", "es", "ES"),
    ("inundaciones OR crecida OR huaico when:1d", "es-419", "PE"),
    ("enchentes OR alagamento OR inundação when:1d", "pt-BR", "BR"),
    ("inondations OR crue when:1d", "fr", "FR"),
    ('banjir OR "banjir rob" when:1d', "id", "ID"),
    ("alluvione OR esondazione when:1d", "it", "IT"),
    ("Hochwasser OR Überschwemmung when:1d", "de", "DE"),
    ("فيضانات OR سيول when:1d", "ar", "EG"),
    ("洪水 OR 浸水 OR 氾濫 when:1d", "ja", "JP"),
    ("น้ำท่วม when:1d", "th", "TH"),
    ("lũ lụt OR ngập lụt when:1d", "vi", "VN"),
]

# ReliefWeb 公式洪水・鉄砲水 RSS (認証不要)
RELIEFWEB_RSS_URLS: list[str] = [
    "https://reliefweb.int/updates/rss.xml?advanced-search=%28DT4611%29",  # Flood
    "https://reliefweb.int/updates/rss.xml?advanced-search=%28DT4624%29",  # Flash Flood
]

# GDELT Doc 2.0 API (共有IPで429になりやすいためデフォルト無効・環境変数 ENABLE_GDELT=true で有効化)
GDELT_QUERY = (
    '(flood OR flooding OR "flash flood" OR inundaciones OR enchentes '
    'OR inondations OR banjir OR alluvione)'
)


def fetch_gdacs_floods(days: int = 3) -> list[dict[str, Any]]:
    """
    Route A: GDACS RSS/GeoRSS から洪水 (FL) イベントを取得。
    座標 (lat, lon) や BBox ポリゴンをそのまま持つため LLM 不使用 (0トークン) で処理可能。
    """
    url = "https://www.gdacs.org/xml/rss_fl_7d.xml"
    events: list[dict[str, Any]] = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as e:
        logger.warning("GDACS fetch failed: %s", e)
        return events

    ns = {
        "geo": "http://www.w3.org/2003/01/geo/wgs84_pos#",
        "gdacs": "http://www.gdacs.org",
        "georss": "http://www.georss.org/georss",
    }

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        country = (item.findtext("gdacs:country", namespaces=ns) or "").strip()
        is_current = (item.findtext("gdacs:iscurrent", namespaces=ns) or "").strip().lower()
        to_date_str = (item.findtext("gdacs:todate", namespaces=ns) or "").strip()

        if is_current == "false" and to_date_str:
            try:
                parsed = datetime.strptime(to_date_str[:25], "%a, %d %b %Y %H:%M:%S").replace(
                    tzinfo=timezone.utc
                )
                if parsed < cutoff:
                    continue
            except ValueError:
                pass

        lat_str = item.findtext("geo:lat", namespaces=ns)
        lon_str = item.findtext("geo:long", namespaces=ns)
        bbox_str = item.findtext("gdacs:bbox", namespaces=ns)

        geom: dict[str, Any] | None = None
        if bbox_str:
            parts = bbox_str.split()
            if len(parts) == 4:
                try:
                    lon_min, lon_max, lat_min, lat_max = map(float, parts)
                    if abs(lon_max - lon_min) <= 8.0 and abs(lat_max - lat_min) <= 8.0:
                        geom = {
                            "type": "Polygon",
                            "coordinates": [[
                                [lon_min, lat_min],
                                [lon_max, lat_min],
                                [lon_max, lat_max],
                                [lon_min, lat_max],
                                [lon_min, lat_min],
                            ]],
                        }
                except ValueError:
                    pass

        if geom is None and lat_str and lon_str:
            try:
                geom = {
                    "type": "Point",
                    "coordinates": [float(lon_str), float(lat_str)],
                }
            except ValueError:
                continue

        if geom and link:
            events.append({
                "route": "A_GDACS",
                "location": title,
                "country": country or "Unknown",
                "source_url": link,
                "geometry": geom,
            })

    logger.info("Route A (GDACS): fetched %d events", len(events))
    return events


def fetch_reliefweb_reports(days: int = 2, limit: int = 60) -> list[dict[str, Any]]:
    """
    Route B: ReliefWeb から直近の洪水 (FL/FF) 報告書を取得。
    承認済み RELIEFWEB_APPNAME が設定されている場合のみ v2 API を使用し、
    それ以外は無駄な 403 を避けて直接公式 RSS フィードを取得する。
    """
    articles: list[dict[str, Any]] = []
    appname = os.getenv("RELIEFWEB_APPNAME", "").strip()

    if appname:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        v2_url = f"https://api.reliefweb.int/v2/reports?appname={urllib.parse.quote(appname)}"
        payload = {
            "limit": limit,
            "preset": "latest",
            "fields": {
                "include": ["title", "url", "date.created", "primary_country.name", "country.name", "body"]
            },
            "filter": {
                "operator": "AND",
                "conditions": [
                    {"field": "disaster_type.code", "value": ["FL", "FF"]},
                    {"field": "date.created", "value": {"from": since}},
                ],
            },
        }
        try:
            resp = requests.post(v2_url, json=payload, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            for row in data.get("data", []):
                fields = row.get("fields", {})
                title = fields.get("title", "").strip()
                link = fields.get("url", "").strip()
                countries = [c.get("name", "") for c in fields.get("country", []) if c.get("name")]
                body_snippet = (fields.get("body") or "")[:500].replace("\n", " ").strip()
                if title and link:
                    articles.append({
                        "source": "ReliefWeb(v2)",
                        "title": title,
                        "snippet": f"Countries: {', '.join(countries)}. {body_snippet}",
                        "url": link,
                    })
            if articles:
                logger.info("Route B (ReliefWeb v2 API): fetched %d reports", len(articles))
                return articles
        except Exception as e:
            logger.warning("ReliefWeb v2 API failed (%s). Falling back to RSS...", e)

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    for rss_url in RELIEFWEB_RSS_URLS:
        try:
            resp = requests.get(rss_url, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:limit]:
                published = entry.get("published_parsed")
                if published:
                    pub_dt = datetime(*published[:6], tzinfo=timezone.utc)
                    if pub_dt < cutoff:
                        continue
                title = (entry.get("title") or "").strip()
                link = (entry.get("link") or "").strip()
                summary = (entry.get("summary") or "")[:400].replace("\n", " ").strip()
                if title and link:
                    articles.append({
                        "source": "ReliefWeb(RSS)",
                        "title": title,
                        "snippet": summary,
                        "url": link,
                    })
        except Exception as e:
            logger.warning("ReliefWeb RSS fetch failed (%s): %s", rss_url, e)

    logger.info("Route B (ReliefWeb RSS): fetched %d reports", len(articles))
    return articles


def fetch_gdelt_articles(timespan: str = "24h", max_records: int = 75) -> list[dict[str, Any]]:
    """
    Route B (任意): GDELT Doc 2.0 API。
    ENABLE_GDELT=true の場合のみ 1回だけ試行し、429 なら即座にスキップして待ち時間を防ぐ。
    """
    if os.getenv("ENABLE_GDELT", "false").lower() != "true":
        return []

    base_url = "https://api.gdeltproject.org/api/v2/doc/doc"
    params = {
        "query": GDELT_QUERY,
        "mode": "ArtList",
        "maxrecords": str(max_records),
        "timespan": timespan,
        "format": "json",
        "sort": "DateDesc",
    }
    articles: list[dict[str, Any]] = []
    try:
        resp = requests.get(base_url, params=params, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code == 429:
            logger.info("GDELT rate limited (429). Skipping GDELT to save time.")
            return []
        resp.raise_for_status()
        for item in resp.json().get("articles", []):
            title = (item.get("title") or "").strip()
            link = (item.get("url") or "").strip()
            country = (item.get("sourcecountry") or "").strip()
            lang = (item.get("language") or "").strip()
            if title and link:
                articles.append({
                    "source": f"GDELT({lang})",
                    "title": title,
                    "snippet": f"SourceCountry: {country}",
                    "url": link,
                })
    except Exception as e:
        logger.warning("GDELT fetch skipped due to error: %s", e)

    logger.info("Route B (GDELT): fetched %d articles", len(articles))
    return articles


def fetch_google_news_rss(max_per_query: int = 15) -> list[dict[str, Any]]:
    """
    Route B: Google News RSS から主要多言語・多地域の直近24時間ニュースを取得。
    """
    articles: list[dict[str, Any]] = []

    for query, hl, gl in GOOGLE_NEWS_QUERIES:
        q = urllib.parse.quote(query)
        url = f"https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={gl}:{hl}"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:max_per_query]:
                title = (entry.get("title") or "").strip()
                link = (entry.get("link") or "").strip()
                summary = (entry.get("summary") or "")[:300].strip()
                if title and link:
                    articles.append({
                        "source": f"GoogleNews({hl}-{gl})",
                        "title": title,
                        "snippet": summary,
                        "url": link,
                    })
        except Exception as e:
            logger.warning("Google News RSS failed (%s-%s): %s", hl, gl, e)

    logger.info("Route B (GoogleNews): fetched %d articles", len(articles))
    return articles


def deduplicate_articles(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """URL と正規化タイトルで事前重複排除を行う。"""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    unique: list[dict[str, Any]] = []

    for art in articles:
        url = art["url"].strip()
        norm_title = " ".join(art["title"].lower().split())
        if url in seen_urls or norm_title in seen_titles:
            continue
        seen_urls.add(url)
        seen_titles.add(norm_title)
        unique.append(art)

    logger.info("Deduplicated Route B articles: %d -> %d", len(articles), len(unique))
    return unique


def fetch_all() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(Route A ジオメトリ付きイベント, Route B テキスト記事) を返す。"""
    route_a = fetch_gdacs_floods(days=3)
    route_b_raw = (
        fetch_reliefweb_reports(days=2)
        + fetch_gdelt_articles(timespan="24h")
        + fetch_google_news_rss(max_per_query=15)
    )
    route_b = deduplicate_articles(route_b_raw)
    return route_a, route_b
