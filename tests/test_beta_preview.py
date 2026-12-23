"""Deterministic, network-free pilot access and quota regression tests."""
import asyncio
import base64
import json
import unittest

from drugagent.beta import PreviewGateway, load_users


PASSWORD = "test-only-password-123"


def credentials(user, password=PASSWORD):
    token = base64.b64encode(f"{user}:{password}".encode())
    return (b"authorization", b"Basic " + token)


async def request(gateway, path="/", method="GET", user=None, extra=()):
    headers = list(extra)
    if user:
        headers.append(credentials(user))
    output = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        output.append(message)

    await gateway(dict(type="http", method=method, path=path, headers=headers),
                  receive, send)
    return output[0]["status"], json.loads(output[1]["body"])


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.created = []

        def factory(user):
            self.created.append(user)
            state = {"user": user, "runs": 0}

            async def app(scope, receive, send):
                if scope["method"] == "POST" and scope["path"] == "/api/runs":
                    state["runs"] += 1
                from drugagent.beta import _json
                await _json(send, 200, dict(state))
            return app

        self.gateway = PreviewGateway(
            {"test1": PASSWORD, "test2": PASSWORD}, factory,
            per_user=2, total=3, concurrent=1,
        )

    async def test_health_and_authentication(self):
        self.assertEqual((await request(self.gateway, "/healthz"))[0], 200)
        self.assertEqual((await request(self.gateway, "/"))[0], 401)
        self.assertEqual((await request(self.gateway, "/", extra=[
            credentials("test1", "wrong")
        ]))[0], 401)
        self.assertEqual(self.created, [])

    async def test_account_separation(self):
        result = await request(self.gateway, "/api/runs", "POST", "test1")
        self.assertEqual(result, (200, {"user": "test1", "runs": 1}))
        result = await request(self.gateway, "/api/runs", "GET", "test2")
        self.assertEqual(result, (200, {"user": "test2", "runs": 0}))
        self.assertEqual(self.created, ["test1", "test2"])

    async def test_run_quota(self):
        for _ in range(2):
            self.assertEqual((await request(self.gateway, "/api/runs", "POST", "test1"))[0], 200)
        self.assertEqual((await request(self.gateway, "/api/runs", "POST", "test1"))[0], 429)
        self.assertEqual((await request(self.gateway, "/api/runs", "POST", "test2"))[0], 200)
        self.assertEqual((await request(self.gateway, "/api/runs", "POST", "test2"))[0], 429)

    async def test_unwanted_cross_site_and_legacy_get(self):
        self.assertEqual((await request(self.gateway, "/api/run", "GET", "test1"))[0], 405)
        result = await request(self.gateway, "/api/runs", "POST", "test1",
                               [(b"sec-fetch-site", b"cross-site")])
        self.assertEqual(result[0], 403)
        result = await request(self.gateway, "/api/runs", "POST", "test1",
                               [(b"origin", b"https://elsewhere.invalid"),
                                (b"host", b"beta.invalid")])
        self.assertEqual(result[0], 403)
        # Rejected requests consume no analysis allowance.
        self.assertEqual((await request(self.gateway, "/api/runs", "POST", "test1"))[0], 200)

    async def test_concurrent_job_is_rejected(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        def factory(user):
            async def app(scope, receive, send):
                from drugagent.beta import _json
                entered.set()
                await release.wait()
                await _json(send, 200, {})
            return app

        gateway = PreviewGateway({"a": PASSWORD, "b": PASSWORD}, factory)
        first = asyncio.create_task(request(gateway, "/api/runs", "POST", "a"))
        await entered.wait()
        try:
            self.assertEqual((await request(gateway, "/api/runs", "POST", "b"))[0], 429)
        finally:
            release.set()
            await first
        self.assertEqual((await request(gateway, "/api/runs", "POST", "b"))[0], 200)

    def test_fail_closed_when_no_invites(self):
        for candidate in ("", "{}", "[]", '{"a":"short"}'):
            with self.assertRaises(ValueError):
                load_users(candidate)
        self.assertEqual(load_users(json.dumps({"a": PASSWORD})), {"a": PASSWORD})


if __name__ == "__main__":
    unittest.main()
