"""Cloudflare Workers AI client that writes a one-or-two sentence
description of a photo (OpenAI-style chat endpoint, image sent inline).

Synchronous on purpose — the same shape as services/embedding_providers.py's
Nomic client (stdlib urllib, no extra dependency); callers run it in a
thread (`asyncio.to_thread` / `run_in_threadpool`) so it never blocks the
event loop.

Failure modes are separate exception types because the job runner reacts
to them differently:

  DailyLimitReachedError  - Cloudflare's free daily allowance (or our own
                            DESCRIBE_DAILY_LIMIT) is used up. The whole
                            batch stops and the person is told.
  DescribeAuthError       - the token/account id is wrong or lacks the
                            Workers AI permission. The batch stops.
  DescribeServiceError    - anything else (timeout, 5xx, unreadable
                            reply, a brief rate limit that didn't clear).
                            One photo fails; the batch carries on.

The API token is only ever sent in the Authorization header; it is not
logged and not included in any exception message.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Optional

from PIL import Image

from services.description_context import compose_prompt

logger = logging.getLogger(__name__)

_API_ROOT = "https://api.cloudflare.com/client/v4/accounts"
_MAX_SIDE = 1024          # the model downsizes anyway; this keeps the upload small and RAM low
_JPEG_QUALITY = 80
_RATE_LIMIT_RETRIES = 2   # brief per-minute limits: wait and retry this many times

DAILY_LIMIT_MESSAGE = (
    "The daily free limit for auto description has been reached, so it stopped. "
    "Press Start again after 00:00 UTC (5:30 am IST) — photos already described are skipped."
)



class DescribeError(Exception):
    """Base class; `code` is what the API returns to the frontend."""
    code = "service"


class DailyLimitReachedError(DescribeError):
    code = "daily_limit"


class DescribeAuthError(DescribeError):
    code = "auth"


class DescribeServiceError(DescribeError):
    code = "service"


class DescribeNotConfiguredError(DescribeError):
    code = "not_configured"


class DescribeNoTextError(DescribeError):
    """A document with nothing readable in it (a scan OCR couldn't read)."""
    code = "no_text"


def prepare_image(data: bytes) -> bytes:
    """Re-encode as a JPEG no larger than 1024 px on its long side.
    `draft` lets Pillow decode a big JPEG at reduced size in the first
    place, which is what keeps memory low on the 512 MB instance."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.draft("RGB", (_MAX_SIDE, _MAX_SIDE))
            img = img.convert("RGB")
            img.thumbnail((_MAX_SIDE, _MAX_SIDE))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=_JPEG_QUALITY)
            return out.getvalue()
    except Exception as exc:  # not an image / truncated / decompression bomb
        raise DescribeServiceError("that file could not be read as an image") from exc


def _is_daily_limit(status: int, body: dict, raw: str) -> bool:
    """Cloudflare reports an exhausted free allowance as HTTP 429 with
    error code 4006 and a message about the "daily free allocation" of
    neurons. A plain per-minute rate limit is also 429 but has neither."""
    if status != 429:
        return False
    for err in body.get("errors") or []:
        if isinstance(err, dict) and err.get("code") == 4006:
            return True
    low = raw.lower()
    return "daily" in low and ("allocation" in low or "neurons" in low or "quota" in low)


class CloudflareVisionClient:
    def __init__(self, account_id: str, api_token: str, model: str, timeout_s: float = 60.0,
                 sleep=time.sleep):
        self._url = f"{_API_ROOT}/{account_id.strip()}/ai/v1/chat/completions"
        self._token = api_token.strip()
        self._model = model
        self._timeout = timeout_s
        self._sleep = sleep  # injectable so tests don't really wait

    @property
    def model(self) -> str:
        return self._model

    def describe(self, image_bytes: bytes, max_words: int, context: str = "") -> str:
        """Raw model text for one photo (clean it with
        description_text.clean_description). Raises a DescribeError."""
        jpeg = prepare_image(image_bytes)
        task = (
            "Describe this photo the way a person would to a friend, in one or two plain sentences "
            f"and at most {max_words} words. Start with the main subject and what is happening, then the "
            "setting. Mention clearly visible text, objects, places and festivals or events if you "
            "recognise them. Describe only what can be seen. No preamble."
        )
        prompt = compose_prompt(context, task)
        body = {
            "model": self._model, "max_tokens": 200, "temperature": 0.2,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}},
            ]}],
        }
        return self._send(json.dumps(body).encode("utf-8"))

    def summarize(self, document_text: str, max_words: int, context: str = "") -> str:
        """Raw model text summarising one document from its extracted text
        (clean it with description_text.clean_description). Raises a
        DescribeError. Text only — no image goes to the model."""
        task = (
            "Below is the text of a document. Summarise what it is in one or two plain sentences "
            f"and at most {max_words} words: the kind of document (for example a bill, certificate, "
            "letter, report, ID), who or what it concerns, and the key names, dates or amounts if they "
            "stand out. Use only what the text says. No preamble.\n\n"
            "--- document text ---\n" + document_text.strip()
        )
        body = {
            "model": self._model, "max_tokens": 200, "temperature": 0.2,
            "messages": [{"role": "user", "content": compose_prompt(context, task)}],
        }
        return self._send(json.dumps(body).encode("utf-8"))

    def _send(self, payload: bytes) -> str:
        for attempt in range(_RATE_LIMIT_RETRIES + 1):
            status, parsed, raw = self._post(payload)
            if status == 200:
                return self._extract(parsed)
            if _is_daily_limit(status, parsed, raw):
                raise DailyLimitReachedError(DAILY_LIMIT_MESSAGE)
            if status in (401, 403):
                raise DescribeAuthError(
                    "Cloudflare rejected the API token — check CF_API_TOKEN (needs the Workers AI "
                    "permission) and CF_ACCOUNT_ID on the server."
                )
            if status == 429 and attempt < _RATE_LIMIT_RETRIES:
                self._sleep(5 * (attempt + 1))
                continue
            if status == 404:
                raise DescribeAuthError(
                    "Cloudflare could not find that account or model — check CF_ACCOUNT_ID and DESCRIBE_MODEL."
                )
            raise DescribeServiceError(f"Cloudflare returned HTTP {status}")
        raise DescribeServiceError("Cloudflare is rate limiting requests right now")

    def _post(self, payload: bytes):
        req = urllib.request.Request(
            self._url, data=payload, method="POST",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DescribeServiceError("could not reach Cloudflare") from exc
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {}
        return status, parsed if isinstance(parsed, dict) else {}, raw

    @staticmethod
    def _extract(parsed: dict) -> str:
        try:
            content = parsed["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = None
        if isinstance(content, list):  # some models return [{"type":"text","text":...}]
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if not isinstance(content, str) or not content.strip():
            raise DescribeServiceError("the model returned no description")
        return content


def create_vision_client(config) -> Optional[CloudflareVisionClient]:
    """None when CF_ACCOUNT_ID / CF_API_TOKEN aren't both set."""
    if not config.describe_configured:
        return None
    return CloudflareVisionClient(
        config.cf_account_id, config.cf_api_token, config.describe_model, config.describe_timeout_s,
    )
