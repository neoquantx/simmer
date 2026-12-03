# Simmer

**Snap your fridge. Get three recipes you can cook right now.**

My flatmate asks the same question almost every day: *what should we eat?* Simmer answers it. Take a photo of your fridge or type what you have, pick breakfast, lunch, a snack, or dinner, and get exactly three recipes. Each one has short steps and a "need to buy" list, ranked by how little extra shopping it needs.

Simmer works with **free cloud AI keys** ([Google Gemini](https://aistudio.google.com) and [OpenRouter](https://openrouter.ai), with automatic fallback) or **100% locally** on **Gemma 3 4B** through [Ollama](https://ollama.com).

| | | | |
|---|---|---|---|
| ![Landing page](docs/screenshots/01-landing.png) | ![Kitchen](docs/screenshots/02-kitchen.png) | ![Three recipes](docs/screenshots/04-recipes.png) | ![Shopping list](docs/screenshots/05-shopping-list.png) |
| **Landing.** Straight into the kitchen. | **Kitchen.** Pick a meal, add what you have. | **Three ideas.** Fewest items to buy first. | **Shopping list.** Copy what is missing. |

## What it does

- **Fridge photo or typing.** Use the camera, pick a photo from your library, or type ingredients.
- **Four meals.** The clock picks breakfast, lunch, snacks, or dinner, and you can change it.
- **Your limits.** 15 minutes, spicy, one-pot, vegetarian, and ingredients you dislike.
- **Home-kitchen recipes.** Rice, dal, eggs, onion, roti, leftovers. No truffle oil unless you already have it.
- **Recipe box.** Save meals, or pull a recipe out of a screenshot of a social post.
- **No account.** Your pantry is remembered by session cookie, and the app installs on a phone like a normal app.

## How it works

```mermaid
flowchart LR
    B[Browser<br/>React PWA] -->|/api| A[FastAPI]
    A -->|photo and prompts| O[Gemini / OpenRouter<br/>or local Ollama]
    A -->|sessions, pantry,<br/>recipes| D[(MongoDB Atlas<br/>or SQLite)]
```

1. **One multimodal interface.** The AI client reads fridge photos, extracts recipes from screenshots, and returns recipe suggestions as JSON.
2. **Photos are checked first.** The model describes what is in the picture before listing anything. A chat screenshot or a document is turned away instead of becoming a made-up grocery list.
3. **Three recipes as JSON.** Your ingredients, the meal, and your limits go into one prompt. You confirm the ingredient list before cooking.
4. **Automatic provider fallback.** With `AI_PROVIDER=auto`, Simmer uses Gemini first and automatically falls back to OpenRouter if Gemini hits a rate limit or transient error. If neither cloud key is set, it falls back to local Ollama.

| Layer | Choice |
|---|---|
| Model | Google Gemini (`gemini-3.5-flash-lite`), OpenRouter (`openrouter/free`), or local Ollama (`gemma3:4b`) |
| API | FastAPI |
| Data | MongoDB Atlas, or a local SQLite file |
| UI | React, Vite, Tailwind CSS, installable PWA |

## Quick start

You need Python 3.10+ and Node.js 18+.

**1. Pick your AI backend**

- **Option A — Cloud APIs (no GPU needed):** Get a free API key from [Google AI Studio](https://aistudio.google.com) (`GEMINI_API_KEY`) and/or [OpenRouter](https://openrouter.ai) (`OPENROUTER_API_KEY`), and add them to `backend/.env`.
- **Option B — Local Ollama:** Install [Ollama](https://ollama.com/download) and pull the model (about 3.3 GB):

```bash
ollama pull gemma3:4b
```

If both `GEMINI_API_KEY` and `OPENROUTER_API_KEY` are empty, Simmer uses local Ollama automatically.

**2. Start the API:**

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # then add your API keys if using Option A
python test_ai_providers.py      # optional: verify Gemini and OpenRouter keys
python main.py
```

**3. Start the web app** in a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open **http://localhost:5173**. Keep both terminals running.

**4. Check it:** http://localhost:8000/api/health should show `"ai_ready": true` and the active `ai_provider`.

## Configuration

Settings live in `backend/.env`, copied from `backend/.env.example`. This file is ignored by git, so keep your keys there.

| Variable | Purpose |
|---|---|
| `DB_BACKEND` | `sqlite` for a local file (default), `mongo` for MongoDB Atlas |
| `MONGO_URI` | Atlas connection string, ending in `/simmer` |
| `AI_PROVIDER` | `auto` (Gemini → OpenRouter → Ollama), `gemini`, `openrouter`, or `ollama` |
| `AI_TIMEOUT` | Seconds to wait for cloud AI answers. Default `60` |
| `GEMINI_API_KEY` | Google AI Studio API key |
| `GEMINI_MODEL` | Gemini model ID. Default `gemini-3.5-flash-lite` |
| `OPENROUTER_API_KEY` | OpenRouter API key |
| `OPENROUTER_MODEL` | OpenRouter model ID. Default `openrouter/free` |
| `OLLAMA_BASE_URL` | Local Ollama URL. Default `http://localhost:11434` |
| `OLLAMA_MODEL` | Local Ollama model. Default `gemma3:4b` |
| `OLLAMA_TIMEOUT` | Seconds to wait for Ollama. Default `240` |
| `FRONTEND_ORIGINS` | Allowed CORS origins (comma-separated) |

`backend/.env.example` lists every option with its default.

**MongoDB Atlas:**

1. Create a free M0 cluster and a database user.
2. Under **Network Access**, allow your IP address (or `0.0.0.0/0` for serverless hosting).
3. Under **Connect**, then **Drivers**, then **Python**, copy the connection string into `MONGO_URI`, and set `DB_BACKEND=mongo`.

If Atlas can't be reached, the API falls back to SQLite and keeps running. `/api/health` shows which one is active.

## Install on a phone

- **Android, Chrome:** menu, then **Install app**.
- **iPhone, Safari:** Share, then **Add to Home Screen**.

The site must be on **HTTPS** for a phone to install it or use the camera. `localhost` on your own computer is the only exception.

## Project structure

```text
backend/
  main.py                Routes, sessions, pantry, recipe box, AI orchestration
  ai_client.py           Gemini, OpenRouter, Ollama, and fallback clients
  prompts.py             Prompts, including meal guidance
  storage.py             MongoDB, SQLite, and in-memory storage
  test_ai_providers.py   Verify Gemini and OpenRouter text + vision keys
frontend/
  src/
    components/          Landing, kitchen, camera, recipes, recipe box
    utils/               API client and meal helpers
  public/                Manifest, service worker, icons
```

<details>
<summary><strong>API reference</strong></summary>

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | API, database, and AI provider status |
| `GET` | `/api/session` | Load or create the visitor's kitchen |
| `POST` | `/api/session/enter` | Remember that the kitchen was opened |
| `POST` | `/api/ingredients-from-photo` | Ingredients from a photo, or a refusal if it isn't food |
| `POST` | `/api/suggest` | Three recipes for your ingredients, meal, and limits |
| `POST` | `/api/save-from-screenshot` | Save a recipe from a screenshot |
| `GET` / `POST` | `/api/pantry` | Read or save ingredients and dislikes |
| `GET` / `POST` | `/api/recipe-box` | List or save recipes |
| `DELETE` | `/api/recipe-box/{id}` | Remove a recipe |

Interactive docs: http://localhost:8000/docs

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

| Problem | Fix |
|---|---|
| `python main.py` says `Address already in use` | An old API is still running. Run `lsof -ti tcp:8000 \| xargs kill` and start again. |
| `ollama serve` says `address already in use` | Ollama is already running. Leave it. |
| Health shows `sqlite` instead of `mongo` | Your IP isn't allowed in Atlas Network Access. Add it and restart. |
| Suggestion returns `429` | Free-tier AI rate limit reached. Wait a moment or set both `GEMINI_API_KEY` and `OPENROUTER_API_KEY` for fallback. |
| Suggestion returns `504` | The model ran past `AI_TIMEOUT` / `OLLAMA_TIMEOUT`. Retry or raise the timeout. |
| No camera prompt | The camera needs HTTPS or `localhost`. Check the browser's site settings. |
| Blank page after an update | Reload twice, or clear site data in DevTools. |
| `code for hash blake2b was not found` | A harmless warning from some Python builds. |

</details>

## Known limits

- **Photo reading is a guess.** Vision models can miss a jar or name one wrong, so you always confirm the list.
- **Saved data stays tied to your browser session.** Restoring a pantry or recipe box on a different device isn't built yet.

## Privacy

There are no accounts. Photos are not saved to disk or the database by Simmer; when using cloud providers (`gemini` or `openrouter`), prompts and uploaded images are sent to that provider's API, and when using local Ollama (`AI_PROVIDER=ollama`), everything stays on your own machine. The database keeps only a random session id, your pantry, saved recipes, and suggestion history.

## License

[MIT](LICENSE) © 2026 Himanshu Nikam
