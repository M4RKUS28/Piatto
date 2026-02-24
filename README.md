# Piatto — AI-Powered Recipe & Cooking Assistant

<img src="frontend/public/logo_idea_2_no_bg.png" width="220" />

> **From Chaos to Culinary Excellence**

Piatto is a fullstack, self-hosted AI cooking assistant. Tell it what you have or what you feel like eating — it generates personalized recipes, produces step-by-step cooking instructions, and creates food images, all powered by a multi-agent AI pipeline built on Google ADK + Gemini 2.5 Flash.

---

## Features

- **AI Recipe Generation** — Describe a dish or list your ingredients; the recipe agent returns multiple tailored recipes
- **Step-by-Step Instructions** — A dedicated instruction agent builds a full cooking guide with timers per step
- **Recipe Images** — An image agent generates a photo for each recipe in the background
- **Interactive Cooking Chat** — Ask follow-up questions (substitutions, techniques, timing) mid-cook
- **Recipe Library** — Save and organise recipes into custom collections
- **Voice Assistant** — Hands-free interaction via Gemini Live API
- **Multilingual** — i18next (English & German)

---

## Tech Stack

| Layer | Technology |
|---|---|
| **Frontend** | React 19, Vite 7, Tailwind CSS 4, React Router 6, Axios, Framer Motion, Lottie |
| **Backend** | FastAPI, Uvicorn, SQLAlchemy 2.0 async, aiomysql, Pydantic v2, Authlib, JWT |
| **AI / Agents** | Google ADK, Gemini 2.5 Flash — Recipe · Instruction · Image · Chat · Image-Analyser agents |
| **Database** | MySQL 8.4 |
| **Object Storage** | MinIO (S3-compatible) — private bucket + public bucket, accessed via boto3 |
| **Reverse Proxy** | nginx 1.27 — rate limiting (global / auth / upload / polling zones), bot blocking, SPA fallback |
| **Container** | Docker, Docker Compose |
| **CI/CD** | GitHub Actions → DockerHub; Watchtower for zero-downtime auto-updates |

---

## Architecture

```
Browser
  │
  ▼
nginx (port 80)
  ├─ /api/*       → FastAPI backend (port 8080)
  ├─ /assets/*    → static files (immutable cache)
  └─ /*           → React SPA (index.html fallback)

FastAPI
  ├─ MySQL 8.4    – users, recipes, collections, instruction steps
  ├─ MinIO        – piatto-bucket (private) · piatto-public (public-read)
  └─ Google ADK   – multi-agent pipeline (Gemini 2.5 Flash)
```

### Multi-Agent Pipeline

```
User prompt
  │
  ▼
Recipe Agent  ──► saves recipes to DB
  │
  ├─► Image Agent (per recipe, parallel)
  │     └─► upload to private bucket ──► copy to public bucket ──► store URL in DB
  │
  └─► Instruction Agent (per recipe, background)
        └─► saves step-by-step guide + timers to DB
```

---

## Running Locally

### Prerequisites

- Docker & Docker Compose v2
- A Gemini API key ([aistudio.google.com](https://aistudio.google.com))

### 1 — Configure environment

```bash
cp .env.example .env
```

Minimum required values in `.env`:

```dotenv
# Database
DB_ROOT_PASSWORD=change_me
DB_PASSWORD=change_me_db

# MinIO
MINIO_ROOT_PASSWORD=change_me_minio

# FastAPI
SECRET_KEY=at_least_32_random_characters
SESSION_SECRET_KEY=at_least_32_random_characters

# AI
GEMINI_API_KEY=your_gemini_api_key
```

### 2 — Build & start

```bash
docker compose up --build
```

| Service | URL |
|---|---|
| App (nginx) | http://localhost |
| API docs | http://localhost/api/docs |
| MinIO console | http://localhost:9001 |

### 3 — Stop

```bash
docker compose down        # keep volumes
docker compose down -v     # also delete DB + storage volumes
```

---

## Production Deployment

The production stack pulls pre-built images from DockerHub and uses Watchtower for automatic updates.

### 1 — Set up the server

```bash
# Install Docker
curl -fsSL https://get.docker.com | sh

# Clone the repo (only compose files + nginx config needed)
git clone https://github.com/M4RKUS28/Piatto.git
cd Piatto
git checkout self_hosted
cp .env.example .env
# Fill in .env with production values (SECURE_COOKIE=true, real domain, etc.)
```

### 2 — Start production stack

```bash
docker compose -f docker-compose.prod.yaml up -d
```

Watchtower polls DockerHub every 5 minutes and performs a rolling restart whenever a new image is pushed.

### 3 — CI/CD

Pushing to the `self_hosted` branch triggers the GitHub Actions workflow:

1. Builds `backend` + `frontend` Docker images
2. Pushes them to DockerHub as `<user>/piatto-backend:latest` / `piatto-frontend:latest`
3. Watchtower on the server detects the new tags and restarts the affected containers automatically

Required GitHub secrets: `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN`.

---

## Environment Variables

See [.env.example](.env.example) for the full reference with inline comments.

| Variable | Description | Default |
|---|---|---|
| `GEMINI_API_KEY` | Google AI API key — required for all AI features | — |
| `DB_HOST` | MySQL hostname | `db` |
| `MINIO_ENDPOINT` | Internal MinIO address (Docker network) | `minio:9000` |
| `MINIO_PUBLIC_URL` | Browser-accessible MinIO URL | `http://localhost:9000` |
| `MINIO_BUCKET_NAME` | Private bucket | `piatto-bucket` |
| `MINIO_PUBLIC_BUCKET_NAME` | Public-read bucket | `piatto-public` |
| `SECURE_COOKIE` | Set `true` in production (HTTPS) | `false` |
| `DOCKERHUB_USERNAME` | DockerHub account for image pull/push | — |

---

## Project Structure

```
Piatto/
├── backend/
│   ├── src/
│   │   ├── api/routers/        # HTTP endpoints
│   │   ├── agents/             # Google ADK agent definitions
│   │   ├── services/           # Business logic & agent orchestration
│   │   ├── db/                 # SQLAlchemy models, CRUD, MinIO session
│   │   └── core/               # Lifespan, config, middleware
│   └── Dockerfile
├── frontend/
│   ├── src/
│   └── Dockerfile              # multi-stage: node build → nginx serve
├── nginx/
│   └── nginx.conf              # reverse proxy, rate limiting, bot blocking
├── docker-compose.yaml         # local dev  – builds from source
├── docker-compose.prod.yaml    # production – pulls from DockerHub + Watchtower
└── .env.example
```

---

## API Reference

Interactive Swagger UI is available at `/api/docs` when the backend is running.

---

## License

© 2025 Piatto. All rights reserved.
