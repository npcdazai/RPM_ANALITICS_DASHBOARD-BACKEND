"""Server-Sent Events — push a signal to the browser when the DB data advances,
so the dashboard live-refreshes instead of waiting for its poll interval.

The stream emits a small JSON event whenever the cache *generation* changes (the
generation tracks the DB sync watermark, see app/core/cache.py). The payload is
only a generation token — never business data.

Auth: the browser EventSource API cannot set an Authorization header, so the JWT
is passed as `?access_token=`. This router is therefore mounted OUTSIDE the
bearer-guarded group and validates the token itself.
"""

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.core import cache
from app.core.security import authenticate_token

logger = logging.getLogger("rpm.events")
router = APIRouter()

_POLL_SECONDS = 1.0        # how often the stream checks the generation
_HEARTBEAT_SECONDS = 20.0  # keep-alive comment cadence (defeats idle proxies)


@router.get("")
async def stream(request: Request, access_token: str = Query(None)):
    # Shares `authenticate_token` with the bearer path in auth.require_auth
    # so a token-shape change lands in exactly one place (POR V5).
    # Any valid role (VIEWER or higher) can open the stream — it carries no
    # business data, only a generation token that invalidates the react-query
    # cache. No role gating needed beyond "logged in".
    # Token validation does network I/O (auth-state cache / DB): keep it off
    # the event loop so one slow lookup cannot stall every stream on this worker.
    if await run_in_threadpool(authenticate_token, access_token) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing token")

    async def _gen():
        # Both values are in-process copies refreshed by the cache poller
        # thread — reading them here costs no Redis or DB round trip, however
        # many streams are open.
        last = cache.current_generation()
        last_fams = cache.family_generations()
        # Announce the starting point so the client knows it is connected.
        yield f"event: sync\ndata: {json.dumps({'generation': last})}\n\n"
        since_beat = 0.0
        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(_POLL_SECONDS)
            since_beat += _POLL_SECONDS
            cur = cache.current_generation()
            fams = cache.family_generations()
            if cur != last:
                # Global generation (DB watermark moved): any cached endpoint
                # may have changed. `families: ["*"]` = invalidate everything.
                last, last_fams = cur, fams
                payload = {"generation": cur, "families": ["*"]}
                yield f"event: invalidate\ndata: {json.dumps(payload)}\n\n"
                since_beat = 0.0
            elif fams != last_fams:
                # Only some metric families changed (rollup worker): clients
                # refetch just the queries tagged with those families.
                changed = sorted(k for k in fams if fams.get(k) != last_fams.get(k))
                last_fams = fams
                payload = {"generation": cur, "families": changed}
                yield f"event: invalidate\ndata: {json.dumps(payload)}\n\n"
                since_beat = 0.0
            elif since_beat >= _HEARTBEAT_SECONDS:
                yield ": keep-alive\n\n"
                since_beat = 0.0

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Disable proxy buffering so events arrive immediately (nginx).
            "X-Accel-Buffering": "no",
        },
    )
