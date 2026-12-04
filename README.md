# ⚡ OmniQuest v1.0

<p align="center">
  <strong>Turn Any Topic or Course Document into a Timed, Server-Authoritative Learning Gauntlet</strong>
</p>

<p align="center">
  <a href="https://omniquest-ai.vercel.app"><img src="https://img.shields.io/badge/Demo-Live%20on%20Vercel-7928CA?style=for-the-badge&logo=vercel" alt="Live Demo" /></a>
  <a href="https://github.com/YashaangCodes/OmniQuest"><img src="https://img.shields.io/badge/Release-v1.0-00e5ff?style=for-the-badge" alt="Release v1.0" /></a>
  <img src="https://img.shields.io/badge/Next.js-16-000000?style=for-the-badge&logo=nextdotjs" alt="Next.js 16" />
  <img src="https://img.shields.io/badge/FastAPI-Python%203-009688?style=for-the-badge&logo=fastapi" alt="FastAPI" />
  <img src="https://img.shields.io/badge/AI-Gemini%203.1%20Flash%20Lite-4285F4?style=for-the-badge&logo=googlegemini" alt="Gemini 3.1 Flash Lite" />
</p>

**Live Application:** [https://omniquest-ai.vercel.app](https://omniquest-ai.vercel.app)  
**Repository:** [https://github.com/YashaangCodes/OmniQuest](https://github.com/YashaangCodes/OmniQuest)

**OmniQuest v1.0** is a full-stack, AI-powered gamified learning arena built with **Next.js** and **FastAPI**, powered by **Google Gemini (`gemini-3.1-flash-lite`)**. Players enter either a custom topic or an uploaded study document (`.pdf`, `.docx`, `.pptx`, or `.txt`), configure difficulty and gauntlet length, and battle through progressively harder tiers under server-enforced timers, checkpoint survival gates, tactical power-ups, and multimodal document grounding.

---


## 📸 Application Preview

Explore the OmniQuest learning arena, from configuring a custom gauntlet to tracking achievements and reviewing performance.

\<p align="center">   \<img src="assets/screenshots/home.png" width="49%" alt="OmniQuest Home and Setup Hub" />   \<img src="assets/screenshots/gameplay.png" width="49%" alt="OmniQuest Gameplay Arena" /> \</p>

\<p align="center">   \<img src="assets/screenshots/results.png" width="49%" alt="OmniQuest Game Results" />   \<img src="assets/screenshots/trophy-room.png" width="49%" alt="OmniQuest Trophy Room and Game History" /> \</p>

\<p align="center">
&#x20; \<a href="[https://omniquest-ai.vercel.app](https://omniquest-ai.vercel.app)">\<strong>🚀 Try OmniQuest Live\</strong>\</a>
\</p>

---

## Table of Contents

1. [Release Evolution: v0.5 → v0.9 → v1.0](#1-release-evolution-v05--v09--v10)
2. [Key Features](#2-key-features)
3. [Multimodal Document Ingestion & Gemini Vision Pipeline](#3-multimodal-document-ingestion--gemini-vision-pipeline)
4. [AI Generation & Grounding Behavior](#4-ai-generation--grounding-behavior)
5. [Gameplay Mechanics, Scoring, Checkpoints & Power-Ups](#5-gameplay-mechanics-scoring-checkpoints--power-ups)
6. [Trophy Room, Local History & Settings](#6-trophy-room-local-history--settings)
7. [System Architecture & Technology Stack](#7-system-architecture--technology-stack)
8. [Project Directory Structure](#8-project-directory-structure)
9. [Backend API Reference](#9-backend-api-reference)
10. [Environment Variables & Configuration](#10-environment-variables--configuration)
11. [Installation & Local Development](#11-installation--local-development)
12. [Deployment Instructions & Known Limitations](#12-deployment-instructions--known-limitations)
13. [Future Roadmap](#13-future-roadmap)
14. [Contributing & Acknowledgements](#14-contributing--acknowledgements)

---

## 1. Release Evolution: v0.5 → v0.9 → v1.0

| Capability | OmniQuest v0.5 | OmniQuest v0.9 (Beta) | OmniQuest v1.0 |
| :--- | :--- | :--- | :--- |
| **Gauntlet Lengths** | Fixed 20 questions | Dynamic `5`, `10`, `15`, or `20` questions | Dynamic `5`, `10`, `15`, or `20` questions across 1–4 tiers |
| **Scoring & Timing Authority** | Client-driven timers | Monotonic server-authoritative timers + `1.0s` grace buffer | Monotonic server-authoritative timers, lock-guarded sessions, atomic rollback |
| **Difficulty & Checkpoints** | Single threshold curve | 4 difficulties (`Easy`–`Expert`) + checkpoint gates & power-up quotas | Preserved 4 difficulties, checkpoint gates, power-up quotas & idempotent retries |
| **Document Ingestion** | Basic text extraction | Text-layer PDF/DOCX/TXT/PPTX + sanitization | Structural OOXML/PDF parser, ZIP-bomb & pixel-cap guards, chart XML & speaker notes |
| **Visual & Scanned Content** | Unsupported | Unsupported | **Gemini Vision batch OCR + diagram/chart/equation extraction + cached unified context** |
| **Document Authority** | Client-resent `source_text` | Client-resent `source_text` | **Server-side `TempDocumentStore` with opaque `document_id` + `document_token` & session binding** |
| **UI & Persistence** | Basic quiz flow | Arena UI + `localStorage` Trophy Room | Responsive viewport-locked shell, stale-upload guard, retry-safe generation, Trophy Room |

---

## 2. Key Features

- **Topic or Document-Driven Gauntlets:** Generate quizzes from any topic prompt, or upload study notes, slides, and PDFs (with optional topic focus or automatic primary-topic detection).
- **Multimodal Document Understanding:** Handles text-based PDFs, scanned/image-only PDFs, DOCX files (including nested tables and embedded images), PPTX decks (including grouped shapes, native chart XML, and speaker notes), and UTF-8/Latin-1 TXT files.
- **Strict Grounding vs. AI Enhanced Modes:** Choose `Strict Material Only` to lock every question strictly to your uploaded source, or `AI Enhanced` to blend uploaded material with foundational context.
- **Server-Authoritative Fairness Engine:** All active question clocks (`20.0s`), Time Freeze extensions (`+5.0s`), Speed IP calculations, Streak Fire bonuses, checkpoint eliminations, answer validation, and power-up quotas are adjudicated on the backend using monotonic clocks and per-session locks.
- **Pre-Validated Tactical Power-Ups:** `AI Hint` (pre-generated alongside the gauntlet when permitted by difficulty), `50 / 50` (cached server-side elimination of two distractors), and `Time Freeze` (`+5.0s` clock pause per active question).
- **Client-Side Trophy Room & Settings:** Tracks total Insight Points, Level progression (`1,000 IP` per level), milestone achievements, recent match history, audio/reduced-motion settings, and full guest data reset in browser `localStorage`.

---

## 3. Multimodal Document Ingestion & Gemini Vision Pipeline

OmniQuest v1.0 processes uploaded documents through a staged, security-hardened pipeline across [`backend/document_parser.py`](backend/document_parser.py), [`backend/document_store.py`](backend/document_store.py), [`backend/visual_extractor.py`](backend/visual_extractor.py), and [`backend/vision_service.py`](backend/vision_service.py).

```mermaid
flowchart TD
    Upload["POST /upload-document (PDF / DOCX / PPTX / TXT)"] --> Guards["Size Cap (10 MB) + ZIP/Image Header Guards"]
    Guards --> Parse["Structural Extraction (Text, Tables, PPTX Charts/Notes, PDF Page Markers)"]
    Parse --> Store["TempDocumentStore (Opaque document_id + SHA-256 document_token)"]
    Store --> Generate["POST /generate-game"]
    Generate -->|"Has visual/scanned assets"| VisualPrep["Visual Asset Prep (Bounded PDF Batches + Pillow Normalization)"]
    VisualPrep --> Vision["Gemini Vision Batch Extractor (OCR, Diagrams, Charts, Equations)"]
    Vision --> Cache["Cache VisionResult + Merge UnifiedDocumentContext (<= 100k chars)"]
    Generate -->|"Text-only"| Unified["UnifiedDocumentContext (Server-Authoritative)"]
    Cache --> Unified
    Unified --> AI["Topic ID / Relevance Check -> Gauntlet Generation"]
```

### Supported Formats & Structural Extraction
- **PDF (`.pdf`):** Extracts page text with `[Page N]` markers via `pypdf` and classifies pages as text-only, mixed, scanned/image-heavy, or blank. Scanned and visual pages are queued for Gemini Vision extraction.
- **Word (`.docx`):** Preserves natural document reading order via `python-docx` `iter_inner_content()`, recursively extracts nested tables, records embedded image anchors, and preserves raw archive bytes for lazy Vision extraction.
- **PowerPoint (`.pptx`):** Traverses slides in order, recursively unpacks grouped shapes (`GroupShape`), extracts native OpenXML chart series/categories, captures speaker notes, and catalogs embedded raster images.
- **Plain Text (`.txt`):** Decodes UTF-8 (with BOM) or Latin-1 text and validates usable alphanumeric content.

### Visual Asset Preparation & Gemini Vision Extraction
- **PDF Batching:** Slices up to `20` visual PDF pages (`MAX_VISUAL_PDF_PAGES`) into `5`-page sub-PDF batches (`12 MB` max per batch, `24 MB` cumulative).
- **OOXML Image Normalization:** Extracts up to `15` deduplicated embedded raster images (`PNG`, `JPEG`, `WEBP`, `GIF`, `BMP`, `TIFF`) using Pillow (`EXIF` orientation normalization, alpha flattening, max edge `1536 px`, max `2 MB` per normalized image). Decorative micro-icons (`<= 48 px` and `<= 1 KB`) and unsupported vector formats (`.svg`, `.emf`, `.wmf`) are skipped safely.
- **Vision Batch Processing:** Sends image batches (up to `5` images per batch) or PDF batches to `gemini-3.1-flash-lite` using structured output (`VisionBatchResponse`) to extract:
  - `ocr_text` (printed or handwritten text not already captured by Python text extraction),
  - `visual_description` (figures, screenshots, illustrations, visual tables),
  - `diagram_relationships` (nodes, arrows, workflows, hierarchies),
  - `chart_interpretation` (axes, trends, legends, numeric takeaways),
  - `equation_interpretation` (mathematical/chemical formulas rendered as images).
- **Caching & Failure Policy:** Vision extraction runs lazily on `/generate-game`, caches results per `document_id` with single-flight coordination for concurrent requests, fails cleanly with HTTP `502` on total Vision failure or HTTP `400` if a scanned-only document yields no usable evidence (never substituting unrelated fallback questions).

### Security Safeguards & Authoritative Document Storage
- **Upload & Context Ceilings:** `10 MB` default upload cap (`MAX_UPLOAD_SIZE_BYTES`), `100,000` character context budget (`MAX_DOCUMENT_CHARS` / `MAX_UNIFIED_CONTEXT_CHARS`), and prompt-injection sanitization in `sanitize_document_text()`.
- **Archive & Pixel Bomb Protection:** Rejects unsafe OOXML ZIP archives (`> 2,000` entries, `> 25 MB` per entry, `> 100 MB` uncompressed total, compression ratio `> 100x` above `64 KB`, or path traversal) and oversized raster headers (`> 25,000,000` pixels or `> 10,000 px` dimension).
- **Authoritative Server Binding:** `/upload-document` issues a paired `document_id` and high-entropy `document_token` (stored hashed with SHA-256 and compared via constant-time `hmac.compare_digest`). When both are passed to `/generate-game`, the server ignores any client-submitted `source_text`, uses the server-stored `UnifiedDocumentContext`, and binds the document atomically to the created game session with rollback protection if binding fails. Unbound/stored documents expire after `30 minutes` (`1800s`) or under LRU/capacity eviction (`50` documents / `200 MB` max).

---

## 4. AI Generation & Grounding Behavior

All AI calls in [`backend/gemini_service.py`](backend/gemini_service.py) use **`gemini-3.1-flash-lite`** via the official `google-genai` SDK with structured Pydantic response schemas:

- **Direct Unified-Context Grounding:** OmniQuest passes the sanitized, unified document text (up to `100,000` characters) directly to Gemini rather than using an external vector database.
- **Automatic Topic Identification:** When a document is uploaded with an empty topic field, Gemini identifies a concise primary topic (`<= 50` chars) during generation (or falls back to heuristic heading extraction in offline mode) and rejects ambiguous/unusable inputs with HTTP `400`.
- **Topic–Document Relevance Gate:** When a user supplies *both* a topic and a document, Gemini validates relevance before generating questions and returns HTTP `400` if the topic is unrelated to the uploaded file.
- **Generation Modes:**
  - **Strict Material Only:** Constrains all questions, answers, explanations, and hints strictly to facts present in the uploaded document (`text + Vision evidence`). If Gemini fails or the document lacks sufficient material, the server returns an explicit error (`400` / `500` / `502`) and **never** serves unrelated fallback trivia.
  - **AI Enhanced:** Uses the uploaded document as the primary anchor while allowing Gemini to incorporate foundational domain knowledge when needed. If Gemini is unavailable in standard topic or `AI Enhanced` mode, OmniQuest gracefully slices [`backend/fallback_gauntlet.json`](backend/fallback_gauntlet.json) to the requested question count so the UI remains playable.
- **Pre-Generated Hints & Answer Integrity:** When difficulty grants AI Hints (`Easy` or `Medium`), subtle 1-sentence clues are pre-generated in the same Gemini response, validated so they never leak the answer verbatim, stripped from public responses (`to_public_questions`), and served instantly by `/use-hint`. Correct answer placement across options A–D is shuffled with bounded randomness (`max_consecutive` and `max_total` constraints).

---

## 5. Gameplay Mechanics, Scoring, Checkpoints & Power-Ups

### Gauntlet Lengths & Tier Progression
Players select **`5`, `10`, `15`, or `20` questions**. Tiers scale deterministically every 5 stages:

| Length | Tiers Included | Checkpoint Stages |
| :--- | :--- | :--- |
| **5 Questions** | Tier 1 (`Stages 1–5`) | None (Stage 5 completes run) |
| **10 Questions** | Tiers 1–2 (`Stages 1–10`) | Stage 5 |
| **15 Questions** | Tiers 1–3 (`Stages 1–15`) | Stages 5, 10 |
| **20 Questions** | Tiers 1–4 (`Stages 1–20`) | Stages 5, 10, 15 |

### Difficulty Modes, Checkpoint Thresholds & Power-Up Quotas

Checkpoint requirements measure **tier-local Insight Points** (the tier meter resets to `0` upon clearing each checkpoint; `None` indicates automatic advancement):

| Difficulty | Tier 1 Gate (Stage 5) | Tier 2 Gate (Stage 10) | Tier 3 Gate (Stage 15) | AI Hint | 50 / 50 | Time Freeze |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Easy** | Automatic (`None`) | Automatic (`None`) | `300 IP` | `2` | `2` | `2` |
| **Medium** | `150 IP` | `250 IP` | `300 IP` | `1` | `1` | `2` |
| **Hard** | `300 IP` | `350 IP` | `400 IP` | `0` | `0` | `2` |
| **Expert** | `300 IP` | `400 IP` | `500 IP` | `0` | `0` | `0` |

### Scoring & Server-Authoritative Timer
- **Per-Stage Clock:** Each stage starts only when `/start-stage` is invoked (`20.0s` limit + `1.0s` server network grace buffer). Reading explanations between stages does **not** consume the next question's timer.
- **Base IP:** `+100 IP` per correct answer.
- **Speed Bonus IP:** Up to `+100 IP`, calculated server-side as `round(remaining_seconds) * 5`, clamped to `[0, 100]` (`client-supplied timing values are ignored`).
- **Streak Fire Multiplier:** Reaching **3 consecutive correct answers** activates Streak Fire, awarding an additional **`+50 IP` Streak Bonus** on the 3rd and every subsequent consecutive correct answer until an incorrect answer or timeout.
- **Time Freeze:** Adds `+5.0s` to the active stage's authoritative deadline without carrying over to later stages.
- **Idempotency & Forfeit Safety:** Power-up calls and duplicate submissions on the same stage are idempotent; failed hints (`is_available=false`) do not consume quota; `/forfeit-game` locks the session immediately.

---

## 6. Trophy Room, Local History & Settings

Implemented in [`frontend/lib/game-storage.ts`](frontend/lib/game-storage.ts), [`frontend/components/omniquest/trophy-room.tsx`](frontend/components/omniquest/trophy-room.tsx), and [`frontend/components/omniquest/settings-modal.tsx`](frontend/components/omniquest/settings-modal.tsx):

- **Client-Side Guest Storage (`localStorage`):**
  - `omniquest_game_history`: Stores up to the **50 most recent runs** (`topic`, `difficulty`, `stagesCompleted`, `totalStages`, `score`, `accuracy`, `bestStreak`, `durationSeconds`, `isForfeit`).
  - `omniquest_settings`: Persists user toggles (`soundEnabled`, `reducedMotion`).
- **Level Progression:** `Level 01` starts at `0 IP` and levels up every **`1,000` total IP** banked across runs.
- **4 Unlockable Milestones:**
  - **Combo Starter:** Reach a 3-answer streak in any gauntlet.
  - **Sharp Mind:** Complete a gauntlet of at least 5 stages (non-forfeit).
  - **Point Hoarder:** Earn 5,000 total Insight Points across all runs.
  - **Perfect Recall:** Achieve 100% accuracy in a non-forfeit gauntlet of at least 5 stages.
- **Data Reset & Live Info:** Settings exposes current App Version (`OmniQuest v1.0.0`), active Backend API URL, and a two-step confirmation reset button (`clearAllGuestData`) that wipes both `localStorage` keys.

---

## 7. System Architecture & Technology Stack

### Frontend Stack
| Technology | Purpose |
| :--- | :--- |
| **Next.js `16.4.6` & React `19`** | App Router client/SSR shell and responsive knowledge arena UI |
| **TypeScript `5.7.3`** | End-to-end typed API contracts and gameplay state |
| **Tailwind CSS `4.3.3`** | Responsive viewport-locked layout and custom dark arena styling |
| **`@base-ui/react` & `lucide-react`** | Accessible UI primitives and iconography |
| **`@vercel/analytics`** | Production web analytics integration |
| **Vitest `5.1.2` + React Testing Library** | Frontend component, layout, and upload regression tests |

### Backend Stack
| Technology | Purpose |
| :--- | :--- |
| **FastAPI & Uvicorn** | REST API endpoints, CORS middleware, HTTP timing telemetry |
| **Pydantic `v2`** | Request/response validation and Gemini structured output schemas |
| **`google-genai`** | `gemini-3.1-flash-lite` text + multimodal Vision inference |
| **`pypdf`, `python-docx`, `python-pptx`** | PDF, Word, and PowerPoint structural text/table/chart/notes extraction |
| **`Pillow` (`PIL`)** | Image header validation, EXIF/color normalization, bounded resizing |
| **`pytest`** | Comprehensive backend unit, security, timing, and integration test suite |

---

## 8. Project Directory Structure

```text
omniquest-mvp/
├── README.md
├── backend/
│   ├── main.py                              # FastAPI v1.0 app, CORS, endpoints, session & bind logic
│   ├── game_logic.py                        # Schemas, sanitization, scoring, tiers, bounded shuffle
│   ├── gemini_service.py                    # gemini-3.1-flash-lite prompts, relevance, Vision & generation
│   ├── document_parser.py                   # PDF, DOCX, PPTX, TXT parsing + ZIP/image security guards
│   ├── document_store.py                    # Temporary document store (ID/token, TTL, LRU, Vision cache)
│   ├── visual_extractor.py                  # Bounded PDF page batching & Pillow image normalization
│   ├── vision_service.py                    # Gemini Vision batch extraction & unified context merger
│   ├── fallback_gauntlet.json               # Offline sample gauntlet fallback
│   ├── requirements.txt                     # Python backend dependencies
│   └── tests/                               # 17 backend pytest modules
│       ├── test_ai_hint_overhaul.py
│       ├── test_api.py
│       ├── test_document_parser.py
│       ├── test_document_sanitization.py
│       ├── test_document_topic_rules.py
│       ├── test_game_logic.py
│       ├── test_gemini_service.py
│       ├── test_performance_instrumentation.py
│       ├── test_phase3_optimizations.py
│       ├── test_phase4_multimodal_ingestion.py
│       ├── test_phase5a_visual_extractor.py
│       ├── test_phase5b_vision_service.py
│       ├── test_phase5c_multimodal_integration.py
│       ├── test_photosynthesis_rag.py
│       ├── test_powerups_and_streak.py
│       ├── test_server_timing.py
│       └── test_tier_progression.py
└── frontend/
    ├── .env.example                         # NEXT_PUBLIC_API_BASE_URL template
    ├── next.config.mjs                      # Next.js configuration
    ├── package.json                         # OmniQuest v1.0.0 frontend package manifest (pnpm@12.3.4)
    ├── tsconfig.json
    ├── vitest.config.ts
    ├── vitest.setup.ts
    ├── app/
    │   ├── globals.css
    │   ├── layout.tsx                       # Root metadata ("OmniQuest v1.0 — Knowledge Arena")
    │   └── page.tsx
    ├── components/
    │   ├── omniquest/
    │   │   ├── answer-button.tsx
    │   │   ├── arena-top-bar.tsx
    │   │   ├── gameplay-arena.tsx
    │   │   ├── how-to-play-modal.tsx
    │   │   ├── omniquest-app.tsx
    │   │   ├── power-ups-bar.tsx
    │   │   ├── question-round.tsx
    │   │   ├── results-screen.tsx
    │   │   ├── settings-modal.tsx
    │   │   ├── setup-screen.tsx
    │   │   ├── stage-ladder.tsx
    │   │   └── trophy-room.tsx
    │   └── ui/button.tsx
    ├── lib/
    │   ├── api.ts                           # Typed backend client
    │   ├── game-storage.ts                  # localStorage history, stats, achievements & settings
    │   ├── quiz-data.ts                     # Gameplay constants, quotas & types
    │   └── utils.ts
    ├── public/                              # Static icons & placeholder SVGs
    └── __tests__/                           # Vitest frontend test suites
        ├── layout-and-setup.test.tsx
        ├── multimodal-upload.test.tsx
        └── results-screen.test.tsx
```

---

## 9. Backend API Reference

All endpoints accept and return JSON (except `/upload-document`, which accepts `multipart/form-data`):

| Method & Path | Description | Key Request Fields | Key Response Fields |
| :--- | :--- | :--- | :--- |
| `POST /upload-document` | Validates size/format, extracts text/visual metadata, stages file in `TempDocumentStore` | `file` (`UploadFile`: `.pdf`, `.docx`, `.pptx`, `.txt`) | `filename`, `text`, `character_count`, `word_count`, `document_id`, `document_token`, `has_visual_content`, `is_scanned_only`, `unit_count` |
| `POST /generate-game` | Resolves authoritative doc (running cached Vision if needed), creates session & binds doc | `topic`, `target_level`, `question_count` (`5\|10\|15\|20`), `difficulty`, `generation_mode`, `document_id`, `document_token`, legacy `source_text` | `session_id`, `topic`, `difficulty`, `power_up_limits`, `question_count`, `gauntlet` (stripped public questions), `tier_checkpoints`, `tier_target_ip`, `tier_progression_thresholds`, `is_fallback` |
| `POST /start-stage` | Starts or idempotently reads the monotonic timer for the active stage | `session_id`, `stage_number` | `session_id`, `stage_number`, `time_limit_seconds`, `remaining_seconds`, `is_active` |
| `POST /submit-answer` | Grades answer under session lock, evaluates timer/checkpoints/streak, returns explanation | `session_id`, `stage_number`, `selected_option` *(optional timing hints ignored by server)* | `is_correct`, `correct_answer`, `explanation`, `current_streak`, `streak_fire_active`, `base_ip_awarded`, `speed_ip_awarded`, `streak_ip_awarded`, `points_awarded`, `total_ip_awarded`, `tier_local_ip`, `tier_required_ip`, `tier_progress_percent`, `checkpoint_passed`, `is_checkpoint_stage`, `is_game_over` |
| `POST /use-hint` | Reveals pre-generated hint for active stage (no runtime Gemini call) | `session_id`, `stage_number` | `hint`, `is_available`, `message`, `remaining_hints` |
| `POST /use-50-50` | Eliminates two incorrect options (cached & idempotent per stage) | `session_id`, `stage_number` | `options_to_remove`, `remaining_fifty_fifty` |
| `POST /use-freeze` <br> `POST /use-time-freeze` | Both routes are active aliases; pauses active stage timer by `5.0s` | `session_id`, `stage_number` | `is_frozen`, `freeze_duration_seconds`, `remaining_time_freezes` |
| `POST /forfeit-game` | Marks session forfeited so further power-ups/answers are rejected | `session_id` | `session_id`, `status`, `message` |

---

## 10. Environment Variables & Configuration

### Backend Environment Variables

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `GEMINI_API_KEY` | Recommended | `None` | Google Gemini API key. If omitted, offline heuristic/fallback logic runs for supported non-strict flows. |
| `FRONTEND_ORIGIN` | Production | `http://localhost:3000` | Comma-separated allowed CORS origins (`*` entries are ignored). `http://localhost:3000` is always included. |
| `MAX_UPLOAD_SIZE_BYTES` | Optional | `10485760` (`10 MB`) | Maximum allowed uploaded document byte size. |
| `MAX_DOCUMENT_CHARS` | Optional | `100000` | Maximum allowed sanitized text length for legacy `source_text`. |
| `MAX_VISUAL_PDF_PAGES` | Optional | `20` | Maximum number of visual PDF pages prepared per uploaded PDF for Vision processing. |
| `MAX_UNIFIED_CONTEXT_CHARS` | Optional | `100000` | Maximum unified text + Vision context character ceiling passed downstream. |

### Frontend Environment Variables

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `NEXT_PUBLIC_API_BASE_URL` | Optional (local) / Required (prod) | `http://127.0.0.1:8000` | Base URL of the running FastAPI backend server (see [`frontend/.env.example`](frontend/.env.example)). |

---

## 11. Installation & Local Development

### Prerequisites
- **Python 3.10+** (verified on Python `3.15.1`)
- **Node.js 20+** and **pnpm** (`pnpm@12.3.4` configured in [`frontend/package.json`](frontend/package.json); if `pnpm` is not already installed, run `npm install -g pnpm`)
- A **Google Gemini API key** from Google AI Studio (optional for offline fallback mode; required for live Gemini topic/document generation and Vision extraction)

### 1. Clone the Repository

```bash
git clone https://github.com/YashaangCodes/OmniQuest.git
cd OmniQuest
```

*(If your local checkout uses the project directory directly, ensure your shell is in the repository root containing `backend/` and `frontend/`.)*

### 2. Backend Setup

**Windows PowerShell:**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
$env:GEMINI_API_KEY = "your_gemini_api_key_here"
cd backend
uvicorn main:app --reload --port 8000
```

**macOS / Linux (bash/zsh):**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
export GEMINI_API_KEY="your_gemini_api_key_here"
cd backend
uvicorn main:app --reload --port 8000
```

The FastAPI interactive OpenAPI docs will be available at `http://127.0.0.1:8000/docs`.

### 3. Frontend Setup

Open a second terminal at the repository root:

```powershell
# Optional: create frontend/.env.local if your backend runs on a non-default URL
Copy-Item frontend\.env.example frontend\.env.local

pnpm --dir frontend install
pnpm --dir frontend dev
```

*(On macOS/Linux, use `cp frontend/.env.example frontend/.env.local`.)*

Open [http://localhost:3000](http://localhost:3000) in your browser.

### 4. Running Tests & Verification

**Backend Test Suite (`pytest`):**
```powershell
# From repository root (Windows PowerShell)
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe -m pytest backend\tests
```
```bash
# Or from inside backend/ (cross-platform)
cd backend && python -m pytest tests
```

**Frontend Tests, Typecheck & Production Build:**
```bash
pnpm --dir frontend test
cd frontend && npx tsc --noEmit
pnpm --dir frontend build
```

---

## 12. Deployment Instructions & Known Limitations

### Deployment Notes
No vendor-specific deployment manifest (`vercel.json`, `render.yaml`, `Dockerfile`, or `Procfile`) is bundled in the repository; deploy the two services independently:
1. **Frontend (Vercel / Node host):**
   - Root Directory: `frontend`
   - Install Command: `pnpm install`
   - Build Command: `pnpm build` (`next build --webpack`)
   - Environment Variable: `NEXT_PUBLIC_API_BASE_URL=https://<your-backend-domain>`
2. **Backend (Render / Railway / Fly.io / VM with single worker):**
   - Install Command: `pip install -r backend/requirements.txt`
   - Start Command (run from `backend/`): `uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`
   - Environment Variables: `GEMINI_API_KEY=<your-key>`, `FRONTEND_ORIGIN=https://<your-frontend-domain>`

### Known Limitations (v1.0)
1. **Non-Persistent In-Memory / Temporary Server State:** Active game sessions (`sessions` dictionary) and staged uploads (`TempDocumentStore`, `30 min` TTL, `50` docs / `200 MB` cap) live in process memory and temporary disk files. Server restarts clear active runs and uploaded references.
2. **Single-Worker Requirement:** Because session state, locks, and document metadata are process-local, horizontal scaling or running multiple Uvicorn/Gunicorn workers without shared external storage will cause `404` session/document lookup errors across workers.
3. **Guest Mode Only (No Auth or Persistent Database):** Player stats, level progression, milestones, and the last 50 runs persist strictly in browser `localStorage`. There is no user authentication, cross-device sync, or global leaderboard.
4. **No Built-In Per-IP Rate Limiting:** Upload sizes, ZIP expansion ratios, image pixel dimensions, and Vision batch concurrency are strictly bounded, but HTTP per-IP rate limiting is expected to be handled by your reverse proxy / edge platform.
5. **Bounded Multimodal Scope & Vector Images:** Vision processing caps at `20` PDF pages and `15` unique raster images per document by default; vector image formats (`.svg`, `.emf`, `.wmf`) are skipped from raster Vision analysis. Automated test suites thoroughly mock Gemini API interactions, while live Gemini behavior depends on `GEMINI_API_KEY` availability and upstream API quotas.

---

## 13. Future Roadmap

- **Persistent Cloud Backend & Auth:** User accounts, PostgreSQL/Supabase run persistence, and global topic leaderboards.
- **Distributed Session & Upload Storage:** Redis/object-store backing to enable multi-worker / multi-instance backend scaling and per-IP rate limiting.
- **Extended Study Modes:** Exportable study review summaries, spaced-repetition decks, and head-to-head multiplayer gauntlets.

---

## 14. Contributing & Acknowledgements

### Contributing
Contributions, bug reports, and pull requests are welcome:
1. Fork [YashaangCodes/OmniQuest](https://github.com/YashaangCodes/OmniQuest).
2. Create a feature branch (`git checkout -b feature/your-feature`).
3. Ensure backend tests (`cd backend && python -m pytest tests`), frontend tests (`pnpm --dir frontend test`), `tsc --noEmit`, and `pnpm --dir frontend build` pass.
4. Submit a clear Pull Request describing your changes.

### Acknowledgements
- **[Google Gemini](https://ai.google.dev/)** (`gemini-3.1-flash-lite`) for fast structured quiz and multimodal Vision generation.
- **[FastAPI](https://fastapi.tiangolo.com/)** & **[Pydantic](https://docs.pydantic.dev/)** for type-safe API validation and server timing control.
- **[Next.js](https://nextjs.org/)**, **[Tailwind CSS](https://tailwindcss.com/)**, and **[Lucide](https://lucide.dev/)** for the dark-arena UI.
- **[pypdf](https://pypdf.readthedocs.io/)**, **[python-docx](https://python-docx.readthedocs.io/)**, **[python-pptx](https://python-pptx.readthedocs.io/)**, and **[Pillow](https://python-pillow.org/)** for document and visual asset parsing.

---

<p align="center">
  <b>Built for learners, challengers, and curious minds.</b><br/>
  <sub>OmniQuest v1.0</sub>
</p>
