"""Self-contained checks for portal_link.PortalClient (no server, no MT5). Run: python3 test_portal_link.py"""
import asyncio
import httpx

from portal_link import PortalClient, PlanEnded, Unlinked


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def run():
    calls = {"n": 0}

    # 1. token is fetched once, cached, and allowed_mt5 parsed from display pairs
    def ok(req):
        calls["n"] += 1
        assert req.headers["x-bot-key"] == "bs_bot_abc"
        return httpx.Response(200, json={"accessToken": "tok1", "expiresInSec": 900, "pairs": ["XAU/USD", "BTC/USD"]})
    p = PortalClient(server_url="https://s", _key="bs_bot_abc")
    async with client_for(ok) as c:
        assert await p.access_token(c) == "tok1"
        assert await p.access_token(c) == "tok1"   # served from cache
    assert calls["n"] == 1, calls
    assert p.allowed_mt5 == {"XAUUSD", "BTCUSD"}, p.allowed_mt5

    # 2. a near-expired token is refreshed
    p._exp = 0
    def ok2(req):
        calls["n"] += 1
        return httpx.Response(200, json={"accessToken": "tok2", "expiresInSec": 900, "pairs": ["XAU/USD"]})
    async with client_for(ok2) as c:
        assert await p.access_token(c) == "tok2"
    assert calls["n"] == 2
    assert p.allowed_mt5 == {"XAUUSD"}

    # 3. plan ended -> PlanEnded
    p._exp = 0
    async with client_for(lambda r: httpx.Response(403, json={"error": "Premium required", "code": "plan_ended"})) as c:
        try:
            await p.access_token(c); assert False, "expected PlanEnded"
        except PlanEnded:
            pass

    # 4. revoked / unlinked -> Unlinked
    p._exp = 0
    async with client_for(lambda r: httpx.Response(401, json={"error": "unlinked"})) as c:
        try:
            await p.access_token(c); assert False, "expected Unlinked"
        except Unlinked:
            pass

    # 5. no key at all -> Unlinked without a request
    q = PortalClient(server_url="https://s")
    async with client_for(lambda r: httpx.Response(500)) as c:
        try:
            await q.access_token(c); assert False, "expected Unlinked"
        except Unlinked:
            pass

    print("test_portal_link: all 5 checks passed")


async def run_phase2():
    import httpx
    from portal_link import PortalClient, PlanEnded, version_ok, CLIENT_VERSION

    # fetch_signals: swaps key for token, drops null entries
    seq = {"n": 0}
    def h(req):
        if req.url.path == "/api/bot/token":
            return httpx.Response(200, json={"accessToken": "t", "expiresInSec": 900, "pairs": ["XAU/USD", "BTC/USD"]})
        if req.url.path == "/api/bot/signals":
            seq["n"] += 1
            assert req.headers["x-bot-token"] == "t"
            return httpx.Response(200, json={"signals": {"XAUUSD": {"pair": "XAU/USD"}, "BTCUSD": None}})
        return httpx.Response(404)
    p = PortalClient(server_url="https://s", _key="bs_bot_abc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        sig = await p.fetch_signals(c)
    assert set(sig.keys()) == {"XAUUSD"}, sig   # null BTCUSD dropped
    assert seq["n"] == 1

    # fetch_signals sends ?pairs= when the bot narrows to its ticked pairs
    seen = {}
    def h_pairs(req):
        if req.url.path == "/api/bot/token":
            return httpx.Response(200, json={"accessToken": "t", "expiresInSec": 900, "pairs": ["XAU/USD"]})
        seen["pairs"] = req.url.params.get("pairs")
        return httpx.Response(200, json={"signals": {}})
    p = PortalClient(server_url="https://s", _key="bs_bot_abc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(h_pairs)) as c:
        await p.fetch_signals(c, ["XAUUSD", "BTCUSD"])
    assert seen["pairs"] == "XAUUSD,BTCUSD", seen

    # a refused access token is SessionExpired (not Unlinked) and the token is dropped for a fresh swap
    from portal_link import SessionExpired, Unlinked
    def h401(req):
        if req.url.path == "/api/bot/token":
            return httpx.Response(200, json={"accessToken": "t", "expiresInSec": 900, "pairs": []})
        return httpx.Response(401, json={"error": "Bot session expired", "code": "bot_reauth"})
    p = PortalClient(server_url="https://s", _key="bs_bot_abc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(h401)) as c:
        try:
            await p.fetch_signals(c); assert False, "expected SessionExpired"
        except SessionExpired:
            pass
        except Unlinked:
            assert False, "a refused token must not read as unlinked"
    assert p._token is None
    assert CLIENT_VERSION == "1.2.0"

    # re-linking without restarting: a new key drops the old device's token, so the next call swaps the NEW key
    keys_seen = []
    def h_relink(req):
        keys_seen.append(req.headers["x-bot-key"])
        return httpx.Response(200, json={"accessToken": "new", "expiresInSec": 900, "pairs": []})
    p = PortalClient(server_url="https://s", _key="bs_bot_old")
    p._token, p._exp = "old-token", 10**12
    p.set_key("bs_bot_old")          # same key: token kept
    assert p._token == "old-token"
    p.set_key("bs_bot_new")          # new key: token dropped
    async with httpx.AsyncClient(transport=httpx.MockTransport(h_relink)) as c:
        assert await p.access_token(c) == "new"
    assert keys_seen == ["bs_bot_new"], keys_seen
    p.set_key(None)                  # unlinked: no request, Unlinked
    async with httpx.AsyncClient(transport=httpx.MockTransport(h_relink)) as c:
        try:
            await p.access_token(c); assert False, "expected Unlinked"
        except Unlinked:
            pass

    # version gate
    assert version_ok("1.0.0") is True
    assert version_ok("9.9.9") is False
    print("test_portal_link phase2: all checks passed")


def run_link_sync():
    """check_link / unlink_remote: only a definite 401 reads as unlinked; anything else is 'unknown'."""
    import portal_link

    real_client = httpx.Client

    def with_server(handler):
        portal_link.httpx.Client = lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)

    try:
        with_server(lambda r: httpx.Response(200, json={"linked": True}))
        assert portal_link.check_link("https://s", "bs_bot_k") == "linked"
        with_server(lambda r: httpx.Response(401, json={"code": "unlinked"}))
        assert portal_link.check_link("https://s", "bs_bot_k") == "unlinked"
        for code in (500, 502, 404):   # server error / older server: never clears the key
            with_server(lambda r, c=code: httpx.Response(c))
            assert portal_link.check_link("https://s", "bs_bot_k") == "unknown"

        def boom(r):
            raise httpx.ConnectError("offline")
        with_server(boom)
        assert portal_link.check_link("https://s", "bs_bot_k") == "unknown"
        assert portal_link.unlink_remote("https://s", "bs_bot_k") is False

        seen = {}
        def h_unlink(r):
            seen["path"], seen["key"] = r.url.path, r.headers.get("x-bot-key")
            return httpx.Response(200, json={"success": True})
        with_server(h_unlink)
        assert portal_link.unlink_remote("https://s", "bs_bot_k") is True
        assert seen == {"path": "/api/bot/unlink", "key": "bs_bot_k"}, seen
    finally:
        portal_link.httpx.Client = real_client
    print("test_portal_link link sync: all checks passed")


if __name__ == "__main__":
    asyncio.run(run())
    asyncio.run(run_phase2())
    run_link_sync()
