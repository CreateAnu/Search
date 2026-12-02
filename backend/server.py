"""Application entry point.

Parses configuration and CLI-driven startup options, builds the FastAPI
app, and hands off to Uvicorn to serve it. All the async wiring —
the Postgres connection pool, DatasetRegistry, embedding models,
DatasetSessionManager, initial dataset activation, and any startup
indexing — happens inside app.py's `lifespan`, which runs inside
Uvicorn's own event loop (see app.py's module docstring for why that
matters and can't be done here instead).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys

import uvicorn

from app import StartupOptions, create_app
from config import Config
from utils.logging_config import configure_logging

logger = logging.getLogger("startup")


def main() -> None:
    parser = argparse.ArgumentParser(description="Nomic-powered archive search backend")
    parser.add_argument("--dataset", default=None, help="Single active dataset id on startup (overrides SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--datasets", default=None, help="Comma-separated dataset ids to activate on startup, e.g. --datasets ds1,ds2. "
                                                           "Overrides --dataset. If neither is given, ALL datasets found under "
                                                           "SEARCH_DATASETS_DIR are activated by default.")
    parser.add_argument("--folder", default="", help="Auto-index a single event folder into the active dataset on startup")
    parser.add_argument("--all", default="", help="Auto-index all subfolders of a root Dataset folder into the active dataset")
    parser.add_argument("--port", type=int, default=None, help="Overrides SEARCH_PORT")
    args = parser.parse_args()

    config = Config.from_env()

    # As early as possible — every logger.*() call anywhere in the app,
    # including the rest of this function and everything app.py's
    # lifespan logs during startup, needs the handler/formatter this
    # sets up to already be in place. See utils/logging_config.py.
    configure_logging(config.log_level, config.log_format)

    port = args.port or config.server_port

    options = StartupOptions(dataset=args.dataset, datasets=args.datasets, folder=args.folder, all=args.all)
    app = create_app(config=config, startup_options=options)

    # config.pg_dsn embeds the password ("never logged" — see config.py's
    # module docstring) — log a redacted form, not the raw DSN.
    _dsn_display = re.sub(r"://([^:]+):[^@]+@", r"://\1:***@", config.pg_dsn)
    logger.info(
        "starting server",
        extra={
            "postgres": _dsn_display, "listen": f"http://0.0.0.0:{port}",
            "log_level": config.log_level, "log_format": config.log_format,
            "behind_proxy": config.behind_proxy, "rate_limit_per_minute": config.rate_limit_per_minute,
            "cors_mode": "allow-list" if config.allowed_origins_list else "dev-echo",
        },
    )

    # Single process, single worker: the embedding models and the dataset
    # cache in DatasetSessionManager are in-process state built once in
    # lifespan — >1 worker would load the models twice and split that
    # cache across processes. Postgres itself is what's actually safe for
    # concurrency now (that's the point of the pooled connection, AGENTS.md
    # Sec.1); scaling this API past one worker would mean moving
    # DatasetSessionManager's cache out of process first.
    #
    # Windows only: psycopg's async connection pool needs loop.add_reader/
    # add_writer to watch the Postgres socket, which asyncio's Windows
    # default (ProactorEventLoop) doesn't implement — only SelectorEventLoop
    # does. uvicorn.run() doesn't expose a way to swap the loop it builds,
    # so bypass it here and build/run the server ourselves with an explicit
    # loop_factory instead (this exact fix — loop_factory, not the older
    # asyncio.set_event_loop_policy(WindowsSelectorEventLoopPolicy()) some
    # older guides suggest — is what psycopg's own runtime error message
    # recommends, so it's the one guaranteed to match whatever asyncio
    # version is actually installed).
    if sys.platform == "win32":
        import selectors

        # access_log=False on both branches below: middleware/request_logging.py
        # already logs one structured line per request (method, path,
        # status, duration_ms, client_ip, request_id) — uvicorn's own
        # access log would just duplicate that in a different, non-JSON
        # format. log_config=None stops uvicorn from installing its own
        # logging dictConfig, which would otherwise clobber the handler
        # configure_logging() just set up on the root logger above.
        async def _serve() -> None:
            server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, access_log=False, log_config=None))
            await server.serve()

        asyncio.run(_serve(), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    else:
        uvicorn.run(app, host="0.0.0.0", port=port, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
