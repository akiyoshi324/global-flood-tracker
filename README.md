# Global Flood Tracker

世界中の洪水ニュース・災害報告書を毎日1回自動収集します。

## アーキテクチャ
1. **Route A (0トークン)**: GDACS RSS の座標・BBox をそのまま Natural Earth ポリゴンと空間結合。
2. **Route B (最小トークン)**: ReliefWeb 公式RSS / Google News 多言語・多地域RSS（任意でGDELT）を収集 → Gemini API (`gemini-3.5-flash-lite`) で「現在発生中の洪水判定＋行政区画レベルの英語地名抽出」のみ実施 → 無料ジオコーダ (Nominatim / Photon + 永続キャッシュ) で座標化 → Natural Earth ポリゴンと空間結合。
3. **出力**: `output/YYYY-MM-DD/floods.json` および `output/latest.json` に自動保存。
