"""Simmer FastAPI Application.

Main entry point providing AI recipe recommendations, pantry management,
photo ingredient extraction, and screenshot recipe saving.
"""

from contextlib import asynccontextmanager
import logging
import os
from typing import Any, Dict, List, Optional
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

# Load environment variables early at module level
load_dotenv()

from ai_client import AIAuthError, AIRateLimitError, get_ai_client
from prompts import (
    MEAL_GUIDANCE,
    PHOTO_INGREDIENTS_PROMPT,
    PHOTO_SCENE_PROMPT,
    RECIPE_SYSTEM_PROMPT,
    SCREENSHOT_RECIPE_PROMPT,
)
from storage import StorageBackend, get_storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("simmer")

SESSION_COOKIE = "simmer_session"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
NOT_FOOD_MESSAGE = "This photo isn't a fridge or ingredients. Snap the shelves, or type what you have."

_FOOD_SCENE_WORDS = frozenset(
    {
        "food",
        "fridge",
        "refrigerator",
        "pantry",
        "kitchen",
        "counter",
        "shelf",
        "shelves",
        "plate",
        "bowl",
        "ingredient",
        "ingredients",
        "vegetable",
        "vegetables",
        "fruit",
        "fruits",
        "grocery",
        "groceries",
        "produce",
        "meal",
    }
)
_SCREEN_SCENE_WORDS = frozenset(
    {
        "screen",
        "screenshot",
        "document",
        "chat",
        "editor",
        "terminal",
        "browser",
        "laptop",
        "monitor",
        "code",
    }
)


def _scene_is_food(sentence: str) -> bool:
    cleaned = "".join(ch if ch.isalpha() else " " for ch in sentence.lower())
    words = set(cleaned.split())
    if words & _SCREEN_SCENE_WORDS:
        return False
    return bool(words & _FOOD_SCENE_WORDS)


def _clean_items(items: List[str], max_items: int = 50) -> List[str]:
    cleaned: List[str] = []
    seen = set()
    for raw in items:
        item = str(raw).strip()
        key = item.lower()
        if not item or key in seen:
            continue
        seen.add(key)
        cleaned.append(item[:80])
        if len(cleaned) >= max_items:
            break
    return cleaned


ai_client = get_ai_client()
storage: StorageBackend = get_storage()


def _raise_ai_http_error(exc: Exception, fallback_message: str) -> None:
    """Translate AI client errors into consistent HTTP responses."""
    if isinstance(exc, AIAuthError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI provider credentials are missing or invalid.",
        ) from exc
    if isinstance(exc, AIRateLimitError):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="AI provider rate limit reached. Please try again shortly.",
        ) from exc
    if isinstance(exc, ConnectionError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is currently unreachable. Please check your configuration.",
        ) from exc
    if isinstance(exc, TimeoutError):
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="AI model timed out. Please try again.",
        ) from exc
    logger.error("%s: %s", fallback_message, exc)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"{fallback_message}: {exc}",
    ) from exc


async def _read_uploaded_image(
    image: Optional[UploadFile], file: Optional[UploadFile]
) -> bytes:
    """Read and validate an uploaded image from 'image' or fallback 'file' field."""
    upload_file = image or file
    if upload_file is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No image file provided. Please upload an image using field 'image' or 'file'.",
        )
    image_bytes = await upload_file.read()
    if not image_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded image file is empty.",
        )
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Image is too large (max 10 MB). Try a smaller photo.",
        )
    return image_bytes


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan context for startup and shutdown procedures."""
    logger.info("Starting up Simmer backend application...")
    logger.info("Storage backend active: %s", storage.backend_name)
    logger.info(
        "AI provider active: %s (%s)", ai_client.provider_name, ai_client.model_label
    )

    ai_ready = await ai_client.check_health()
    if ai_ready:
        logger.info("AI provider '%s' is reachable.", ai_client.provider_name)
    else:
        logger.warning(
            "AI provider '%s' health check failed. Model calls may fail until configured.",
            ai_client.provider_name,
        )

    yield

    logger.info("Shutting down Simmer backend application...")


app = FastAPI(
    title="Simmer API",
    description="Backend API for Simmer, a fridge-to-dinner cooking assistant.",
    version="1.0.0",
    lifespan=lifespan,
)

FRONTEND_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "Accept", "X-Session-ID"],
)


# ---------------------------------------------------------
# Request & Response Schemas
# ---------------------------------------------------------


class SessionModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    session_id: Optional[str] = None
    sessionId: Optional[str] = None

    @property
    def resolved_session_id(self) -> Optional[str]:
        return self.session_id or self.sessionId


class SuggestRequest(SessionModel):
    ingredients: List[str] = Field(default_factory=list, description="Available pantry ingredients")
    dislikes: List[str] = Field(default_factory=list, description="Ingredients user dislikes or avoids")
    constraint: Optional[str] = Field(
        default=None,
        description="Optional cooking constraint ('15-min', 'spicy', 'one-pot', 'veg', etc.)",
    )
    meal: Optional[str] = Field(
        default=None, description="Meal to cook: breakfast, lunch, snack, or dinner"
    )


class PantrySaveRequest(SessionModel):
    ingredients: List[str] = Field(default_factory=list, description="Pantry ingredients list")
    dislikes: List[str] = Field(default_factory=list, description="Disliked ingredients list")


class RecipeSaveRequest(SessionModel):
    recipe: Dict[str, Any]


# ---------------------------------------------------------
# Exception Handlers
# ---------------------------------------------------------


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "error": exc.detail},
    )


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled server error: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "detail": "An internal server error occurred. Please try again later.",
            "error": str(exc),
        },
    )


# ---------------------------------------------------------
# Session Helpers
# ---------------------------------------------------------


def _session_view(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "session_id": record["session_id"],
        "entered": bool(record.get("entered")),
    }


def _is_https(request: Optional[Request]) -> bool:
    if request is None:
        return False
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return forwarded == "https" or request.url.scheme == "https"


def _with_session_cookie(
    payload: Dict[str, Any], session_id: str, request: Optional[Request] = None
) -> JSONResponse:
    response = JSONResponse(payload)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=session_id,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        max_age=60 * 60 * 24 * 365,
        path="/",
    )
    return response


def _lookup_session_id(request: Request, explicit: Optional[str] = None) -> str:
    for candidate in (
        explicit,
        request.headers.get("X-Session-ID"),
        request.cookies.get(SESSION_COOKIE),
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def _resolve_session_id(request: Request, explicit: Optional[str] = None) -> str:
    return _lookup_session_id(request, explicit) or str(uuid.uuid4())


def _require_session_id(request: Request, explicit: Optional[str] = None) -> str:
    session_id = _lookup_session_id(request, explicit)
    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="session_id is required.",
        )
    return session_id


# ---------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------


@app.get("/api/health")
async def health_check():
    """Health check endpoint reporting API, database, and AI provider status."""
    ai_ready = await ai_client.check_health()
    return {
        "status": "ok",
        "db_backend": storage.backend_name,
        "ai_provider": ai_client.provider_name,
        "ai_model": ai_client.model_label,
        "ai_ready": ai_ready,
        "ollama": ai_ready if ai_client.provider_name == "ollama" else False,
    }


@app.get("/api/session")
async def get_session(request: Request):
    """Load or create the kitchen session."""
    session_id = _resolve_session_id(request)
    record = await storage.get_or_create_session(session_id)
    return _with_session_cookie(_session_view(record), record["session_id"], request)


@app.post("/api/session/enter")
async def enter_session(request: Request):
    """Remember that this browser opened the kitchen."""
    session_id = _resolve_session_id(request)
    record = await storage.mark_entered(session_id)
    return _with_session_cookie(_session_view(record), record["session_id"], request)


@app.post("/api/ingredients-from-photo")
async def ingredients_from_photo(
    image: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
):
    """Analyze a photo of fridge or pantry contents to extract food ingredients."""
    image_bytes = await _read_uploaded_image(image, file)

    try:
        scene = await ai_client.generate_with_image(
            prompt=PHOTO_SCENE_PROMPT,
            image_bytes=image_bytes,
            as_json=False,
        )
        if not isinstance(scene, str) or not _scene_is_food(scene):
            logger.info("Photo rejected as not food: %s", scene)
            return {
                "is_food": False,
                "ingredients": [],
                "message": NOT_FOOD_MESSAGE,
            }

        extracted = await ai_client.generate_with_image(
            prompt=PHOTO_INGREDIENTS_PROMPT,
            image_bytes=image_bytes,
        )

        raw_items: List[Any] = []
        if isinstance(extracted, dict) and isinstance(extracted.get("ingredients"), list):
            raw_items = extracted["ingredients"]
        elif isinstance(extracted, list):
            raw_items = extracted

        ingredients_list = [
            item.lower() for item in _clean_items([str(x) for x in raw_items], max_items=12)
        ]

        if not ingredients_list:
            return {
                "is_food": False,
                "ingredients": [],
                "message": NOT_FOOD_MESSAGE,
            }

        return {"is_food": True, "ingredients": ingredients_list}

    except HTTPException:
        raise
    except Exception as exc:
        _raise_ai_http_error(exc, "Failed to extract ingredients from photo")


@app.post("/api/suggest")
async def suggest_recipes(body: SuggestRequest, request: Request):
    """Generate recipe suggestions matching available ingredients and preferences."""
    session_id = _resolve_session_id(request, body.resolved_session_id)
    await storage.get_or_create_session(session_id)

    ingredients = _clean_items(body.ingredients)
    dislikes = _clean_items(body.dislikes)

    try:
        ingredients_str = ", ".join(ingredients) if ingredients else "None"
        dislikes_str = ", ".join(dislikes) if dislikes else "None"
        constraint_str = body.constraint.strip() if body.constraint else "None"
        meal_key = (body.meal or "dinner").strip().lower()
        if meal_key not in MEAL_GUIDANCE:
            meal_key = "dinner"

        prompt = RECIPE_SYSTEM_PROMPT.format(
            ingredients=ingredients_str,
            dislikes=dislikes_str,
            constraint=constraint_str,
            meal=meal_key,
            meal_guidance=MEAL_GUIDANCE[meal_key],
        )

        model_response = await ai_client.generate_text(prompt)

        recipes: List[Dict[str, Any]] = []
        if isinstance(model_response, dict):
            raw_recipes = model_response.get("recipes", [])
            if isinstance(raw_recipes, list):
                recipes = raw_recipes
        elif isinstance(model_response, list):
            recipes = model_response

        await storage.save_pantry(
            session_id=session_id,
            ingredients=ingredients,
            dislikes=dislikes,
        )

        await storage.save_history(
            session_id=session_id,
            data={
                "ingredients_used": ingredients,
                "constraint_text": f"{meal_key}; {body.constraint or ''}".strip("; "),
                "recipes": recipes,
                "cooked": None,
            },
        )

        return _with_session_cookie({"recipes": recipes}, session_id, request)

    except HTTPException:
        raise
    except Exception as exc:
        _raise_ai_http_error(exc, "Failed to generate recipes")


@app.post("/api/save-from-screenshot")
async def save_from_screenshot(
    request: Request,
    session_id: Optional[str] = Form(None),
    sessionId: Optional[str] = Form(None),
    image: Optional[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
):
    """Extract a recipe from a screenshot and save it into the user's recipe box."""
    effective_session_id = _require_session_id(request, session_id or sessionId)
    image_bytes = await _read_uploaded_image(image, file)

    try:
        extracted = await ai_client.generate_with_image(
            prompt=SCREENSHOT_RECIPE_PROMPT,
            image_bytes=image_bytes,
        )

        if not isinstance(extracted, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Model did not return a valid recipe structure.",
            )

        if extracted.get("error"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Could not extract recipe: {extracted['error']}",
            )

        recipe_data = {
            "title": str(extracted.get("title") or "Screenshot Recipe").strip()[:200],
            "ingredients": extracted.get("ingredients") or [],
            "steps": extracted.get("steps") or [],
            "source": "screenshot",
        }

        saved_recipe = await storage.save_recipe(
            session_id=effective_session_id,
            recipe_data=recipe_data,
        )

        return {"recipe": saved_recipe}

    except HTTPException:
        raise
    except Exception as exc:
        _raise_ai_http_error(exc, "Failed to extract and save recipe from screenshot")


@app.get("/api/pantry")
async def get_pantry(
    request: Request,
    session_id: Optional[str] = None,
    sessionId: Optional[str] = None,
):
    """Retrieve the current pantry ingredients and dislikes for the session."""
    effective_session_id = _require_session_id(request, session_id or sessionId)
    try:
        pantry = await storage.get_pantry(effective_session_id)
        if pantry is None:
            return {
                "session_id": effective_session_id,
                "ingredients": [],
                "dislikes": [],
                "updated_at": None,
            }
        return pantry
    except Exception as exc:
        logger.error("Error fetching pantry for session %s: %s", effective_session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch pantry: {exc}",
        ) from exc


@app.post("/api/pantry")
async def save_pantry(body: PantrySaveRequest, request: Request):
    """Save or update pantry ingredients and dislikes."""
    effective_session_id = _resolve_session_id(request, body.resolved_session_id)
    ingredients = _clean_items(body.ingredients)
    dislikes = _clean_items(body.dislikes)
    try:
        updated = await storage.save_pantry(
            session_id=effective_session_id,
            ingredients=ingredients,
            dislikes=dislikes,
        )
        return _with_session_cookie(updated, effective_session_id, request)
    except Exception as exc:
        logger.error("Error saving pantry for session %s: %s", effective_session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save pantry: {exc}",
        ) from exc


@app.get("/api/recipe-box")
async def get_recipe_box(
    request: Request,
    session_id: Optional[str] = None,
    sessionId: Optional[str] = None,
):
    """Retrieve all saved recipes from the user's recipe box."""
    effective_session_id = _require_session_id(request, session_id or sessionId)
    try:
        recipes = await storage.get_recipe_box(effective_session_id)
        return {"recipes": recipes}
    except Exception as exc:
        logger.error("Error fetching recipe box for session %s: %s", effective_session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch recipe box: {exc}",
        ) from exc


@app.post("/api/recipe-box")
async def save_recipe_to_box(body: RecipeSaveRequest, request: Request):
    """Save a suggested or edited recipe into the user's recipe box."""
    session_id = _resolve_session_id(request, body.resolved_session_id)
    recipe = dict(body.recipe or {})
    title = str(recipe.get("title") or recipe.get("name") or "").strip()
    if not title:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A recipe needs a title or name.",
        )

    recipe.pop("_id", None)
    recipe.pop("session_id", None)
    recipe["title"] = title[:200]
    recipe.setdefault("source", "suggestion")
    if not recipe.get("ingredients"):
        recipe["ingredients"] = list(recipe.get("uses") or []) + list(recipe.get("need_to_buy") or [])

    try:
        saved = await storage.save_recipe(session_id=session_id, recipe_data=recipe)
        return _with_session_cookie({"recipe": saved}, session_id, request)
    except Exception as exc:
        logger.error("Error saving recipe for session %s: %s", session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save recipe: {exc}",
        ) from exc


@app.delete("/api/recipe-box/{recipe_id}")
async def delete_recipe(
    recipe_id: str,
    request: Request,
    session_id: Optional[str] = None,
    sessionId: Optional[str] = None,
):
    """Delete a recipe from the user's recipe box."""
    effective_session_id = _require_session_id(request, session_id or sessionId)
    try:
        deleted = await storage.delete_recipe(
            session_id=effective_session_id,
            recipe_id=recipe_id,
        )
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Recipe '{recipe_id}' not found in recipe box for this session.",
            )
        return {
            "success": True,
            "message": "Recipe deleted successfully",
            "id": recipe_id,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Error deleting recipe %s: %s", recipe_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete recipe: {exc}",
        ) from exc


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
