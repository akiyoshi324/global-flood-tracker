"""
Natural Earth (ne_10m_admin_1_states_provinces) ポリゴンとの空間結合エンジン (0トークン)。
- Point   -> Point-in-Polygon (+ 沿岸部向け最近傍スナップ)
- Polygon -> Intersects により該当する全 adm1_code を一括展開
"""

from __future__ import annotations

import logging
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import requests
import shapefile
from shapely.geometry import Point, shape
from shapely.strtree import STRtree

logger = logging.getLogger(__name__)

NE_ZIP_URL = (
    "https://naciscdn.org/naturalearth/10m/cultural/"
    "ne_10m_admin_1_states_provinces.zip"
)


def ensure_natural_earth_shapefile(data_dir: str = "data") -> Path:
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    shp_path = d / "ne_10m_admin_1_states_provinces.shp"
    dbf_path = d / "ne_10m_admin_1_states_provinces.dbf"

    if shp_path.exists() and dbf_path.exists():
        return shp_path

    logger.info("Downloading Natural Earth 10m admin_1 shapefile...")
    resp = requests.get(NE_ZIP_URL, timeout=120)
    resp.raise_for_status()
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        for member in zf.namelist():
            if member.endswith((".shp", ".shx", ".dbf", ".prj", ".cpg")):
                target = d / Path(member).name
                if target.name == "ne_10m_admin_1_states_provinces.dbf" and target.exists():
                    continue
                target.write_bytes(zf.read(member))

    if not shp_path.exists():
        raise FileNotFoundError(f"Failed to prepare {shp_path}")
    return shp_path


class NaturalEarthSpatialMatcher:
    def __init__(self, shp_path: str | Path) -> None:
        self.shp_path = Path(shp_path)
        self.geoms: list[Any] = []
        self.records: list[dict[str, str]] = []
        self.tree: STRtree | None = None
        self._load()

    def _load(self) -> None:
        sf = shapefile.Reader(str(self.shp_path), encoding="utf-8", encodingErrors="replace")
        field_names = [f[0] for f in sf.fields[1:]]

        for sr in sf.iterShapeRecords():
            geom = shape(sr.shape.__geo_interface__)
            if not geom.is_valid:
                geom = geom.buffer(0)
            rec_dict = dict(zip(field_names, sr.record))
            self.geoms.append(geom)
            self.records.append({
                "adm1_code": str(rec_dict.get("adm1_code") or "").strip(),
                "ne_iso_3166_2": str(rec_dict.get("iso_3166_2") or "").strip(),
                "ne_admin1_name": str(rec_dict.get("name") or "").strip(),
                "admin": str(rec_dict.get("admin") or "").strip(),
            })

        self.tree = STRtree(self.geoms)
        logger.info("Loaded Natural Earth spatial index: %d polygons", len(self.geoms))

    def match_geometry(
        self,
        geojson_geom: dict[str, Any],
        coastal_snap_deg: float = 0.15,
    ) -> list[dict[str, str]]:
        if self.tree is None or not geojson_geom:
            return []

        geom = shape(geojson_geom)
        if not geom.is_valid:
            geom = geom.buffer(0)

        if isinstance(geom, Point):
            cand_indices = self.tree.query(geom, predicate="intersects")
            if len(cand_indices) > 0:
                return [self.records[int(cand_indices[0])]]

            nearest_idx = int(self.tree.nearest(geom))
            dist = self.geoms[nearest_idx].distance(geom)
            if dist <= coastal_snap_deg:
                return [self.records[nearest_idx]]
            return []

        cand_indices = self.tree.query(geom, predicate="intersects")
        matched: list[dict[str, str]] = []
        seen_codes: set[str] = set()
        for idx in cand_indices:
            rec = self.records[int(idx)]
            code = rec["adm1_code"]
            if code and code not in seen_codes:
                seen_codes.add(code)
                matched.append(rec)
        return matched
