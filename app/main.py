"""GraphMind FastAPI Application - Main Entry Point



CORE ARCHITECTURE:

    1. Middleware: TenantContextMiddleware (JWT validation)  CRITICAL

    2. Middleware: ErrorHandlingMiddleware (exception handling)

    3. Middleware: LoggingMiddleware (request/response logging)

    4. Routes: Dynamically loaded from app/modules/*/routes.py

    5. Dependencies: Tenant context injected via request.state



REQUEST FLOW:

    Request  TenantContextMiddleware (extract JWT, validate tenant)

            ErrorHandlingMiddleware (catch exceptions)

            LoggingMiddleware (log request)

            Route Handler (use request.state.tenant_id)

            Response



CRITICAL: Never trust client-provided tenant_id. Always extract from JWT.

"""



from fastapi import FastAPI, Request, Response, status

from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import JSONResponse

from contextlib import asynccontextmanager

import importlib

import pkgutil

import logging

import asyncio
import sys
import time
import httpx

# Windows asyncpg compatibility fix
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())



from app.core.config import get_settings

from app.core.database import init_db, close_db


from app.core.neo4j import init_neo4j, close_neo4j, get_neo4j_driver

from app.core.middleware import (

    TenantContextMiddleware,

    ErrorHandlingMiddleware,

    LoggingMiddleware,

)

from app.core import logging as logging_module  # Import logging module to initialize it



logger = logging.getLogger(__name__)

settings = get_settings()





# ============================================================================

# LIFECYCLE MANAGEMENT

# ============================================================================





@asynccontextmanager

async def lifespan(app: FastAPI):

    """

    Application lifespan: startup and shutdown events.



    Startup:

        - Initialize database (create tables)

        - Load Neo4j driver

        - Load plugins/routers



    Shutdown:

        - Close database connections

        - Close Neo4j driver

    """

    # ============= STARTUP =============

    logger.info("=" * 80)

    logger.info("=" * 80)

    logger.info(f"[STARTUP] Starting {settings.app_name} v{settings.app_version}")

    logger.info(f"[STARTUP] Environment: {settings.app_env.upper()}")

    logger.info(f"[STARTUP] Debug mode: {settings.debug}")

    logger.info(f"[STARTUP] Log level: {settings.log_level}")

    logger.info(

        f"[STARTUP] Database: {settings.postgres_host}:{settings.postgres_port}/{settings.postgres_db}"

    )

    logger.info(f"[STARTUP] Multi-tenancy: ENABLED (RLS ENFORCED)")

    # Startup validation and log for Google OAuth scopes
    from app.modules.connectors.google.auth import DRIVE_OAUTH_SCOPES
    logger.info(f"[STARTUP] Google Drive active OAuth scopes: {DRIVE_OAUTH_SCOPES}")
    gmail_enabled = getattr(settings, "enable_gmail_connector", False)
    logger.info(f"[STARTUP] Gmail Connector feature flag: {'ENABLED' if gmail_enabled else 'DISABLED (Default)'}")

    # Safety assertion: Drive scopes must NEVER include any Gmail scope
    assert not any("gmail" in s.lower() for s in DRIVE_OAUTH_SCOPES), (
        "CRITICAL SECURITY / COMPLIANCE VIOLATION: Gmail scopes found in Google Drive OAuth scopes!"
    )
    if not gmail_enabled:
        logger.info("[STARTUP] Gmail Connector is OFF. Verification scope safety guaranteed.")

    logger.info("=" * 80)



    try:

        # Initialize PostgreSQL

        logger.info("[STARTUP] Initializing PostgreSQL...")

        await init_db()

        logger.info("[STARTUP] PostgreSQL initialized successfully (RLS ENFORCED)")

        # Purge any pre-existing disposable/bot or duplicate email records from DB
        try:
            from app.core.database import AsyncSessionLocal
            from app.core.disposable_email import purge_disposable_and_duplicate_emails

            async with AsyncSessionLocal() as cleanup_db:
                cleanup_summary = await purge_disposable_and_duplicate_emails(cleanup_db, dry_run=False)
                if cleanup_summary["removed_users_count"] or cleanup_summary["removed_otps_count"]:
                    logger.info(f"[STARTUP] Disposable email cleanup summary: {cleanup_summary}")
        except Exception as e:
            logger.warning(f"[STARTUP] Disposable email cleanup skipped/failed: {e}")



        # Initialize Neo4j graph database

        logger.info("[STARTUP] Checking Neo4j availability...")

        try:

            await asyncio.wait_for(init_neo4j(), timeout=10.0)

            logger.info("[STARTUP] Neo4j initialized")

        except asyncio.TimeoutError:

            logger.warning(

                f"[STARTUP] Neo4j initialization timed out (>10s). Continuing without graph DB."

            )

        except Exception as e:

            logger.warning(

                f"[STARTUP] Neo4j initialization failed: {e}. Continuing without graph DB."

            )



        logger.info("=" * 80)
        
        # Start recurring daily LiteLLM remote pricing sync worker (runs on startup + every 24 hours)
        try:
            from app.core.llm.pricing import start_daily_pricing_sync_worker
            start_daily_pricing_sync_worker(interval_seconds=86400)
            logger.info("[STARTUP] LiteLLM daily pricing sync worker initialized (24h loop).")
        except Exception as e:
            logger.warning(f"[STARTUP] Could not initialize pricing sync worker: {e}")

        # Start recurring periodic Website Sitemap Monitor runner
        async def run_periodic_sitemap_monitors():
            from app.core.database import AsyncSessionLocal
            from app.modules.knowledge_bases.models import WebsiteMonitor
            from app.modules.knowledge_bases.services.monitor_service import SitemapMonitorService
            from sqlalchemy import select
            from datetime import datetime, timezone, timedelta

            logger.info("[SITEMAP MONITOR] Periodic sitemap background runner started.")
            # Sleep initial 60 seconds after server starts before first check
            await asyncio.sleep(60)
            while True:
                try:
                    async with AsyncSessionLocal() as db:
                        stmt = select(WebsiteMonitor).where(WebsiteMonitor.is_active == True)
                        res = await db.execute(stmt)
                        monitors = res.scalars().all()
                        now = datetime.now(timezone.utc)

                        for m in monitors:
                            interval_days = m.schedule_interval_days or 1
                            due_time = (m.last_checked_at or datetime.min.replace(tzinfo=timezone.utc)) + timedelta(days=interval_days)
                            if now >= due_time:
                                logger.info(f"[SITEMAP MONITOR] Running periodic check for monitor {m.id} ({m.sitemap_url})")
                                await SitemapMonitorService.check_and_sync(db, m)
                except Exception as err:
                    logger.error(f"[SITEMAP MONITOR] Error in periodic monitor check: {err}")
                
                # Check every hour for monitors that reached their scheduled interval
                await asyncio.sleep(3600)

        asyncio.create_task(run_periodic_sitemap_monitors())


        # Trigger background KB Summary backfill for legacy files
        try:
            from scripts.backfill_kb_summaries import main as backfill_kbs
            logger.info("[STARTUP] Triggering background KB Summary Backfill process...")
            asyncio.create_task(backfill_kbs())
        except Exception as e:
            logger.error(f"[STARTUP] Failed to trigger background KB backfill: {e}")

        logger.info("[STARTUP] Application startup COMPLETE")
        logger.info(f"[STARTUP] API available at: http://{settings.host}:{settings.port}")

        logger.info(f"[STARTUP] Swagger docs at: http://{settings.host}:{settings.port}/docs")

        logger.info("[STARTUP] MULTI-TENANCY ENFORCED - RLS POLICIES ACTIVE")

        logger.info("=" * 80)
        
        # --- WARMUP DATA SCIENCE LIBRARIES ---
        async def warmup_ds_libs():
            import time
            logger.info("[STARTUP] Warming up data science libraries in background...")
            total_start = time.perf_counter()
            
            t0 = time.perf_counter()
            import pandas
            t_pandas = time.perf_counter() - t0
            
            t0 = time.perf_counter()
            import pyarrow.parquet
            t_pyarrow = time.perf_counter() - t0
            
            t0 = time.perf_counter()
            import polars
            t_polars = time.perf_counter() - t0
            
            t0 = time.perf_counter()
            import duckdb
            t_duckdb = time.perf_counter() - t0
            
            t0 = time.perf_counter()
            from app.modules.rag.pandas_engine import PandasQueryEngine
            t_engine = time.perf_counter() - t0
            
            total_time = time.perf_counter() - total_start
            logger.info(f"[STARTUP] Warmup completed in {total_time:.2f}s (pandas: {t_pandas:.2f}s, pyarrow: {t_pyarrow:.2f}s, polars: {t_polars:.2f}s, duckdb: {t_duckdb:.2f}s, engine: {t_engine:.2f}s)")

        # Fire and forget warmup
        asyncio.create_task(warmup_ds_libs())

        # Embedding Model Startup Warmup & Keep-Warm (Task 4)
        warmup_interval = getattr(settings, "embedding_warmup_interval_seconds", 45.0)
        if getattr(settings, "embedding_warmup_enabled", True) and getattr(settings, "use_real_embeddings", True):
            logger.info(f"[EMBEDDING_WARMUP] Running embedding warmup at startup (interval={warmup_interval}s)...")
            try:
                from app.core.embeddings import EmbeddingGenerator
                t_warm_start = time.perf_counter()
                await EmbeddingGenerator.generate_embedding("embedding warmup probe at startup", is_query=True)
                dur_ms = (time.perf_counter() - t_warm_start) * 1000.0
                logger.info(f"[EMBEDDING_WARMUP] Startup probe completed in {dur_ms:.1f}ms. Model is warm.")
            except Exception as e:
                logger.warning(f"[EMBEDDING_WARMUP] Startup embedding warmup probe failed: {e}")

            async def keep_warm_embedding_model():
                model_name = getattr(settings, "model_embedding", "BAAI/bge-large-en-v1.5")
                api_url = getattr(settings, "deepinfra_api_url", "https://api.deepinfra.com/v1/openai")
                if not api_url.endswith("/embeddings"):
                    api_url = f"{api_url.rstrip('/')}/embeddings"
                
                # Dedicated client - NOT shared with real request pool
                warmup_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0),
                    limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
                )
                headers = {
                    "Authorization": f"Bearer {settings.deepinfra_api_key}",
                    "Content-Type": "application/json",
                }
                
                logger.info(f"[EMBEDDING_WARMUP] Background keep-warm loop active (interval={warmup_interval}s)")
                
                import time as time_lib
                
                while True:
                    await asyncio.sleep(warmup_interval)
                    try:
                        t0 = time_lib.perf_counter()
                        payload = {"model": model_name, "input": f"keep-warm ping {time_lib.time()}"}
                        resp = await warmup_client.post(api_url, headers=headers, json=payload)
                        resp.raise_for_status()
                        dur_ms = (time_lib.perf_counter() - t0) * 1000
                        warm_state = "warm" if dur_ms < 2000 else "cold"
                        logger.info(f"[EMBEDDING_WARMUP] ping OK {dur_ms:.0f}ms warm_state={warm_state} (interval={warmup_interval}s)")
                    except Exception as w_err:
                        logger.warning(f"[EMBEDDING_WARMUP] Keep-warm ping failed: {w_err}")

            asyncio.create_task(keep_warm_embedding_model())



    except Exception as e:

        logger.error("=" * 80)

        logger.error(f"[STARTUP] STARTUP FAILED: {e}")

        logger.error(f"[STARTUP] APPLICATION CANNOT START - RLS enforcement is CRITICAL")

        logger.error("=" * 80)

        raise



    # Instant PDF Intelligence: sweep abandoned temp dirs & start TTL reaper
    _instant_pdf_reaper = None
    try:
        from app.modules.instant_pdf.cleanup import CleanupManager, TTLReaper
        from app.modules.instant_pdf.context import get_context_manager

        CleanupManager.sweep_abandoned_temp_dirs()
        _instant_pdf_reaper = TTLReaper(get_context_manager())
        _instant_pdf_reaper.start()
        logger.info("[STARTUP] Instant PDF Intelligence TTL reaper started.")
    except Exception as e:
        logger.warning(f"[STARTUP] Instant PDF reaper initialization skipped: {e}")

    try:
        from app.modules.instant_pdf.observability import validate_instant_pdf_langfuse_startup

        validate_instant_pdf_langfuse_startup()
    except Exception as e:
        logger.warning(f"[STARTUP] Instant PDF Langfuse startup check skipped: {e}")

    yield  # Application is running



    # ============= SHUTDOWN =============

    logger.info("Shutting down application...")

    try:
        if _instant_pdf_reaper is not None:
            await _instant_pdf_reaper.stop()
        from app.modules.instant_pdf.cleanup import CleanupManager
        from app.modules.instant_pdf.context import get_context_manager
        from app.modules.instant_pdf.processing import get_processing_manager

        await get_processing_manager().shutdown()
        if not get_context_manager().config.enable_ephemeral_disk_cache:
            await get_context_manager().purge_all()
        CleanupManager.purge_all_temp_dirs()
    except Exception as e:
        logger.warning(f"Instant PDF shutdown cleanup warning: {e}")

    try:
        from app.modules.instant_pdf.observability import shutdown_instant_pdf_observability

        await shutdown_instant_pdf_observability()
    except Exception as e:
        logger.warning(f"Instant PDF Langfuse shutdown warning: {e}")

    try:

        await close_db()

        logger.info(" Database connections closed")



        await close_neo4j()

        logger.info(" Neo4j driver closed")

    except Exception as e:

        logger.error(f"Error during shutdown: {e}")





# ============================================================================

# FASTAPI APPLICATION CREATION

# ============================================================================



app = FastAPI(

    title=settings.app_name,

    version=settings.app_version,

    description="Multi-tenant Graph RAG SaaS Backend",

    lifespan=lifespan,

    docs_url="/docs",

    redoc_url="/redoc",

    openapi_url="/openapi.json",

)





# ============================================================================

# MIDDLEWARE REGISTRATION (ORDER MATTERS!)

# ============================================================================



# IMPORTANT: Middleware is applied in REVERSE order of registration

#

# Do NOT use app.add_middleware() - incorrect order!

# Use app.middleware("http") decorator instead.



# 1. LOGGING MIDDLEWARE (outermost, processes all requests)

app.add_middleware(LoggingMiddleware)



# 2. ERROR HANDLING MIDDLEWARE (catches exceptions)

app.add_middleware(ErrorHandlingMiddleware)



# 3. TENANT CONTEXT MIDDLEWARE (CRITICAL - validates JWT, injects tenant)

app.add_middleware(TenantContextMiddleware)



# 4. CORS MIDDLEWARE (allow cross-origin requests)

app.add_middleware(

    CORSMiddleware,

    allow_origins=settings.cors_origins,

    allow_credentials=settings.cors_credentials,

    allow_methods=settings.cors_methods,

    allow_headers=settings.cors_headers,

)


# 5. EMBED WIDGET PUBLIC CORS MIDDLEWARE
# Embed endpoints (/api/v1/embed/*) are called by third-party sites and widgets across the web.
# Ensures cross-origin requests & OPTIONS preflight succeed regardless of internal CORS_ORIGINS.
@app.middleware("http")
async def embed_cors_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/v1/embed"):
        origin = request.headers.get("origin") or "*"
        if request.method == "OPTIONS":
            resp = Response(status_code=200)
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS, PATCH"
            resp.headers["Access-Control-Allow-Headers"] = "*"
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Access-Control-Max-Age"] = "86400"
            return resp

        response = await call_next(request)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        return response

    return await call_next(request)





# ============================================================================

# PUBLIC ENDPOINTS (No auth required)

# ============================================================================





@app.get("/health", tags=["System"])

async def health_check():

    """

    Health check endpoint.



    No authentication required. Used by load balancers.

    """

    return {

        "status": "healthy",

        "app": settings.app_name,

        "version": settings.app_version,

        "environment": settings.app_env,

    }





@app.get("/", tags=["System"])

async def root():

    """Root endpoint - welcome message"""

    return {

        "message": f"Welcome to {settings.app_name}",

        "version": settings.app_version,

        "docs": "/docs",

        "redoc": "/redoc",

    }





# ============================================================================

# DYNAMIC MODULE ROUTER LOADING

# ============================================================================





def load_routers():

    """

    Dynamically discover and load all routers from app/modules/*/routes.py



    Each module must:

        1. Live in app/modules/<module_name>/

        2. Have a routes.py file

        3. Export a 'router' object (FastAPI APIRouter)



    Example module structure:

        app/modules/auth/

         __init__.py

         routes.py       Must export 'router'

         models.py

         schemas.py

         services.py

         dependencies.py



    Usage in routes.py:

        router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])



        @router.post("/login")

        async def login(...):

            ...

    """

    modules_package = "app.modules"

    loaded_count = 0

    failed_count = 0



    try:

        # Import modules package

        modules = importlib.import_module(modules_package)



        # Iterate through subdirectories

        for importer, module_name, ispkg in pkgutil.iter_modules(

            modules.__path__, modules.__name__ + "."

        ):

            if ispkg:  # Only process packages (directories)

                try:

                    # Import routes.py from module

                    router_module_name = f"{module_name}.routes"

                    router_module = importlib.import_module(router_module_name)



                    # Check if router exists

                    if hasattr(router_module, "router"):

                        router = router_module.router

                        app.include_router(router)



                        logger.info(f"[OK] Loaded router from: {module_name}")

                        loaded_count += 1

                    else:

                        logger.warning(f"[WARN] No 'router' found in {router_module_name}")

                        failed_count += 1



                except ImportError as e:

                    logger.error(f"[ERROR] Failed to import {router_module_name}: {e}")

                    failed_count += 1

                except Exception as e:

                    logger.error(

                        f"[ERROR] Error loading module {module_name}: {e}", exc_info=True

                    )

                    failed_count += 1



    except ImportError as e:

        logger.error(f"[ERROR] Failed to import modules package: {e}")

        raise



    logger.info(

        f"Module loading complete: {loaded_count} loaded, {failed_count} failed"

    )



    return loaded_count, failed_count





# Load all routers on startup

try:
    loaded_count, failed_count = load_routers()
    if failed_count > 0:
        logger.warning(f"[WARN] {failed_count} modules failed to load")

    # Explicit guarantee for database_knowledgebase router
    from app.modules.database_knowledgebase.routes import router as db_kb_router
    if not any(getattr(r, "path", "").startswith("/api/v1/database-knowledgebases") for r in app.routes):
        app.include_router(db_kb_router)
        logger.info("[OK] Explicitly loaded database_knowledgebase router")

    # Explicit guarantee for profile router
    from app.modules.profile.routes import router as profile_router
    if not any(getattr(r, "path", "").startswith("/api/v1/profile") for r in app.routes):
        app.include_router(profile_router)
        logger.info("[OK] Explicitly loaded profile router")
except Exception as e:
    logger.error(f"[ERROR] Critical error loading routers: {e}")
    raise





# ============================================================================

# ERROR HANDLING

# ============================================================================





from fastapi.exceptions import RequestValidationError

from starlette.exceptions import HTTPException as StarletteHTTPException



@app.exception_handler(RequestValidationError)

async def validation_exception_handler(request: Request, exc: RequestValidationError):

    """

    Handle FastAPI Pydantic validation errors globally.

    Formats array of dicts into simple {"success": false, "message": "friendly message"}.

    """

    errors = exc.errors()

    msg = "Validation failed"

    if errors:

        err = errors[0]

        raw_msg = err.get("msg", "")

        loc = err.get("loc", [])

        

        # Clean up standard Pydantic messages for a user-friendly format

        if "Value error, " in raw_msg:

            msg = raw_msg.replace("Value error, ", "")

        elif "String should have at least" in raw_msg and "password" in loc:

            msg = "Password must contain at least 8 characters"

        elif "valid email" in raw_msg.lower():

            msg = "Invalid email address"

        elif "Field required" in raw_msg:

            field = str(loc[-1]) if loc else "Field"

            msg = f"{field.title().replace('_', ' ')} is required"

        else:

            msg = raw_msg



    return JSONResponse(

        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,

        content={

            "success": False,

            "message": msg

        },

    )



@app.exception_handler(StarletteHTTPException)

async def http_exception_handler(request: Request, exc: StarletteHTTPException):

    """

    Handle HTTPExceptions globally.

    Ensures consistent {"success": false, "message": "..."} format.

    """

    # Some Fastapi internal exceptions return a dict for detail, check for that

    if isinstance(exc.detail, dict) and "message" in exc.detail:

        message = exc.detail["message"]

    else:

        message = str(exc.detail)

        

    return JSONResponse(

        status_code=exc.status_code,

        content={

            "success": False,

            "message": message

        },

    )



@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """
    Global exception handler for unhandled exceptions.

    Returns standardized error response.
    """
    request_id = getattr(request.state, "request_id", "unknown")
    tenant_id = getattr(request.state, "tenant_id", "unknown")

    logger.error(
        f"Unhandled exception: {exc}",
        exc_info=True,
        extra={
            "request_id": request_id,
            "tenant_id": tenant_id,
            "path": request.url.path,
        },
    )

    try:
        import traceback
        import asyncio
        from app.core.error_logger import log_error_to_db
        
        user_id = getattr(request.state, "user_id", None)
        stack_trace = traceback.format_exc()
        
        asyncio.create_task(
            log_error_to_db(
                module="API",
                message=str(exc),
                error_type=type(exc).__name__,
                stack_trace=stack_trace,
                tenant_id=tenant_id if tenant_id != "unknown" else None,
                user_id=user_id,
                endpoint=request.url.path,
                request_metadata={
                    "method": request.method,
                    "request_id": request_id
                }
            )
        )
    except Exception as log_err:
        logger.error(f"Failed to dispatch error logger background task: {log_err}")

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "success": False,
            "data": None,
            "error": "Internal server error" if not settings.debug else str(exc),
            "meta": {"request_id": request_id},
        },
    )





# ============================================================================

# DEVELOPMENT ONLY: Print routes

# ============================================================================



if settings.debug:



    @app.on_event("startup")

    async def print_routes():

        """Print all registered routes (debug only)"""

        logger.debug("=" * 80)

        logger.debug("REGISTERED ROUTES:")

        logger.debug("=" * 80)



        for route in app.routes:

            if hasattr(route, "methods"):

                methods = ",".join(sorted(route.methods))

                logger.debug(f"{methods:10} {route.path}")



        logger.debug("=" * 80)





# ============================================================================

# ENTRY POINT

# ============================================================================



if __name__ == "__main__":

    import uvicorn



    uvicorn.run(

        "app.main:app",

        host=settings.host,

        port=settings.port,

        reload=settings.debug,

        log_level="debug" if settings.debug else "info",

    )

# Harmless comment to trigger uvicorn reload


