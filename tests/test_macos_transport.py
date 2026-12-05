# pyright: basic, reportAttributeAccessIssue=false
"""Exercise PR #279 connection behavior against a local HTTP server."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from aiohttp import web

from custom_components.findmy.experimental_macos import MacOSAppleAccount


async def test_only_gsa_uses_fresh_connections_and_both_sessions_close():
    transports = []

    async def handle(request):
        reused = request.transport in transports
        transports.append(request.transport)
        return web.Response(status=429 if reused else 200)

    app = web.Application()
    app.router.add_post("/login", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/login"
    provider = MagicMock()
    provider.close = AsyncMock()
    account = MacOSAppleAccount(provider)
    # No provider is touched here; the test exercises only HTTP lifetime/transport.
    clients = []
    try:
        gsa = [await account._gsa_http.post(url) for _ in range(2)]
        normal = [await account._http.post(url) for _ in range(2)]
        assert [response.status_code for response in gsa] == [200, 200]
        assert [response.status_code for response in normal] == [200, 429]
        clients = [account._gsa_http._session, account._http._session]
        await account.close()
        assert all(client is not None and client.closed for client in clients)
        await account.close()  # idempotent
    finally:
        await account.close()
        await runner.cleanup()


async def test_signin_and_2fa_route_to_the_same_gsa_session():
    provider = MagicMock()
    provider.close = AsyncMock()
    account = MacOSAppleAccount(provider)
    reply = MagicMock()
    account._gsa_http.request = AsyncMock(return_value=reply)
    try:
        assert await account._http.post("https://gsa.apple.com/grandslam/GsService2") is reply
        assert await account._http.get("https://gsa.apple.com/auth/verify/trusteddevice") is reply
        assert account._gsa_http.request.await_count == 2
        assert account._http._session is None
    finally:
        await account.close()
