import threading
from contextlib import asynccontextmanager

from app.services.trailer_moments import search_moments
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

from .config import settings
from .services.tmdb import close_client
from .routers import (
    account,
    details,
    favorites,
    recommendations,
    reviews,
    search,
    taste_map,
    trailer_search,
    trending,
    yolo,
)

limiter = Limiter(key_func=get_remote_address, default_limits=["120/minute"])



@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Load the embedding model in the background so the first Taste map request doesn't wait for it.
    threading.Thread(target=taste_map.warm, name="taste-map-warm", daemon=True).start()
    yield
    await close_client()


app = FastAPI(title="Movie Magic API", version="0.1.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (account, search, details, trending, yolo, reviews, favorites, recommendations, taste_map, trailer_search):
    app.include_router(r.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}
