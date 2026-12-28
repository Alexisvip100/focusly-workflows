import asyncio
import logging
import jwt
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from strawberry.fastapi import GraphQLRouter
import socketio

from app.modules.auth.tokens import ACCESS, session_user_id
from app.config import settings
from app.errors import INTERNAL_ERROR, UserError
from app.routes import rate_limit
from app.database import async_session_local
from app.sockets.realtime import sio
from app.modules.auth.presentation.rest import router as auth_router
from app.modules.user.presentation.rest import router as users_router
from app.modules.google_calendar.presentation.rest import (
    router as google_calendar_router,
)
from app.modules.task.presentation.rest import time_blocks_router
from app.modules.ai.presentation.rest import ai_router, planner_router
from app.modules.storage.presentation.rest import (
    media_router,
    router as storage_router,
)
from app.modules.billing.routes import router as billing_router
from app.modules.feedback.router import router as feedback_router
from app.modules.notification.push_routes import router as push_router


from app.database import engine, Base


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Connect shared resources on startup, clean up on shutdown.

    Also runs the recurring notification loops (task reminders, smart
    notifications) unless RUN_NOTIFIER_LOOPS=0, which is for when they run in
    their own service (app/worker.py). Each sweep takes a Redis lock, so
    several replicas, or the web and a worker at once, never duplicate one.
    """
    from app.redis import cache
    from app.modules.storage.services.storage_service import (
        ensure_avatars_bucket_ready,
    )

    from sqlalchemy import text

    await cache.connect()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        migration_statements = [
            # "notesEncrypted" never held encrypted data; renamed to "notes".
            """
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name = 'Task' AND column_name = 'notesEncrypted')
                   AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                                   WHERE table_name = 'Task' AND column_name = 'notes') THEN
                    ALTER TABLE "Task" RENAME COLUMN "notesEncrypted" TO "notes";
                END IF;
            END $$
            """,
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "projectId" VARCHAR',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "workspaceId" VARCHAR',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "is_owner" BOOLEAN DEFAULT FALSE',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "use_ai" BOOLEAN DEFAULT FALSE',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "notified" BOOLEAN DEFAULT FALSE',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "lastMinuteNotified" BOOLEAN DEFAULT FALSE',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "subtasks" JSON DEFAULT \'[]\'::json',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "time_logs" JSON DEFAULT \'[]\'::json',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "collaborators" JSON DEFAULT \'[]\'::json',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "google_synced_etag" VARCHAR',
            'ALTER TABLE "Task" ADD COLUMN IF NOT EXISTS "sync_status" VARCHAR',
            'ALTER TABLE "Conversation" ADD COLUMN IF NOT EXISTS "workspaceId" VARCHAR',
            'CREATE INDEX IF NOT EXISTS "ix_Conversation_workspaceId" ON "Conversation" ("workspaceId")',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "googleRefreshToken" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "googleCalendarSyncToken" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "googleChannelId" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "googleResourceId" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "googleChannelExpiration" BIGINT',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "lastSyncAt" TIMESTAMP',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "fcmToken" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "bio" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "settings" JSON',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "termsVersion" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "termsAcceptedAt" TIMESTAMP',
            'ALTER TABLE "Workspace" ADD COLUMN IF NOT EXISTS "groupId" VARCHAR',
            'ALTER TABLE "Workspace" ADD COLUMN IF NOT EXISTS "folderId" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "stripeCustomerId" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "stripeSubscriptionId" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "aiMessagesUsed" INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "aiPeriod" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "aiCostMicros" BIGINT NOT NULL DEFAULT 0',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "aiDailyDate" VARCHAR',
            'ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "aiDailyUsed" INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE "Canvas" ADD COLUMN IF NOT EXISTS "icon" VARCHAR',
            'ALTER TABLE "Canvas" ADD COLUMN IF NOT EXISTS "previewAt" TIMESTAMP',
        ]
        for stmt in migration_statements:
            try:
                await conn.execute(text(stmt))
            except Exception as e:
                print(f"Migration note ({stmt}): {e}", flush=True)

    try:
        ensure_avatars_bucket_ready()
    except Exception as e:
        # Non-fatal: avatar upload/removal will fail until MinIO is
        # reachable, but the rest of the API (tasks, calendar, AI, etc.)
        # shouldn't go down over a storage dependency that isn't core.
        print(f"Warning: could not initialize avatars bucket: {e}", flush=True)

    loops = start_notifier_loops() if settings.RUN_NOTIFIER_LOOPS else []

    yield

    for loop in loops:
        loop.cancel()
    await asyncio.gather(*loops, return_exceptions=True)
    await cache.disconnect()


def start_notifier_loops() -> list[asyncio.Task]:
    from app.modules.notification.services.task_notifier_service import (
        run_task_notifier_loop,
    )
    from app.modules.notification.services.smart_notifier_service import (
        run_smart_notifier_loop,
    )

    # Uvicorn only sets up its own loggers: without this, the loops' INFO
    # lines ("Task reminders sent: …") never reach the deploy logs.
    log = logging.getLogger("app.modules.notification")
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)

    print("Notification loops started in the web service", flush=True)
    return [
        asyncio.create_task(run_task_notifier_loop(), name="task-reminders"),
        asyncio.create_task(run_smart_notifier_loop(), name="smart-notifications"),
    ]


from fastapi.responses import JSONResponse

logger = logging.getLogger("app.errors")

# 1. Initialize FastAPI
# The interactive API docs are for development: in production they'd hand
# anyone a map of every endpoint.
_docs = (
    {}
    if not settings.IS_PRODUCTION
    else {"docs_url": None, "redoc_url": None, "openapi_url": None}
)
fastapi_app = FastAPI(
    title="Focusly Backend", version="1.0.0", lifespan=lifespan, **_docs
)


def _with_cors(request: Request, response: JSONResponse) -> JSONResponse:
    # A handled exception skips the CORS middleware: without these headers
    # the browser hides the answer and the front only sees a network error
    origin = request.headers.get("origin")
    if origin in [
        "https://focusly-front-psi.vercel.app",
        "http://localhost:5173",
        "http://localhost:3000",
    ]:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


@fastapi_app.exception_handler(UserError)
async def user_error_handler(request: Request, exc: UserError):
    return _with_cors(
        request,
        JSONResponse(
            status_code=exc.status, content=exc.payload(), headers=exc.headers
        ),
    )


@fastapi_app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # The details stay in the logs: the client only learns that it failed
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return _with_cors(request, JSONResponse(status_code=500, content=INTERNAL_ERROR))


# 2. CORS Middleware
fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://focusly-front-psi.vercel.app",
        "http://localhost:5173",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # The editor assistant learns its conversation id from this header.
    expose_headers=["X-Conversation-Id", "X-AI-Messages-Remaining"],
)

# 3. Mount REST Routers
fastapi_app.include_router(auth_router)
fastapi_app.include_router(users_router)
fastapi_app.include_router(google_calendar_router)
fastapi_app.include_router(time_blocks_router)
fastapi_app.include_router(ai_router)
fastapi_app.include_router(planner_router)
fastapi_app.include_router(storage_router)
fastapi_app.include_router(media_router)
fastapi_app.include_router(billing_router)
fastapi_app.include_router(push_router)
fastapi_app.include_router(feedback_router)


# 4. GraphQL Setup with session management and auth context
@fastapi_app.middleware("http")
async def db_session_middleware(request: Request, call_next):
    if request.url.path.startswith("/graphql"):
        # Before a database connection is taken: a refused request costs
        # only a Redis call. Preflights aren't requests of their own.
        if request.method != "OPTIONS" and await rate_limit.over(
            "graphql", _graphql_caller(request), *rate_limit.GRAPHQL_LIMIT
        ):
            return _graphql_rate_limited(request)
        async with async_session_local() as db:
            request.state.db = db
            # A single AsyncSession is shared by every resolver in this
            # request (see get_context below). Sibling GraphQL fields —
            # e.g. each item's nested `workspace`/`workspaces` field when a
            # list of Tasks/ProjectGroups is queried — resolve concurrently,
            # and SQLAlchemy's AsyncSession raises InvalidRequestError
            # ("concurrent operations are not permitted") if two coroutines
            # call it at once. This lock serializes those DB calls without
            # requiring a separate session per resolver.
            request.state.db_lock = asyncio.Lock()
            response = await call_next(request)
            return response
    else:
        return await call_next(request)


def _request_user_id(request: Request) -> str | None:
    """The signed-in user, from the access token's cookie or header."""
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]
    if not token:
        return None
    try:
        return session_user_id(token, ACCESS)
    except jwt.InvalidTokenError:
        return None  # Not a valid access token: no user


def _graphql_caller(request: Request) -> str:
    """Who a GraphQL request counts against: the user when signed in (people
    behind one office IP don't share a limit), otherwise the IP."""
    user_id = _request_user_id(request)
    return f"user:{user_id}" if user_id else f"ip:{rate_limit.client_ip(request)}"


def _graphql_rate_limited(request: Request) -> JSONResponse:
    retry_after = rate_limit.GRAPHQL_LIMIT[1]
    return _with_cors(
        request,
        JSONResponse(
            status_code=429,
            content={
                "data": None,
                "errors": [
                    {
                        "message": "Too many requests",
                        "extensions": {
                            "code": "rate_limited",
                            "retryAfter": retry_after,
                        },
                    }
                ],
            },
            headers={"Retry-After": str(retry_after)},
        ),
    )


async def get_context(request: Request):
    db = getattr(request.state, "db", None)
    db_lock = getattr(request.state, "db_lock", None)
    user_id = _request_user_id(request)

    from app.graphql.dataloaders import get_loaders

    loaders = get_loaders(db, db_lock, user_id) if db and db_lock else {}
    return {
        "db": db,
        "db_lock": db_lock,
        "user_id": user_id,
        "request": request,
        **loaders,
    }


from typing import Any

from app.graphql import schema

graphql_router: GraphQLRouter[Any, Any] = GraphQLRouter(
    schema,
    context_getter=get_context,
    # No GraphiQL playground in production
    graphql_ide=None if settings.IS_PRODUCTION else "graphiql",
)
fastapi_app.include_router(graphql_router, prefix="/graphql")


# Root / health check endpoint
@fastapi_app.get("/")
async def root():
    return {"status": "ok", "service": "focusly-back-python"}


# 5. Combined ASGI App with Socket.io wrapper
app = socketio.ASGIApp(sio, other_asgi_app=fastapi_app, socketio_path="socket.io")
