"""
AI Creator Studio backend entrypoint for Render deployment.
Exports the FastAPI `app` instance with CORS enabled.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Ensure backend root is on sys.path
backend_dir = Path(__file__).resolve().parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from fastapi.middleware.cors import CORSMiddleware
from app.main import app

# Ensure CORS is explicitly enabled
cors_origins_raw = os.environ.get("CORS_ORIGINS") or os.environ.get("FRONTEND_URL") or ""
custom_origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()]

default_origins = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:5175",
    "http://localhost:5175",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://203.174.18.94",
    "http://203.174.18.94:80",
    "http://203.174.18.94:8001",
    "http://203.174.18.94:5173",
    "https://clipcraft-ai-studio.pages.dev",
]

allowed_origins = list(default_origins)
for origin in custom_origins:
    if origin not in allowed_origins:
        allowed_origins.append(origin)

# Verify or attach CORS middleware
has_cors = any(
    getattr(m, "cls", None) is CORSMiddleware
    for m in getattr(app, "user_middleware", [])
)

if not has_cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins if "*" not in custom_origins else ["*"],
        allow_origin_regex=os.environ.get("CORS_ORIGIN_REGEX", r"^https://.*\.pages\.dev$|^https://.*\.onrender\.com$") if "*" not in custom_origins else None,
        allow_credentials=False if "*" in custom_origins else True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8001))
    host = os.environ.get("HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=port)
