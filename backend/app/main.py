from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.health import router as health_router
from app.api.v1.auth import router as auth_router
from app.api.v1.files import router as files_router
from app.api.v1.chat import router as chat_router
from app.api.v1.memory import router as memory_router
from app.api.v1.tokens import router as tokens_router
from app.core.config import settings
from app.core.database import AsyncSessionLocal, init_db
from app.services.embedding_service import embedding_service

logger = logging.getLogger("vaultcity.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: auto-creates PostgreSQL schema tables on startup."""
    try:
        logger.info("Initializing database schema...")
        await init_db()
        logger.info("Database schema initialized successfully.")
    except Exception as e:
        logger.warning("Database schema init warning: %s", e)

    try:
        async with AsyncSessionLocal() as db:
            upgraded = await embedding_service.reembed_outdated_chunks(db, batch_limit=250)
            if upgraded:
                logger.info("Re-embedded %d vault chunk(s) with local semantic model.", upgraded)
    except Exception as e:
        logger.warning("Startup chunk re-embedding skipped: %s", e)
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Route aggregation
app.include_router(health_router, prefix=settings.API_V1_STR)
app.include_router(health_router)
app.include_router(auth_router, prefix=settings.API_V1_STR)
app.include_router(files_router, prefix=settings.API_V1_STR)
app.include_router(chat_router, prefix=settings.API_V1_STR)
app.include_router(memory_router, prefix=settings.API_V1_STR)
app.include_router(tokens_router, prefix=settings.API_V1_STR)


@app.get("/")
async def root():
    return {
        "message": f"Welcome to {settings.PROJECT_NAME} API",
        "version": settings.VERSION,
        "docs": "/docs",
    }
