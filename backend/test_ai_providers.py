"""Live verification script for Gemini and OpenRouter API keys in backend/.env.

Run after adding GEMINI_API_KEY and OPENROUTER_API_KEY to backend/.env:
    .venv/bin/python test_ai_providers.py
    .venv/bin/python test_ai_providers.py --provider gemini
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import time
from typing import List, Tuple

from dotenv import load_dotenv
import httpx
from PIL import Image, ImageDraw

from ai_client import AIAuthError, AIClient, GeminiClient, OpenRouterClient


async def _print_gemini_models_hint(client: GeminiClient) -> None:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as http:
            resp = await http.get(
                f"{client.base_url}/models?pageSize=100",
                headers={"x-goog-api-key": client.api_key},
            )
            if resp.status_code == 200:
                names = [
                    m.get("name", "").removeprefix("models/")
                    for m in (resp.json().get("models") or [])
                    if "generateContent" in (m.get("supportedGenerationMethods") or [])
                ]
                if names:
                    print("  Available Gemini models on this key:", ", ".join(names))
    except Exception:
        pass


def _build_test_png() -> bytes:
    """Create a small high-contrast PNG for vision endpoint verification."""
    img = Image.new("RGB", (240, 100), color=(255, 248, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 230, 90], outline=(228, 87, 46), width=4)
    draw.text((70, 42), "TOMATO", fill=(30, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def _test_provider(name: str, client: AIClient, key_env: str, png_bytes: bytes) -> Tuple[str, bool]:
    key = (os.getenv(key_env) or "").strip()
    if not key:
        print(f"[{name}] SKIP - {key_env} is empty in backend/.env")
        return name, False

    print(f"[{name}] Testing model={client.model_label} (key length={len(key)})...")
    t0 = time.perf_counter()

    healthy = await client.check_health()
    print(f"  1. Health/Key check: {'PASS' if healthy else 'FAIL'}")

    text_ok = False
    try:
        text_res = await client.generate_text(
            'Return ONLY valid JSON: {"ok": true, "sample": "simmer"}'
        )
        text_ok = isinstance(text_res, dict) and text_res.get("ok") is True
        print(f"  2. Text JSON check:  {'PASS' if text_ok else 'UNEXPECTED'} -> {text_res}")
    except Exception as exc:
        print(f"  2. Text JSON check:  FAIL -> {exc}")
        if isinstance(client, GeminiClient):
            await _print_gemini_models_hint(client)
        if isinstance(exc, AIAuthError) or "404" in str(exc):
            print(f"[{name}] Skipping vision test after error to avoid extra API calls.\n")
            return name, False

    vision_ok = False
    try:
        vision_res = await client.generate_with_image(
            'Read the word shown in this image. Return ONLY valid JSON: {"word": "..."}',
            image_bytes=png_bytes,
            as_json=True,
        )
        vision_ok = isinstance(vision_res, dict) and bool(vision_res.get("word"))
        print(f"  3. Vision JSON check: {'PASS' if vision_ok else 'UNEXPECTED'} -> {vision_res}")
    except Exception as exc:
        print(f"  3. Vision JSON check: FAIL -> {exc}")

    elapsed = time.perf_counter() - t0
    passed = healthy and text_ok and vision_ok
    print(f"[{name}] Result: {'ALL PASSED' if passed else 'FAILED'} ({elapsed:.2f}s)\n")
    return name, passed


async def main(provider: str) -> int:
    load_dotenv(override=True)
    png_bytes = _build_test_png()
    results: List[Tuple[str, bool]] = []
    if provider in ("all", "gemini"):
        results.append(await _test_provider("Gemini", GeminiClient(), "GEMINI_API_KEY", png_bytes))
    if provider in ("all", "openrouter"):
        results.append(
            await _test_provider("OpenRouter", OpenRouterClient(), "OPENROUTER_API_KEY", png_bytes)
        )
    return 0 if results and all(ok for _, ok in results) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify Gemini and OpenRouter API keys.")
    parser.add_argument(
        "--provider",
        choices=("all", "gemini", "openrouter"),
        default="all",
        help="Which provider to test (default: all)",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.provider)))
