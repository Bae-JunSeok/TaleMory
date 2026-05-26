import base64
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
import json
from urllib import error, parse, request

import circuitbreaker
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.final_illustration import (
    FinalIllustrationLayoutAnalysisBatchRequest,
    FinalIllustrationLayoutAnalysisBatchResponse,
    FinalIllustrationLayoutAnalysisRequest,
    FinalIllustrationLayoutAnalysisResponse,
)
from app.services.storyboard_image_service import (
    _download_reference_image,
    _download_reference_image_from_s3,
    _resolve_public_url,
)

logger = logging.getLogger(__name__)

# Gemini Vision 좌표 추출 자동 재시도 정책.
# 대상: HTTP timeout / 5xx / network error / JSON 파싱 실패 같은 일시적 (transient) 실패.
# 결정적 실패 (candidates=[]) 는 정상 응답이라 retry 효과 없음 — BE 의 _layoutFailed[] +
# viewer owner 재시도 배너로 별도 cover.
LAYOUT_MAX_ATTEMPTS = 3
_GEMINI_LAYOUT_HTTP_ERROR_RE = re.compile(r"Gemini layout analysis failed: (\d+)")


_gemini_layout_circuit_breaker = circuitbreaker.CircuitBreaker(
    name="gemini-layout",
    failure_threshold=settings.LAYOUT_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    recovery_timeout=settings.LAYOUT_CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SEC,
    expected_exception=lambda exc_type, exc: _is_gemini_layout_provider_failure(exc),
)
LAYOUT_RETRY_BASE_BACKOFF_SEC = 1.0  # 1s → 2s → 4s


def analyze_final_illustration_layout(
    request_model: FinalIllustrationLayoutAnalysisRequest,
) -> FinalIllustrationLayoutAnalysisResponse:
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    model = settings.FINAL_ILLUSTRATION_LAYOUT_MODEL
    page_number = request_model.pageNumber
    last_exc: Exception | None = None

    for attempt in range(1, LAYOUT_MAX_ATTEMPTS + 1):
        try:
            response = _call_gemini_layout_api(request_model, model)
            data = _extract_gemini_json(response)
            data.setdefault("pageNumber", page_number)
            data.setdefault("model", model)
            try:
                parsed = FinalIllustrationLayoutAnalysisResponse.model_validate(data)
            except ValidationError as exc:
                raise ValueError(f"Gemini layout analysis returned invalid JSON: {exc}") from exc

            if attempt > 1:
                logger.info(
                    "[LAYOUT:RETRY:OK] page=%s attempt=%d/%d",
                    page_number, attempt, LAYOUT_MAX_ATTEMPTS,
                )
            return parsed.model_copy(update={"model": model})

        except circuitbreaker.CircuitBreakerError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt >= LAYOUT_MAX_ATTEMPTS:
                logger.warning(
                    "[LAYOUT:RETRY:GIVEUP] page=%s attempts=%d error=%s",
                    page_number, attempt, exc,
                )
                raise
            backoff = LAYOUT_RETRY_BASE_BACKOFF_SEC * (2 ** (attempt - 1))
            logger.warning(
                "[LAYOUT:RETRY] page=%s attempt=%d/%d error=%s backoff=%.1fs",
                page_number, attempt, LAYOUT_MAX_ATTEMPTS, exc, backoff,
            )
            time.sleep(backoff)

    # for 루프는 성공 return 또는 마지막 attempt 의 raise 로 빠져나가므로 도달 불가.
    # 안전장치만.
    raise last_exc if last_exc is not None else RuntimeError("layout analysis failed")


def analyze_final_illustration_layouts(
    request_model: FinalIllustrationLayoutAnalysisBatchRequest,
) -> FinalIllustrationLayoutAnalysisBatchResponse:
    max_workers = min(20, len(request_model.items))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        results = list(executor.map(analyze_final_illustration_layout, request_model.items))
    return FinalIllustrationLayoutAnalysisBatchResponse(results=results)


def _call_gemini_layout_api(request_model: FinalIllustrationLayoutAnalysisRequest, model: str) -> dict:
    try:
        return _call_gemini_layout_api_raw(request_model, model)
    except circuitbreaker.CircuitBreakerError:
        logger.warning(
            "[CIRCUIT:gemini-layout] open; skipping provider call remainingSec=%s",
            _gemini_layout_circuit_breaker.open_remaining,
        )
        raise


@_gemini_layout_circuit_breaker
def _call_gemini_layout_api_raw(request_model: FinalIllustrationLayoutAnalysisRequest, model: str) -> dict:
    api_url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={parse.quote(settings.GEMINI_API_KEY)}"
    )
    payload = {
        "contents": [{"parts": _build_gemini_layout_parts(request_model)}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": _layout_response_schema(),
        },
    }
    req = request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ValueError(f"Gemini layout analysis failed: {exc.code} {body}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"Gemini layout analysis network error: {exc.reason}") from exc


def _is_gemini_layout_provider_failure(exc: BaseException) -> bool:
    if isinstance(exc, RuntimeError) and "Gemini layout analysis network error" in str(exc):
        return True
    if not isinstance(exc, ValueError):
        return False
    match = _GEMINI_LAYOUT_HTTP_ERROR_RE.search(str(exc))
    if not match:
        return False
    status_code = int(match.group(1))
    return status_code == 429 or status_code >= 500


def reset_layout_circuit_breakers() -> None:
    _gemini_layout_circuit_breaker.reset()


def _build_gemini_layout_parts(request_model: FinalIllustrationLayoutAnalysisRequest) -> list[dict]:
    mime_type, raw_bytes = _load_layout_image(request_model)
    return [
        {
            "inlineData": {
                "mimeType": mime_type,
                "data": base64.b64encode(raw_bytes).decode("ascii"),
            }
        },
        {"text": _build_layout_prompt(request_model)},
    ]


def _load_layout_image(request_model: FinalIllustrationLayoutAnalysisRequest) -> tuple[str, bytes]:
    if request_model.imageS3Key:
        downloaded = _download_reference_image_from_s3(request_model.imageS3Key)
        if downloaded is not None:
            return downloaded
        public_url = _resolve_public_url(request_model.imageS3Key)
        downloaded = _download_reference_image(public_url)
        if downloaded is not None:
            return downloaded

    if request_model.imageUrl:
        downloaded = _download_reference_image(request_model.imageUrl)
        if downloaded is not None:
            return downloaded

    raise ValueError("Failed to load final illustration image for layout analysis.")


def _build_layout_prompt(request_model: FinalIllustrationLayoutAnalysisRequest) -> str:
    children = [child.model_dump(mode="json") for child in request_model.children]
    sentences = [sentence.model_dump(mode="json") for sentence in request_model.sentences]
    speaker_keys = sorted({sentence.speakerKey for sentence in request_model.sentences if sentence.speakerKey})
    return "\n".join(
        [
            "Analyze the final children's illustration image.",
            "Return only JSON that matches the provided schema.",
            "Use normalized coordinates from 0 to 1 relative to the full image.",
            "Coordinate rules: x/y are the top-left corner. width/height are box size.",
            "Only find character anchors for characters who are speakers in Sentences JSON.",
            "Speaker keys to locate: " + (", ".join(speaker_keys) if speaker_keys else "none"),
            "If there are no speaker keys, return an empty characters array.",
            "For each speaker character, return a tight bbox around the full visible character.",
            "For each speaker character anchor, use the point just above the top of the character's head.",
            "The anchor should be horizontally centered on the head and slightly above the hair/head outline, still within the image bounds.",
            "Do not return speech bubble coordinates.",
            "Narration placement and speech bubble placement are handled by the client.",
            "If a target is uncertain, lower confidence instead of inventing exact certainty.",
            "",
            f"Page number: {request_model.pageNumber}",
            f"Scene summary: {request_model.sceneSummary or ''}",
            f"Image prompt: {request_model.imagePrompt or ''}",
            "Known children JSON:",
            json.dumps(children, ensure_ascii=False),
            "Webtoon charactersInScene JSON:",
            json.dumps(request_model.charactersInScene, ensure_ascii=False),
            "Companions JSON:",
            json.dumps(request_model.companions, ensure_ascii=False),
            "Sentences JSON:",
            json.dumps(sentences, ensure_ascii=False),
        ]
    )


def _extract_gemini_json(response: dict) -> dict:
    candidates = response.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("Gemini layout analysis returned no candidates.")
    parts = candidates[0].get("content", {}).get("parts", [])
    texts = [part.get("text") for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
    if not texts:
        raise ValueError("Gemini layout analysis returned no text JSON.")
    try:
        return json.loads("\n".join(texts))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Gemini layout analysis returned malformed JSON: {texts[0]}") from exc


def _layout_response_schema() -> dict:
    bbox_schema = {
        "type": "OBJECT",
        "properties": {
            "x": {"type": "NUMBER"},
            "y": {"type": "NUMBER"},
            "width": {"type": "NUMBER"},
            "height": {"type": "NUMBER"},
        },
        "required": ["x", "y", "width", "height"],
        "propertyOrdering": ["x", "y", "width", "height"],
    }
    anchor_schema = {
        "type": "OBJECT",
        "properties": {
            "x": {"type": "NUMBER"},
            "y": {"type": "NUMBER"},
        },
        "required": ["x", "y"],
        "propertyOrdering": ["x", "y"],
    }
    character_schema = {
        "type": "OBJECT",
        "properties": {
            "name": {"type": "STRING"},
            "bbox": bbox_schema,
            "anchor": anchor_schema,
            "confidence": {"type": "NUMBER"},
        },
        "required": ["name", "bbox", "anchor", "confidence"],
        "propertyOrdering": ["name", "bbox", "anchor", "confidence"],
    }
    return {
        "type": "OBJECT",
        "properties": {
            "pageNumber": {"type": "INTEGER"},
            "model": {"type": "STRING"},
            "characters": {"type": "ARRAY", "items": character_schema},
        },
        "required": ["pageNumber", "characters"],
        "propertyOrdering": ["pageNumber", "model", "characters"],
    }
