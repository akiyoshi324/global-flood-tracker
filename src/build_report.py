"""
最新の日付ディレクトリ (output/YYYY-MM-DD/floods.json) を自動検出し、
1. 該当 adm1_code を塗りつぶしたインタラクティブ地図 (Leaflet.js)
2. 国別の洪水日報レポート（参考文献リンク付き）
を含む HTML (docs/index.html) を生成するスクリプト。
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import shapefile
from shapely.geometry import mapping, shape

from src.spatial_matcher import ensure_natural_earth_shapefile

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def find_latest_floods_json(output_root: Path = Path("output"), target_date: str | None = None) -> tuple[str, Path]:
    """output/YYYY-MM-DD/floods.json のうち最新日付（または指定日付）を返す。"""
    if target_date:
        p = output_root / target_date / "floods.json"
        if not p.exists():
            raise FileNotFoundError(f"Specified floods.json not found: {p}")
        return target_date, p

    candidates: list[tuple[str, Path]] = []
    if output_root.exists():
        for child in output_root.iterdir():
            if child.is_dir() and DATE_DIR_RE.match(child.name):
                json_path = child / "floods.json"
                if json_path.exists():
                    candidates.append((child.name, json_path))

    if not candidates:
        raise FileNotFoundError(f"No YYYY-MM-DD/floods.json found under {output_root}")

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0]


def build_geojson_features(
    records: list[dict[str, Any]],
    shp_path: Path,
    simplify_tolerance: float = 0.02,
) -> dict[str, Any]:
    """floods.json に含まれる adm1_code のポリゴンだけを抽出し軽量 GeoJSON 化する。"""
    by_code = {r["adm1_code"]: r for r in records if r.get("adm1_code")}
    target_codes = set(by_code.keys())

    sf = shapefile.Reader(str(shp_path), encoding="utf-8", encodingErrors="replace")
    field_names = [f[0] for f in sf.fields[1:]]
    adm1_idx = field_names.index("adm1_code")

    features: list[dict[str, Any]] = []
    for sr in sf.iterShapeRecords():
        code = str(sr.record[adm1_idx] or "").strip()
        if code not in target_codes:
            continue

        geom = shape(sr.shape.__geo_interface__)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if simplify_tolerance > 0:
            geom = geom.simplify(simplify_tolerance, preserve_topology=True)

        rec = by_code[code]
        sources = rec.get("sources") or ([rec["source_url"]] if rec.get("source_url") else [])
        features.append({
            "type": "Feature",
            "properties": {
                "adm1_code": code,
                "country": rec.get("country", ""),
                "ne_admin1_name": rec.get("ne_admin1_name", ""),
                "ne_iso_3166_2": rec.get("ne_iso_3166_2", ""),
                "location": rec.get("location", ""),
                "sources": sources,
                "source_count": len(sources),
            },
            "geometry": mapping(geom),
        })

    logger.info("Extracted %d/%d polygons for map", len(features), len(target_codes))
    return {"type": "FeatureCollection", "features": features}


def render_country_report_html(records: list[dict[str, Any]]) -> str:
    """国別の洪水日報HTMLセクションを生成する。"""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        grouped[rec.get("country") or "Unknown"].append(rec)

    sections: list[str] = []
    for country in sorted(grouped.keys()):
        items = sorted(grouped[country], key=lambda x: x.get("ne_admin1_name") or x.get("adm1_code", ""))
        rows_html: list[str] = []
        for item in items:
            code = html.escape(item.get("adm1_code", ""))
            admin1 = html.escape(item.get("ne_admin1_name") or code)
            iso_code = html.escape(item.get("ne_iso_3166_2", ""))
            loc = html.escape(item.get("location", ""))
            sources = item.get("sources") or ([item["source_url"]] if item.get("source_url") else [])

            links_html = " ".join(
                f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer" class="ref-link">[{i}] 情報源</a>'
                for i, url in enumerate(sources, start=1)
            )
            rows_html.append(f"""
            <li class="region-item" data-adm1="{code}">
              <div class="region-header">
                <button type="button" class="focus-btn" onclick="focusAdm1('{code}')">地図で表示</button>
                <strong>{admin1}</strong>
                <span class="badge">{code}</span>
                {f'<span class="badge muted">{iso_code}</span>' if iso_code else ''}
              </div>
              <p class="region-loc">{loc}</p>
              <div class="region-refs">{links_html}</div>
            </li>
            """)

        sections.append(f"""
        <section class="country-card" data-country="{html.escape(country.lower())}">
          <h3>{html.escape(country)} <span class="count-pill">{len(items)} 地域</span></h3>
          <ul class="region-list">
            {"".join(rows_html)}
          </ul>
        </section>
        """)

    return "\n".join(sections)


def build_html(report_date: str, records: list[dict[str, Any]], geojson_data: dict[str, Any]) -> str:
    countries_count = len({r.get("country") for r in records if r.get("country")})
    regions_count = len(records)
    total_sources = sum(len(r.get("sources") or ([r["source_url"]] if r.get("source_url") else [])) for r in records)
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # <script> 内への安全な埋め込み
    geojson_str = json.dumps(geojson_data, ensure_ascii=False).replace("</", "<\\/")
    report_sections = render_country_report_html(records)

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Global Flood Daily Report - {html.escape(report_date)}</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    :root {{
      --bg: #f8fafc;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #dc2626;
      --link: #2563eb;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Hiragino Sans", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
    }}
    header {{
      background: #0f172a;
      color: #fff;
      padding: 1.25rem 1.5rem;
    }}
    header h1 {{ margin: 0 0 0.25rem; font-size: 1.4rem; }}
    header .meta {{ color: #cbd5e1; font-size: 0.875rem; }}
    main {{ max-width: 1200px; margin: 0 auto; padding: 1.25rem; }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 0.75rem;
      margin-bottom: 1rem;
    }}
    .stat-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 0.85rem 1rem;
    }}
    .stat-label {{ font-size: 0.8rem; color: var(--muted); }}
    .stat-value {{ font-size: 1.5rem; font-weight: 700; }}
    #map {{
      width: 100%;
      height: 520px;
      border-radius: 10px;
      border: 1px solid var(--border);
      margin-bottom: 1.5rem;
      background: #dbeafe;
    }}
    .report-toolbar {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-bottom: 1rem;
    }}
    .search-input {{
      padding: 0.5rem 0.75rem;
      border: 1px solid var(--border);
      border-radius: 6px;
      min-width: 260px;
      font-size: 0.95rem;
    }}
    .country-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 1rem;
    }}
    .country-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 1rem;
    }}
    .country-card h3 {{
      margin: 0 0 0.75rem;
      padding-bottom: 0.5rem;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 1.05rem;
    }}
    .count-pill {{
      background: #fee2e2;
      color: #991b1b;
      font-size: 0.75rem;
      padding: 0.15rem 0.5rem;
      border-radius: 999px;
    }}
    .region-list {{ list-style: none; padding: 0; margin: 0; }}
    .region-item {{
      padding: 0.65rem 0;
      border-bottom: 1px dashed var(--border);
    }}
    .region-item:last-child {{ border-bottom: none; }}
    .region-header {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.4rem;
    }}
    .badge {{
      font-size: 0.72rem;
      background: #f1f5f9;
      border: 1px solid var(--border);
      padding: 0.1rem 0.4rem;
      border-radius: 4px;
      font-family: ui-monospace, monospace;
    }}
    .badge.muted {{ color: var(--muted); }}
    .focus-btn {{
      font-size: 0.72rem;
      padding: 0.15rem 0.45rem;
      border-radius: 4px;
      border: 1px solid #fca5a5;
      background: #fef2f2;
      color: #b91c1c;
      cursor: pointer;
    }}
    .focus-btn:hover {{ background: #fee2e2; }}
    .region-loc {{ margin: 0.35rem 0; font-size: 0.88rem; color: #334155; }}
    .region-refs {{ display: flex; flex-wrap: wrap; gap: 0.5rem; font-size: 0.8rem; }}
    .ref-link {{ color: var(--link); text-decoration: none; }}
    .ref-link:hover {{ text-decoration: underline; }}
    .popup-box {{ max-width: 280px; font-size: 0.85rem; }}
    .popup-box h4 {{ margin: 0 0 0.25rem; font-size: 0.95rem; }}
    .popup-box ul {{ padding-left: 1.1rem; margin: 0.4rem 0 0; }}
  </style>
</head>
<body>
  <header>
    <h1>Global Flood Daily Report ({html.escape(report_date)})</h1>
    <div class="meta">データ基準日: {html.escape(report_date)} / 生成日時: {generated_at}</div>
  </header>

  <main>
    <div class="stats">
      <div class="stat-card">
        <div class="stat-label">対象日付</div>
        <div class="stat-value">{html.escape(report_date)}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">検出された国・地域数</div>
        <div class="stat-value">{countries_count}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">検出された行政区画 (ADM1)</div>
        <div class="stat-value">{regions_count}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">参照ソース件数</div>
        <div class="stat-value">{total_sources}</div>
      </div>
    </div>

    <div id="map"></div>

    <div class="report-toolbar">
      <h2 style="margin:0;">国別 洪水日報レポート</h2>
      <input id="countryFilter" class="search-input" type="search" placeholder="国名・地域名で絞り込み..." />
    </div>

    <div id="reportGrid" class="country-grid">
      {report_sections}
    </div>
  </main>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const FLOOD_GEOJSON = {geojson_str};

    const map = L.map("map", {{ worldCopyJump: true }}).setView([15, 10], 2);
  L.tileLayer("https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      maxZoom: 19
    }}).addTo(map);

    const layerByCode = {{}};

    function escapeHtml(str) {{
      return String(str || "").replace(/[&<>"']/g, s => ({{
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }}[s]));
    }}

    const geoLayer = L.geoJSON(FLOOD_GEOJSON, {{
      style: feature => {{
        const cnt = feature.properties.source_count || 1;
        return {{
          color: "#991b1b",
          weight: 1.5,
          fillColor: cnt >= 3 ? "#b91c1c" : "#ef4444",
          fillOpacity: 0.55
        }};
      }},
      onEachFeature: (feature, layer) => {{
        const p = feature.properties;
        layerByCode[p.adm1_code] = layer;

        const links = (p.sources || []).map((url, idx) =>
          `<li><a href="${{escapeHtml(url)}}" target="_blank" rel="noopener noreferrer">情報源 [${{idx + 1}}]</a></li>`
        ).join("");

        const popupHtml = `
          <div class="popup-box">
            <h4>${{escapeHtml(p.ne_admin1_name || p.adm1_code)}} (${{escapeHtml(p.country)}})</h4>
            <div><strong>adm1_code:</strong> ${{escapeHtml(p.adm1_code)}} ${{p.ne_iso_3166_2 ? '/ ' + escapeHtml(p.ne_iso_3166_2) : ''}}</div>
            <div style="margin-top:4px;"><strong>場所:</strong> ${{escapeHtml(p.location)}}</div>
            <ul>${{links}}</ul>
          </div>
        `;
        layer.bindPopup(popupHtml);
        layer.on("mouseover", () => layer.setStyle({{ fillOpacity: 0.8, weight: 2.5 }}));
        layer.on("mouseout", () => geoLayer.resetStyle(layer));
      }}
    }}).addTo(map);

    if (FLOOD_GEOJSON.features.length > 0) {{
      map.fitBounds(geoLayer.getBounds(), {{ padding: [20, 20], maxZoom: 5 }});
    }}

    window.focusAdm1 = function(code) {{
      const layer = layerByCode[code];
      if (!layer) return;
      map.fitBounds(layer.getBounds(), {{ padding: [40, 40], maxZoom: 7 }});
      layer.openPopup();
      document.getElementById("map").scrollIntoView({{ behavior: "smooth" }});
    }};

    document.getElementById("countryFilter").addEventListener("input", e => {{
      const q = e.target.value.trim().toLowerCase();
      document.querySelectorAll(".country-card").forEach(card => {{
        card.style.display = card.textContent.toLowerCase().includes(q) ? "" : "none";
      }});
    }});
  </script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Build interactive flood map & daily report HTML.")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD (default: latest)")
    args = parser.parse_args()

    report_date, json_path = find_latest_floods_json(Path("output"), args.date)
    logger.info("Using floods.json: %s (date=%s)", json_path, report_date)

    records = json.loads(json_path.read_text(encoding="utf-8"))
    shp_path = ensure_natural_earth_shapefile("data")
    geojson_data = build_geojson_features(records, shp_path)

    html_content = build_html(report_date, records, geojson_data)

    docs_dir = Path("docs")
    archive_dir = docs_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    index_path = docs_dir / "index.html"
    archive_path = archive_dir / f"{report_date}.html"

    index_path.write_text(html_content, encoding="utf-8")
    archive_path.write_text(html_content, encoding="utf-8")
    logger.info("Generated report: %s and %s", index_path, archive_path)


if __name__ == "__main__":
    main()