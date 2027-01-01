# Copyright (c) 2026-2027, Camptocamp SA
import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import c2casgiutils.config
import sentry_sdk
from c2casgiutils import broadcast, headers, health_checks
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import RedirectResponse
from prometheus_client import start_http_server
from prometheus_fastapi_instrumentator import Instrumentator

from shared_config_manager import api, config, slave_status, ui
from shared_config_manager.sources import base, registry

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_LOGGER = logging.getLogger(__name__)
_WATCH_SOURCE_TASK: asyncio.Task[None] | None = None


async def _source_needs_refresh(source_id: str) -> bool:
    """Check if a source needs to be refreshed based on slave statuses."""
    slaves = await slave_status.get_source_status(source_id=source_id) or []
    hash_ = ""
    for slave in slaves:
        if isinstance(slave, broadcast.MissingAnswer) or slave.payload.filtered is True:
            continue

        slave_hash = slave.payload.hash
        hostname = slave.hostname
        _LOGGER.debug("Watching slave %s for source %s, with hash %s", hostname, source_id, slave_hash)

        if slave_hash is None:
            _LOGGER.warning("No hash in slave '%s' status for source '%s' -> refresh.", hostname, source_id)
            return True

        if not isinstance(slave_hash, str):
            _LOGGER.warning(
                "Hash '%s' in slave '%s' status for source '%s' is not a string -> refresh.",
                slave_hash,
                hostname,
                source_id,
            )
            return True

        if not hash_:
            hash_ = slave_hash
        elif slave_hash != hash_:
            _LOGGER.warning(
                "Hash in slave '%s' for source '%s' is different from other slaves -> refresh.",
                hostname,
                source_id,
            )
            return True
    return False


async def _refresh_source_if_needed(key: str, source: base.BaseSource) -> None:
    """Refresh a single source if it needs refreshing."""
    if source.is_master():
        return
    if await _source_needs_refresh(key):
        await source.refresh()
        await broadcast.broadcast("slave_fetch", params={"source_id": key})


async def _watch_source() -> None:
    """Watch the source."""
    while True:
        _LOGGER.debug("Watching the sources")
        try:
            sources = list(registry.get_sources().items())
            results = await asyncio.gather(
                *[_refresh_source_if_needed(key, source) for key, source in sources],
                return_exceptions=True,
            )
            has_error = False
            for (key, _), result in zip(sources, results, strict=True):
                if isinstance(result, BaseException):
                    await registry.update_flag("SOURCE_ERROR")
                    _LOGGER.warning("Error while watching the source %s", key, exc_info=result)
                    has_error = True
            if not has_error:
                await registry.update_flag("READY")
        except Exception:
            await registry.update_flag("ERROR")
            _LOGGER.exception("Error while watching the sources")
        await asyncio.sleep(config.settings.watch_source_interval)


# Initialize Sentry if the URL is provided
if c2casgiutils.config.settings.sentry.dsn or "SENTRY_DSN" in os.environ:
    _LOGGER.info(
        "Sentry is enabled with URL: %s",
        c2casgiutils.config.settings.sentry.dsn or os.environ.get("SENTRY_DSN"),
    )
    sentry_sdk.init(
        **{
            k: v
            for k, v in c2casgiutils.config.settings.sentry.model_dump().items()
            if v is not None and k != "tags"
        }
    )

    for tag, value in c2casgiutils.config.settings.sentry.tags.items():
        sentry_sdk.set_tag(tag, value)


@asynccontextmanager
async def _lifespan(main_app: FastAPI) -> AsyncGenerator[None]:
    """Handle application lifespan events."""

    _LOGGER.info("Starting the application")
    await c2casgiutils.startup(main_app)
    await slave_status.init()
    await base.init()
    await api.startup(main_app)

    global _WATCH_SOURCE_TASK  # noqa: PLW0603
    _WATCH_SOURCE_TASK = asyncio.create_task(_watch_source())

    if not config.settings.slave.enabled:
        await registry.init(slave=False)

    yield


# Core Application Instance
app = FastAPI(title="Shared config manager", lifespan=_lifespan)

# Add TrustedHostMiddleware (should be first)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["*"],  # Configure with specific hosts in production
)

# Enable trusted proxy header rewriting when configured.
proxy_headers = c2casgiutils.config.settings.proxy_headers
if proxy_headers.type != "none":
    app.add_middleware(
        headers.ForwardedHeadersMiddleware,
        trusted_hosts=proxy_headers.trusted_hosts,
        headers_type=proxy_headers.type,
    )

# Add GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Set all CORS origins enabled
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_ui_headers: dict[str, str | list[str] | dict[str, str] | dict[str, list[str]] | None] = {
    "Content-Security-Policy": {
        "default-src": ["'self'"],
        "script-src-elem": ["'self'", headers.CSP_NONCE],
        "style-src-elem": ["'self'", headers.CSP_NONCE, "https://cdnjs.cloudflare.com/"],
        "style-src-attr": ["'none'"],
    },
    "Cache-Control": "max-age=10",
}
_route_prefix_regex_base = re.escape(c2casgiutils.config.settings.route_prefix.removeprefix("/"))

app.add_middleware(
    headers.ArmorHeaderMiddleware,
    headers_config={
        "http": {"headers": {"Strict-Transport-Security": None} if c2casgiutils.config.settings.http else {}},
        "ui_index": {
            "path_match": rf"^{_route_prefix_regex_base}$",
            "headers": _ui_headers,
            "status_code": 200,
        },
        "ui_sources": {
            "path_match": rf"^{_route_prefix_regex_base}source/.*",
            "headers": _ui_headers,
            "status_code": 200,
        },
        "api": {
            "path_match": rf"^{_route_prefix_regex_base}1/.*",
            "headers": {
                "Cache-Control": "max-age=0, no-cache, no-store, must-revalidate",
            },
            "status_code": 200,
        },
    },
)

# Add Health Checks
health_checks.FACTORY.add(health_checks.Redis(tags=["liveness", "redis", "all"]))
health_checks.FACTORY.add(health_checks.Wrong(tags=["wrong", "all"]))


@app.get(f"{c2casgiutils.config.settings.route_prefix}c2c")
async def redirect_c2c(request: Request) -> RedirectResponse:
    """Redirect to the mounted c2c app canonical path."""
    url = request.url
    redirect_url = f"{url.path}/"
    if url.query:
        redirect_url += f"?{url.query}"
    return RedirectResponse(url=redirect_url, status_code=307)


# Add Routers
app.mount(f"{c2casgiutils.config.settings.route_prefix}1", api.app)
app.mount(f"{c2casgiutils.config.settings.route_prefix}c2c", c2casgiutils.app)
app.mount(c2casgiutils.config.settings.route_prefix, ui.app)

# Get Prometheus HTTP server port from environment variable 9000 by default
start_http_server(c2casgiutils.config.settings.prometheus.port)

instrumentator = Instrumentator(should_instrument_requests_inprogress=True)
instrumentator.instrument(app)
