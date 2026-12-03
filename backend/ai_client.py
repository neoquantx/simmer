"""AI Clients for Simmer.

Supports:
1. Google Gemini API (via Google AI Studio REST API)
2. OpenRouter API (OpenAI-compatible REST API)
3. Local Ollama (default when no cloud API key is configured)
4. Automatic fallback across configured cloud providers (AI_PROVIDER=auto)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
import json
import logging
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Union

import httpx

logger = logging.getLogger(__name__)


class AIAuthError(RuntimeError):
    """Raised when an AI provider key is missing or rejected (401/403)."""


class AIRateLimitError(RuntimeError):
    """Raised when an AI provider rejects a request with HTTP 429."""


def extract_json(raw_text: str) -> Union[dict, list, Any]:
    """Robustly extract and parse JSON from model output.

    Handles direct JSON, markdown code blocks (```json ... ```),
    and JSON embedded within conversational text.
    """
    if not raw_text or not raw_text.strip():
        raise ValueError("Model returned an empty response.")

    text = raw_text.strip()

    # 1. Try direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # 2. Try markdown code fences (```json ... ``` or ``` ... ```)
    fence_pattern = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
    matches = fence_pattern.findall(text)
    for match in matches:
        cleaned = match.strip()
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            sub = _find_json_substring(cleaned)
            if sub is not None:
                return sub

    # 3. Find outermost JSON object {...} or array [...]
    sub = _find_json_substring(text)
    if sub is not None:
        return sub

    raise ValueError(f"Could not extract valid JSON from model response: {text[:200]}")


def _find_json_substring(text: str) -> Optional[Union[dict, list]]:
    """Scan text to find and parse the outermost JSON object or array."""
    first_brace = text.find("{")
    first_bracket = text.find("[")

    candidates = []
    if first_brace != -1:
        last_brace = text.rfind("}")
        if last_brace > first_brace:
            candidates.append((first_brace, last_brace + 1))

    if first_bracket != -1:
        last_bracket = text.rfind("]")
        if last_bracket > first_bracket:
            candidates.append((first_bracket, last_bracket + 1))

    # Prioritize whichever starts earlier
    candidates.sort(key=lambda span: span[0])

    for start, end in candidates:
        candidate = text[start:end].strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue

    return None


def _detect_image_mime(image_bytes: bytes) -> str:
    """Detect common image MIME types from magic bytes."""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[4:8] == b"ftyp":
        brand = image_bytes[8:12].lower()
        if brand in (b"heic", b"heix", b"hevc", b"hevx"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
    return "image/jpeg"


class AIClient(ABC):
    """Base interface and shared HTTP helpers for text and vision AI providers."""

    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = timeout_seconds
        self.timeout = httpx.Timeout(timeout_seconds, connect=10.0)

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Short identifier for this AI provider."""

    @property
    @abstractmethod
    def model_label(self) -> str:
        """Human-readable model identifier."""

    @abstractmethod
    async def check_health(self) -> bool:
        """Return True if the provider endpoint/credentials are reachable."""

    @abstractmethod
    async def generate_text(self, prompt: str) -> Union[dict, list, Any]:
        """Generate structured JSON from a text prompt."""

    @abstractmethod
    async def generate_with_image(
        self, prompt: str, image_bytes: bytes, as_json: bool = True
    ) -> Union[dict, list, str, Any]:
        """Generate text or parsed JSON from a prompt and an image."""

    async def _post_json(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.ConnectError as exc:
            logger.error("Cannot connect to %s at %s: %s", self.provider_name, url, exc)
            raise ConnectionError(f"Failed to connect to {self.provider_name}.") from exc
        except httpx.TimeoutException as exc:
            logger.error(
                "%s request timed out after %.0fs: %s",
                self.provider_name,
                self.timeout_seconds,
                exc,
            )
            raise TimeoutError(
                f"{self.provider_name} timed out after {self.timeout_seconds:.0f} seconds."
            ) from exc
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            detail = exc.response.text[:500]
            logger.error("%s HTTP %s: %s", self.provider_name, status_code, detail)
            if status_code in (401, 403):
                raise AIAuthError(
                    f"{self.provider_name} rejected credentials ({status_code}): {detail}"
                ) from exc
            if status_code == 429:
                raise AIRateLimitError(
                    f"{self.provider_name} rate limit reached (429): {detail}"
                ) from exc
            raise RuntimeError(
                f"{self.provider_name} returned error {status_code}: {detail}"
            ) from exc
        except Exception as exc:
            logger.error("Unexpected error calling %s: %s", self.provider_name, exc)
            raise RuntimeError(f"{self.provider_name} generation failed: {exc}") from exc

    async def _get_ok(self, url: str, headers: Optional[Dict[str, str]] = None) -> bool:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(4.0)) as client:
                resp = await client.get(url, headers=headers)
                return resp.status_code == 200
        except Exception as exc:
            logger.debug("%s health check failed: %s", self.provider_name, exc)
            return False

    @staticmethod
    def _format_output(raw_text: str, as_json: bool) -> Union[dict, list, str, Any]:
        if not as_json:
            if not raw_text or not raw_text.strip():
                raise ValueError("Model returned an empty response.")
            return raw_text.strip()
        return extract_json(raw_text)


class OllamaClient(AIClient):
    """Asynchronous client for a local Ollama server."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        raw_base_url = base_url or os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434"
        self.base_url = raw_base_url.rstrip("/")
        self.model = (model or os.getenv("OLLAMA_MODEL") or "gemma3:4b").strip()
        timeout_seconds = timeout or float(os.getenv("OLLAMA_TIMEOUT") or "240")
        # Ollama unloads an idle model after 5 minutes; reloading adds to the next request.
        self.keep_alive = os.getenv("OLLAMA_KEEP_ALIVE") or "30m"
        super().__init__(timeout_seconds=timeout_seconds)

    @property
    def provider_name(self) -> str:
        return "ollama"

    @property
    def model_label(self) -> str:
        return self.model

    async def check_health(self) -> bool:
        return await self._get_ok(f"{self.base_url}/api/tags")

    async def _generate(
        self,
        prompt: str,
        images: Optional[List[str]] = None,
        as_json: bool = True,
    ) -> Union[dict, list, str, Any]:
        payload: Dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": self.keep_alive,
        }
        if images:
            payload["images"] = images

        url = f"{self.base_url}/api/generate"
        logger.info("Calling Ollama at %s using model '%s'", url, self.model)
        data = await self._post_json(url, payload)
        return self._format_output(data.get("response", ""), as_json=as_json)

    async def generate_text(self, prompt: str) -> Union[dict, list, Any]:
        return await self._generate(prompt=prompt, as_json=True)

    async def generate_with_image(
        self, prompt: str, image_bytes: bytes, as_json: bool = True
    ) -> Union[dict, list, str, Any]:
        if not image_bytes:
            raise ValueError("No image data provided.")
        b64_image = base64.b64encode(image_bytes).decode("utf-8")
        return await self._generate(prompt=prompt, images=[b64_image], as_json=as_json)


class GeminiClient(AIClient):
    """Asynchronous client for the Google Gemini REST API (Google AI Studio)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        self.api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self.model = (model or os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
        self.base_url = (
            base_url or os.getenv("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
        timeout_seconds = timeout or float(os.getenv("AI_TIMEOUT") or "60")
        super().__init__(timeout_seconds=timeout_seconds)

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_label(self) -> str:
        return self.model

    def _headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise AIAuthError("GEMINI_API_KEY is not set.")
        return {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

    async def check_health(self) -> bool:
        if not self.api_key:
            return False
        return await self._get_ok(
            f"{self.base_url}/models?pageSize=1",
            headers={"x-goog-api-key": self.api_key},
        )

    @staticmethod
    def _extract_response_text(data: Dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            reason = feedback.get("blockReason") or "no candidates returned"
            raise RuntimeError(f"Gemini returned no candidates ({reason}).")

        first = candidates[0] or {}
        parts = (first.get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
        if not text.strip():
            finish_reason = first.get("finishReason") or "empty content"
            raise RuntimeError(f"Gemini returned an empty response ({finish_reason}).")
        return text

    async def _generate(self, parts: List[Dict[str, Any]], as_json: bool) -> Union[dict, list, str, Any]:
        headers = self._headers()
        url = f"{self.base_url}/models/{self.model}:generateContent"
        payload = {"contents": [{"parts": parts}]}
        logger.info("Calling Gemini model '%s'", self.model)
        data = await self._post_json(url, payload, headers=headers)
        raw_text = self._extract_response_text(data)
        return self._format_output(raw_text, as_json=as_json)

    async def generate_text(self, prompt: str) -> Union[dict, list, Any]:
        return await self._generate(parts=[{"text": prompt}], as_json=True)

    async def generate_with_image(
        self, prompt: str, image_bytes: bytes, as_json: bool = True
    ) -> Union[dict, list, str, Any]:
        if not image_bytes:
            raise ValueError("No image data provided.")
        mime_type = _detect_image_mime(image_bytes)
        b64_image = base64.b64encode(image_bytes).decode("utf-8")
        parts = [
            {"inline_data": {"mime_type": mime_type, "data": b64_image}},
            {"text": prompt},
        ]
        return await self._generate(parts=parts, as_json=as_json)


class OpenRouterClient(AIClient):
    """Asynchronous client for OpenRouter's OpenAI-compatible Chat Completions API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        self.api_key = (api_key if api_key is not None else os.getenv("OPENROUTER_API_KEY", "")).strip()
        self.model = (model or os.getenv("OPENROUTER_MODEL") or "openrouter/free").strip()
        self.base_url = (
            base_url or os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
        ).rstrip("/")
        self.site_url = os.getenv("OPENROUTER_SITE_URL", "").strip()
        self.app_name = os.getenv("OPENROUTER_APP_NAME", "Simmer").strip() or "Simmer"
        timeout_seconds = timeout or float(os.getenv("AI_TIMEOUT") or "60")
        super().__init__(timeout_seconds=timeout_seconds)

    @property
    def provider_name(self) -> str:
        return "openrouter"

    @property
    def model_label(self) -> str:
        return self.model

    def _headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise AIAuthError("OPENROUTER_API_KEY is not set.")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-Title": self.app_name,
        }
        if self.site_url:
            headers["HTTP-Referer"] = self.site_url
        return headers

    async def check_health(self) -> bool:
        if not self.api_key:
            return False
        return await self._get_ok(
            f"{self.base_url}/key",
            headers={"Authorization": f"Bearer {self.api_key}"},
        )

    @staticmethod
    def _extract_response_text(data: Dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenRouter returned no choices.")
        message = (choices[0] or {}).get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            parts = [
                block.get("text", "") if isinstance(block, dict) else str(block)
                for block in content
            ]
            text = "".join(parts)
        else:
            text = str(content or "")
        if not text.strip():
            raise RuntimeError("OpenRouter returned an empty message.")
        return text

    async def _generate(
        self, content: Union[str, List[Dict[str, Any]]], as_json: bool
    ) -> Union[dict, list, str, Any]:
        headers = self._headers()
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
        }
        logger.info("Calling OpenRouter model '%s'", self.model)
        data = await self._post_json(url, payload, headers=headers)
        raw_text = self._extract_response_text(data)
        return self._format_output(raw_text, as_json=as_json)

    async def generate_text(self, prompt: str) -> Union[dict, list, Any]:
        return await self._generate(content=prompt, as_json=True)

    async def generate_with_image(
        self, prompt: str, image_bytes: bytes, as_json: bool = True
    ) -> Union[dict, list, str, Any]:
        if not image_bytes:
            raise ValueError("No image data provided.")
        mime_type = _detect_image_mime(image_bytes)
        b64_image = base64.b64encode(image_bytes).decode("utf-8")
        content = [
            {"type": "text", "text": prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{b64_image}"},
            },
        ]
        return await self._generate(content=content, as_json=as_json)


class FallbackAIClient(AIClient):
    """Tries configured AI providers in order until one succeeds."""

    def __init__(self, clients: Sequence[AIClient]):
        if not clients:
            raise ValueError("FallbackAIClient requires at least one client.")
        self.clients = list(clients)
        max_timeout = max(client.timeout_seconds for client in self.clients)
        super().__init__(timeout_seconds=max_timeout)

    @property
    def provider_name(self) -> str:
        return "+".join(client.provider_name for client in self.clients)

    @property
    def model_label(self) -> str:
        return " -> ".join(f"{c.provider_name}:{c.model_label}" for c in self.clients)

    async def check_health(self) -> bool:
        results = await asyncio.gather(*(client.check_health() for client in self.clients))
        return any(results)

    async def _run_with_fallback(
        self,
        op_name: str,
        runner: Callable[[AIClient], Awaitable[Any]],
    ) -> Any:
        last_exc: Optional[Exception] = None
        for index, client in enumerate(self.clients):
            try:
                return await runner(client)
            except Exception as exc:
                last_exc = exc
                if index + 1 < len(self.clients):
                    logger.warning(
                        "%s failed during %s (%s); falling back to %s.",
                        client.provider_name,
                        op_name,
                        exc,
                        self.clients[index + 1].provider_name,
                    )
        assert last_exc is not None
        raise last_exc

    async def generate_text(self, prompt: str) -> Union[dict, list, Any]:
        return await self._run_with_fallback(
            "generate_text", lambda client: client.generate_text(prompt)
        )

    async def generate_with_image(
        self, prompt: str, image_bytes: bytes, as_json: bool = True
    ) -> Union[dict, list, str, Any]:
        if not image_bytes:
            raise ValueError("No image data provided.")
        return await self._run_with_fallback(
            "generate_with_image",
            lambda client: client.generate_with_image(prompt, image_bytes, as_json=as_json),
        )


def get_ai_client() -> AIClient:
    """Create the configured AI client based on AI_PROVIDER and available keys."""
    provider = (os.getenv("AI_PROVIDER") or "auto").strip().lower()

    if provider == "gemini":
        return GeminiClient()
    if provider == "openrouter":
        return OpenRouterClient()
    if provider == "ollama":
        return OllamaClient()
    if provider != "auto":
        raise ValueError(
            f"Unsupported AI_PROVIDER '{provider}'. Expected one of: auto, gemini, openrouter, ollama."
        )

    cloud_clients: List[AIClient] = []
    if (os.getenv("GEMINI_API_KEY") or "").strip():
        cloud_clients.append(GeminiClient())
    if (os.getenv("OPENROUTER_API_KEY") or "").strip():
        cloud_clients.append(OpenRouterClient())

    if len(cloud_clients) > 1:
        return FallbackAIClient(cloud_clients)
    if len(cloud_clients) == 1:
        return cloud_clients[0]
    return OllamaClient()
