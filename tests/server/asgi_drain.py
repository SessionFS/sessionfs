"""An httpx ASGI transport that finishes post-response work before returning.

The SQLite test engine (``sqlite+aiosqlite://`` with a ``StaticPool``) shares
ONE connection across every session in a test. A task started through
:func:`sessionfs.server.post_response.spawn` that is still running when the
test sends its next request shares that connection with the new request;
when the task closes its session, the ROLLBACK undoes the request's
uncommitted writes (see ``test_sqlite_test_engine_semantics.py``).

:class:`DrainingASGITransport` makes that overlap impossible: every request
returns only once the post-response tasks started on this event loop have
finished, so the next request never runs alongside one. Production
(PostgreSQL, one connection per session) does not need this.
"""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, Request, Response

from sessionfs.server import post_response


async def drain_post_response_tasks() -> None:
    """Wait for every post-response task started on the running loop.

    Tasks left over from another test's (closed) loop are ignored: they can't
    be awaited here and can't touch this test's engine.
    """
    loop = asyncio.get_running_loop()
    while True:
        pending = [
            t for t in list(post_response._tasks)
            if not t.done() and t.get_loop() is loop
        ]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


class DrainingASGITransport(ASGITransport):
    """``ASGITransport`` whose requests wait for post-response tasks."""

    async def handle_async_request(self, request: Request) -> Response:
        try:
            return await super().handle_async_request(request)
        finally:
            await drain_post_response_tasks()
