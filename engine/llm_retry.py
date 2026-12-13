"""Gemini 호출 재시도 정책 (일시적 오류만 재시도, 일일 할당량 초과는 즉시 실패)."""

from __future__ import annotations

import os
import re

_RETRY_DELAY_RE = re.compile(r"retry(?:Delay)?['\"]?\s*[:=]?\s*['\"]?(?:in\s+)?(\d+(?:\.\d+)?)s", re.IGNORECASE)

MAX_RATE_LIMIT_WAIT_SEC = 90.0


def get_gemini_api_key(role: str = "flash") -> str | None:
    """역할별 Gemini API 키를 반환한다.

    - role='neon' (Stage 1B 컨센서스 종합, Stage 4 데일리 브리핑): NEON_KEY / neon_key -> GEMINI_API_KEY 폴백
    - role='flash' (Stage 1A 추출, Stage 3 모니터링): FLASH_KEY / flash_key -> GEMINI_API_KEY 폴백
    """
    candidates = (
        ("NEON_KEY", "neon_key", "GEMINI_API_KEY")
        if role == "neon"
        else ("FLASH_KEY", "flash_key", "GEMINI_API_KEY")
    )
    for env_name in candidates:
        val = (os.getenv(env_name) or "").strip()
        if val:
            return val
    return None


def gemini_retry_delay(exc: Exception, attempt: int) -> float | None:
    """재시도할 대기 시간(초)을 반환한다. 재시도 대상이 아니면 None.

    - 503 / UNAVAILABLE: 지수 백오프 (4, 8, 16 ...초)
    - 429 분당 한도(PerMinute): 서버가 알려준 retryDelay(+2초)만큼 대기 (최대 90초)
    - 429 일일 한도(PerDay) 등: 기다려도 해소되지 않으므로 None (즉시 실패)
    """
    msg = str(exc)
    if "503" in msg or "UNAVAILABLE" in msg:
        return float(4 * (2**attempt))
    if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
        if "PerDay" in msg or "per day" in msg.lower():
            return None
        if "PerMinute" in msg or "per minute" in msg.lower():
            m = _RETRY_DELAY_RE.search(msg)
            delay = float(m.group(1)) + 2.0 if m else 30.0 * (attempt + 1)
            return min(delay, MAX_RATE_LIMIT_WAIT_SEC)
    return None
