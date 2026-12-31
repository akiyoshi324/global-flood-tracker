"""
Route B テキスト記事から、Gemini API (無料枠) を使って
「現在発生中・警戒中の物理的洪水か判定」＋「英語の地名クエリ・国名抽出」のみを
最小トークンで行うモジュール。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class ExtractedFloodLocation(BaseModel):
    is_active_flood: bool = Field(
        description=(
            "True ONLY if the article reports a real physical flood, flash flood, "
            "coastal/tidal flood, or flood-induced mudslide currently ongoing or under "
            "active warning within the last 72 hours. False for metaphors, historical "
            "retrospectives, or unrelated news."
        )
    )
    location_query: str = Field(
        description=(
            "Specific English sub-national place name (city, district, river, or "
            "state/province) suitable for geocoding, e.g., 'San Gaban, Puno, Peru'. "
            "Leave empty if ONLY a country name is mentioned without any sub-national location."
        )
    )
    country: str = Field(description="Country name in English, e.g., 'Peru', 'Indonesia'.")
    source_url: str = Field(description="Exact URL of the source article from the input.")


class FloodBatchResponse(BaseModel):
    events: list[ExtractedFloodLocation] = Field(
        description=(
            "List of active flood locations extracted from the batch. One article "
            "mentioning multiple distinct cities/provinces may produce multiple items. "
            "Omit non-flood articles."
        )
    )


SYSTEM_INSTRUCTION = """You are a precise disaster-intelligence extractor.
Given a batch of multilingual news headlines/snippets, extract ONLY real, physical floods (river flood, flash flood, coastal/tidal flood, or flood-triggered landslide/lahar) that are currently occurring or under active warning within the last 72 hours.
Rules:
1. Ignore figurative uses of 'flood' (e.g., 'flood of tourists', 'flood of complaints'), historical anniversaries, or pure climate policy articles without an active event.
2. Output sub-national place names in English as a clean geocoding query (e.g., "Blumenau, Santa Catarina, Brazil").
3. If an article ONLY mentions a country name with NO city/province/region, leave location_query empty (do not just repeat the country name).
4. Do NOT guess ISO codes, adm1_codes, or coordinates. Only extract place names and country.
5. Preserve the exact source_url provided in the input.
"""


def _is_non_retryable_client_error(exc: Exception) -> bool:
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if isinstance(code, int) and code not in RETRYABLE_STATUS_CODES:
            return True
    msg = str(exc)
    return any(s in msg for s in ("404 NOT_FOUND", "401 UNAUTHENTICATED", "403 PERMISSION_DENIED"))


def extract_flood_locations(
    articles: list[dict[str, Any]],
    batch_size: int = 20,
    sleep_sec: float = 5.0,
    max_retries: int = 3,
) -> list[dict[str, Any]]:
    """記事リストをバッチ分割して Gemini API で地名抽出する。"""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    model_name = os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
    logger.info("Using Gemini model: %s", model_name)

    client = genai.Client(api_key=api_key)
    extracted: list[dict[str, Any]] = []

    total_batches = (len(articles) + batch_size - 1) // batch_size
    for idx in range(0, len(articles), batch_size):
        batch = articles[idx : idx + batch_size]
        batch_num = idx // batch_size + 1

        prompt_items = [
            {
                "title": a["title"],
                "snippet": a.get("snippet", "")[:350],
                "url": a["url"],
            }
            for a in batch
        ]
        user_prompt = (
            "Extract all active flood locations from the following articles:\n"
            + json.dumps(prompt_items, ensure_ascii=False)
        )

        for attempt in range(1, max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        response_schema=FloodBatchResponse,
                        temperature=0.0,
                    ),
                )
                parsed = FloodBatchResponse.model_validate_json(response.text)
                active_items = []
                for e in parsed.events:
                    loc = e.location_query.strip()
                    cty = e.country.strip()
                    # 国名のみ（行政区画なし）による国重心への誤マッピングを防止
                    if e.is_active_flood and loc and loc.lower() != cty.lower():
                        active_items.append(e.model_dump())

                extracted.extend(active_items)
                logger.info(
                    "Batch %d/%d: extracted %d active flood locations",
                    batch_num,
                    total_batches,
                    len(active_items),
                )
                break
            except Exception as e:
                if _is_non_retryable_client_error(e):
                    logger.error(
                        "Non-retryable Gemini API error with model '%s': %s",
                        model_name,
                        e,
                    )
                    raise
                wait = sleep_sec * (2 ** (attempt - 1))
                logger.warning(
                    "Batch %d/%d attempt %d/%d failed (%s). Retrying in %.1fs...",
                    batch_num,
                    total_batches,
                    attempt,
                    max_retries,
                    e,
                    wait,
                )
                if attempt < max_retries:
                    time.sleep(wait)

        if batch_num < total_batches:
            time.sleep(sleep_sec)

    logger.info("Total Route B extracted locations: %d", len(extracted))
    return extracted
