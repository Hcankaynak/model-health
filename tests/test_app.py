import asyncio
import json
import os
import time

os.environ["MOCK_DELAY"] = "0"

import httpx
import pytest

from app.collector import Collector, RateLimiter, health_of, summarize
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.prober import probe
from app.scores import BUNDLED, Scores
from app.selection import skip_reason
from scripts.mock_gateway import app as gateway


def settings(**values) -> Settings:
    defaults = {"api_key": "test", "db_path": ":memory:", "scores_path": "/nonexistent/scores.csv", "base_url": "http://gw/v1"}
    return Settings(_env_file=None, **(defaults | values))


def run_probe(handler, timeout=5):
    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(base_url="http://gw/v1/", transport=transport) as client:
            return await probe(client, {}, "m", "hi", 100, timeout)

    return asyncio.run(go())


def sse(*chunks, done=True):
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
    text += "data: [DONE]\n\n" if done else ""
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


def delta(finish=None, **values):
    return {"choices": [{"delta": values, "finish_reason": finish}]}


USAGE = {
    "choices": [],
    "usage": {"completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 20}},
}


def test_probe_reads_server_reported_usage():
    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"] == {"include_usage": True}
        return sse(delta(reasoning="hm"), delta(content="1 2"), delta("stop"), USAGE)

    result = run_probe(handler)
    assert result["status"] == "ok"
    assert (result["output_tokens"], result["reasoning_tokens"]) == (50, 20)
    assert result["text_chars"] == 3
    assert result["tps"] == pytest.approx(50 / result["total_s"])
    assert 0 < result["ttft_s"] <= result["total_s"]


@pytest.mark.parametrize(
    "response, expected",
    [
        (httpx.Response(401), "access_denied"),
        (httpx.Response(404), "not_found"),
        (httpx.Response(422), "payload_rejected"),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503), "server_error"),
        (httpx.Response(200, text="<html>"), "protocol_error"),
        (httpx.Response(200, json={"error": {"message": "x"}}), "api_error"),
        (sse({"error": {"message": "x"}}), "api_error"),
        (sse(delta(content="1 2"), done=False), "incomplete_stream"),
        (sse(delta("stop"), USAGE), "empty_output"),
        (sse(delta(reasoning="hm"), delta("length"), USAGE), "token_budget_exhausted"),
    ],
)
def test_probe_failures(response, expected):
    result = run_probe(lambda request: response)
    assert result["status"] == expected
    assert result["tps"] is None


def test_probe_timeout_and_network_error():
    async def slow(request):
        await asyncio.sleep(5)

    def refuse(request):
        raise httpx.ConnectError("refused")

    assert run_probe(slow, timeout=0.05)["status"] == "timeout"
    assert run_probe(refuse)["status"] == "network_error"


def test_non_streamed_answer_has_no_ttft():
    body = {
        "choices": [{"message": {"content": "1 2"}, "finish_reason": "stop"}],
        "usage": {"completion_tokens": 5},
    }
    result = run_probe(lambda request: httpx.Response(200, json=body))
    assert (result["status"], result["streamed"], result["ttft_s"]) == ("ok", False, None)


def test_skip_rules():
    assert "non-text" in skip_reason("openai/whisper-large-v3", [], {})
    assert "non-text" in skip_reason("BAAI/bge-m3", [], {})
    assert "alias" in skip_reason("gemma", [], {})
    assert "EXCLUDE" in skip_reason("internal-model-1", ["^internal-"], {})
    assert skip_reason("Qwen3-VL-8B", [], {}) is None
    assert skip_reason("gemma", [], {"gemma": True}) is None
    assert "Not selected" in skip_reason("Qwen3-VL-8B", [], {"Qwen3-VL-8B": False})


@pytest.mark.parametrize(
    "model_id, expected",
    [
        ("openai/gpt-oss-120b", "gpt-oss-120b"),
        ("Qwen/Qwen3.5-35B-A3B-FP8", "Qwen3.5-35B-A3B"),
        ("Qwen/Qwen3-30B-A3B-Instruct-2507-FP8", "Qwen3-30B-A3B-Instruct (Jul 2025)"),
        ("meta-llama/Llama-3.3-70B-Instruct", "Llama 3.3 70B"),
        ("google/gemma-4-31B-it", "Gemma 4 31B IT"),
        ("my-company/custom-7B", None),
    ],
)
def test_score_matching(model_id, expected):
    assert Scores(BUNDLED).match(model_id)["name"] == expected


def test_scores_file_is_replaced_only_by_a_valid_one(tmp_path):
    scores = Scores(tmp_path / "scores.csv")
    assert scores.match("x", chosen="GLM-5.3")["status"] == "chosen"
    with pytest.raises(ValueError):
        scores.replace("<html>")
    assert len(scores.by_name) > 200
    text = "Model,eci\n" + "\n".join(f"model-{i},{i}" for i in range(60))
    scores.replace(text)
    assert Scores(tmp_path / "scores.csv").match("org/Model-7")["score"] == 7


@pytest.mark.parametrize(
    "ttft, total, expected",
    [(1, 5, "healthy"), (3, 5, "fair"), (1, 11, "fair"), (6, 8, "slow"), (1, 31, "slow")],
)
def test_health(ttft, total, expected):
    ok = {"status": "ok", "ttft_s": ttft, "total_s": total, "output_tokens": 1, "tps": 1, "truncated": False}
    bad = ok | {"status": "timeout"}
    assert health_of(summarize([ok]), settings()) == expected
    assert health_of(summarize([ok, bad]), settings()) == "degraded"
    assert health_of(summarize([bad]), settings()) == "failed"


def test_rate_limiter_spaces_requests():
    async def go():
        limiter = RateLimiter(2, window=0.2)
        started = time.monotonic()
        for _ in range(3):
            await limiter.wait()
        return time.monotonic() - started

    assert asyncio.run(go()) >= 0.19


def test_sweeps_start_one_interval_apart():
    async def go():
        collector = Collector(settings(interval=0.2), Database(":memory:"), None)
        starts = []

        async def sweep():
            starts.append(time.monotonic())
            await asyncio.sleep(0.1)

        collector.sweep = sweep
        task = asyncio.create_task(collector.run_forever())
        await asyncio.sleep(0.5)
        task.cancel()
        return starts

    starts = asyncio.run(go())
    assert len(starts) == 3
    assert starts[2] - starts[0] == pytest.approx(0.4, abs=0.06)


def test_total_outage_appears_as_a_gap():
    async def go():
        db = Database(":memory:")
        up = True

        def handler(request):
            if not up:
                return httpx.Response(503)
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "model-1"}]})
            return sse(delta(content="1"), delta("stop"), USAGE)

        async with httpx.AsyncClient(
            base_url="http://gw/v1/", transport=httpx.MockTransport(handler)
        ) as client:
            collector = Collector(settings(), db, client)
            await collector.sweep()
            assert collector.pick("fastest") == "model-1"
            up = False
            await collector.sweep()
            assert collector.error == {"error": "server_error", "http_status": 503}
            assert collector.pick("fastest") is None
            up = True
            await collector.sweep()
            assert collector.error is None
        return db.history(0)

    history = asyncio.run(go())
    assert len(history["sweeps"]) == 3
    values = history["series"]["model-1"]
    assert values[0] and values[1] is None and values[2]


def test_best_prefers_a_healthy_model_over_a_smarter_slow_one():
    collector = Collector(settings(), Database(":memory:"), None)
    for name, score, ttft in [("smart-slow", 50, 6), ("good-1", 40, 1), ("quick-1", 10, 1)]:
        summary = {"attempts": 1, "successes": 1, "ttft_s": ttft, "total_s": 8, "tps": 100 - score}
        collector.models[name] = {"id": name, "skip_reason": None, "summary": summary, "intelligence": {"score": score}}
    assert [collector.pick(k) for k in ("best", "smartest", "fastest")] == ["good-1", "smart-slow", "quick-1"]


def test_whole_app_against_mock_gateway():
    async def go():
        app = create_app(settings(), transport=httpx.ASGITransport(app=gateway))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://app", transport=httpx.ASGITransport(app=app)
            ) as web,
        ):
            async with asyncio.timeout(10):
                while (status := (await web.get("/api/status")).json())["phase"] != "idle":
                    await asyncio.sleep(0.02)
            models = {m["id"]: m for m in status["models"]}
            assert models["mock/GLM-5.3"]["health"] == "healthy"
            assert models["mock/Broken-13B"]["health"] == "failed"
            assert models["mock/Limited-9B"]["samples"][0]["status"] == "rate_limited"
            assert "gemma" not in models and status["hidden_models"] == 3
            assert status["progress"] == {"done": 8, "total": 8}

            assert (await web.get("/api/pick/smartest")).text == "mock/GLM-5.3"
            assert (await web.get("/api/pick/best")).text == "mock/GLM-5.3"
            assert (await web.get("/api/pick/other")).status_code == 422

            history = (await web.get("/api/history")).json()
            assert len(history["sweeps"]) == 1
            assert history["series"]["mock/Broken-13B"] == [None]

            scores = (await web.get("/api/scores")).json()["models"]
            assert len(scores) > 200
            assert [m["score"] for m in scores] == sorted((m["score"] for m in scores), reverse=True)
            glm = next(m for m in scores if m["name"] == "GLM-5.3")
            assert glm["tested_as"] == ["mock/GLM-5.3"]
            assert glm["low"] < glm["score"] < glm["high"] and glm["weights"] == "Open weights"

            assert "Admin password" in (await web.get("/admin")).text
            assert (await web.get("/admin.html")).status_code == 404
            for public in ("/", "/history.html", "/intelligence.html", "/intelligence.js", "/app.js", "/history.js", "/common.js", "/openapi.json", "/api/status"):
                text = (await web.get(public)).text.lower()
                assert "admin" not in text and "zulip" not in text

            page = await web.get("/")
            assert page.status_code == 200 and "Model Health" in page.text

    asyncio.run(go())


def test_admin_page_api():
    async def go():
        config = settings(admin_password="pässword", requests_per_minute=1000)
        app = create_app(config, transport=httpx.ASGITransport(app=gateway))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://app", transport=httpx.ASGITransport(app=app)) as web,
        ):
            collector = app.state.collector

            async def next_sweep(cycle):
                async with asyncio.timeout(10):
                    while collector.cycle <= cycle or collector.phase != "idle":
                        await asyncio.sleep(0.02)

            await next_sweep(0)
            for method, path in [
                ("GET", ""),
                ("PUT", "/key"),
                ("DELETE", "/key"),
                ("GET", "/models"),
                ("PUT", "/models"),
                ("POST", "/scores"),
                ("POST", "/sweep"),
                ("GET", "/visitors"),
                ("GET", "/zulip"),
                ("PUT", "/zulip"),
                ("DELETE", "/zulip"),
                ("POST", "/zulip/test"),
            ]:
                assert (await web.request(method, f"/api/admin{path}")).status_code == 401
            web.headers["Authorization"] = "Bearer p%C3%A4ssword"

            # A rejected key is not saved; a good one is, and is never sent back.
            assert (await web.get("/api/admin")).json()["key"]["source"] == "env"
            assert (await web.put("/api/admin/key", json={"api_key": "invalid-key"})).status_code == 400
            assert collector.api_key == "test"
            saved = await web.put("/api/admin/key", json={"api_key": "secret-key-12345"})
            assert saved.json()["key"] == {"source": "admin", "ending": "2345"}
            assert "secret-key" not in saved.text
            assert collector.auth() == {"Authorization": "Bearer secret-key-12345"}
            await next_sweep(1)

            models = {m["id"]: m for m in (await web.get("/api/admin/models")).json()}
            assert models["mock/GLM-5.3"]["sweep"] and not models["gemma"]["sweep"]
            choices = {
                "sweep": {"mock/GLM-5.3": False, "gemma": True, "mock/Flaky-7B": True},
                "references": {"mock/Flaky-7B": "Qwen3-8B"},
            }
            assert (await web.put("/api/admin/models", json=choices)).status_code == 200
            await next_sweep(2)
            assert collector.models["mock/GLM-5.3"]["health"] == "skipped"

            async def shown():
                status = (await web.get("/api/status")).json()
                history = (await web.get("/api/history")).json()
                return {m["id"] for m in status["models"]}, history["series"]

            visible, series = await shown()
            assert "mock/GLM-5.3" not in visible and "mock/GLM-5.3" not in series
            assert "gemma" in visible and "gemma" in series
            assert collector.models["mock/GLM-5.3"]["summary"] is None
            assert collector.models["gemma"]["health"] != "skipped"
            assert collector.models["mock/Flaky-7B"]["intelligence"]["name"] == "Qwen3-8B"
            # Choices equal to the automatic rule are not stored.
            assert app.state.db.get_setting("sweep_choices") == {"mock/GLM-5.3": False, "gemma": True}

            # Hiding takes effect at once; adding back brings the old results back too.
            hide = {"sweep": {"mock/Flaky-7B": False, "mock/GLM-5.3": True}}
            await web.put("/api/admin/models", json=hide)
            visible, series = await shown()
            assert "mock/Flaky-7B" not in visible and "mock/Flaky-7B" not in series
            assert series["mock/GLM-5.3"][0] is not None
            await next_sweep(3)
            assert "mock/GLM-5.3" in (await shown())[0]

            # Sweep now: starts one at once, but never a second one alongside it.
            cycle = collector.cycle
            answer = (await web.post("/api/admin/sweep")).json()
            assert answer == {"started": True, "cycle": cycle}
            await next_sweep(cycle)
            collector.phase = "testing"
            assert (await web.post("/api/admin/sweep")).json()["started"] is False
            collector.phase = "idle"

            bad = {"references": {"gemma": "No such model"}}
            assert (await web.put("/api/admin/models", json=bad)).status_code == 400
            await web.delete("/api/admin/key")
            assert collector.api_key == "test"

    asyncio.run(go())


def test_admin_is_off_without_a_password():
    async def go():
        app = create_app(settings(), transport=httpx.ASGITransport(app=gateway))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://app", transport=httpx.ASGITransport(app=app)) as web,
        ):
            answer = await web.get("/api/admin", headers={"Authorization": "Bearer "})
            assert answer.status_code == 503

    asyncio.run(go())


def test_visitor_counts(monkeypatch):
    import datetime

    from app import visitors

    async def go():
        config = settings(admin_password="pw", interval=3600)
        app = create_app(config, transport=httpx.ASGITransport(app=gateway))
        browser = {"User-Agent": "Mozilla/5.0"}
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://app", transport=httpx.ASGITransport(app=app)) as web,
        ):
            async def visit(*paths, headers=browser, as_new=False):
                if as_new:
                    web.cookies.clear()
                for path in paths:
                    await web.get(path, headers=headers)

            def on(day):
                monkeypatch.setattr(visitors, "today", lambda: datetime.date(2026, 12, day))

            on(1)
            await visit("/", as_new=True)  # browser A
            on(2)
            await visit("/history.html", "/intelligence.html", "/app.js", "/nope.html", as_new=True)  # B
            on(14)
            await visit("/")  # B again
            await visit("/", "/", as_new=True)  # C
            await visit("/", headers={"User-Agent": "Googlebot/2.1"}, as_new=True)
            await visit("/admin", as_new=True)

            totals = (await web.get("/api/admin/visitors", headers={"Authorization": "Bearer pw"})).json()
            return totals

    totals = asyncio.run(go())
    assert totals["day"] == {"visitors": 2, "views": 3}
    assert totals["week"] == {"visitors": 2, "views": 3}
    assert totals["month"] == {"visitors": 3, "views": 6}
    assert totals["year"] == {"visitors": 3, "views": 6}


@pytest.mark.parametrize("value, expected", [("true", True), ("", True), ("false", False), ("0", False)])
def test_tls_verify_switch(value, expected):
    assert Settings(tls_verify=value).gateway_verify() is expected


def test_tls_verify_ca_file():
    import certifi
    import ssl

    assert isinstance(Settings(tls_verify=certifi.where()).gateway_verify(), ssl.SSLContext)


class FakeZulip:
    """Records what is posted to Zulip and answers like Zulip does."""

    def __init__(self):
        self.sent, self.status = [], 200

    def __call__(self, request):
        from urllib.parse import parse_qs

        assert request.url.path == "/api/v1/messages"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.sent.append({"auth": request.headers["authorization"], **form})
        if self.status == 401:
            return httpx.Response(401, json={"result": "error", "msg": "Invalid API key"})
        if self.status == 400:
            return httpx.Response(400, json={"result": "error", "msg": "Channel 'nope' does not exist"})
        return httpx.Response(200, json={"result": "success", "id": len(self.sent)})


ZULIP_ENV = {
    "zulip_site": "https://chat.example.com",
    "zulip_email": "bot@chat.example.com",
    "zulip_api_key": "env-zulip-key-0000",
    "zulip_channel": "ops",
}


def test_zulip_reports_health_changes():
    from app.zulip import Zulip

    async def go():
        db = Database(":memory:")
        fake = FakeZulip()
        state = {"a": True, "b": True, "up": True}

        def handler(request):
            if not state["up"]:
                return httpx.Response(503)
            if request.url.path.endswith("/models"):
                return httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})
            model = json.loads(request.content)["model"][-1]
            if not state[model]:
                return httpx.Response(429)
            return sse(delta(content="1"), delta("stop"), USAGE)

        zulip = Zulip(settings(**ZULIP_ENV), db, httpx.MockTransport(fake))
        async with httpx.AsyncClient(base_url="http://gw/v1/", transport=httpx.MockTransport(handler)) as client:
            collector = Collector(settings(), db, client)
            collector.on_changes = zulip.notify

            async def sweep():
                await collector.sweep()
                await asyncio.gather(*zulip.tasks)

            await sweep()  # first results: nothing to compare with
            await sweep()  # no change
            assert fake.sent == []

            state["a"] = False
            await sweep()
            assert len(fake.sent) == 1
            message = fake.sent[0]
            assert (message["type"], message["to"], message["topic"]) == ("stream", "ops", "model health")
            assert "`model-a`" in message["content"] and "healthy" in message["content"]
            assert "failed (rate_limited)" in message["content"] and "model-b" not in message["content"]
            import base64
            assert message["auth"] == "Basic " + base64.b64encode(b"bot@chat.example.com:env-zulip-key-0000").decode()
            assert zulip.last["error"] is None

            # Only the chosen models are reported.
            zulip.save({"models": ["model-b"]})
            state["a"] = True
            await sweep()
            assert len(fake.sent) == 1
            state["b"] = False
            await sweep()
            assert len(fake.sent) == 2 and "`model-b`" in fake.sent[1]["content"]

            # The gateway going down and coming back is reported once each.
            state["up"] = False
            await sweep()
            await sweep()
            state["up"] = True
            await sweep()
            assert ["cannot be tested" in m["content"] for m in fake.sent[2:]] == [True, False]
            assert "answers again" in fake.sent[3]["content"]

            # Turned off: nothing is sent. Failures are remembered, not raised.
            zulip.save({"enabled": False})
            state["b"] = True
            await sweep()
            assert len(fake.sent) == 4
            zulip.save({"enabled": True})
            fake.status = 401
            state["b"] = False
            await sweep()
            assert zulip.last["error"] == "Zulip rejected the bot email or API key."

    asyncio.run(go())


def test_zulip_admin_api():
    async def go():
        fake = FakeZulip()
        config = settings(admin_password="pw", interval=3600, **ZULIP_ENV)
        app = create_app(config, transport=httpx.ASGITransport(app=gateway), zulip_transport=httpx.MockTransport(fake))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://app", transport=httpx.ASGITransport(app=app)) as web,
        ):
            web.headers["Authorization"] = "Bearer pw"
            data = (await web.get("/api/admin/zulip")).json()
            assert data["active"] and data["channel"] == "ops" and data["key_ending"] == "0000"
            assert set(data["source"].values()) == {"env"}
            assert "env-zulip-key" not in str(data)

            # Saved values replace .env; an empty key keeps the current one.
            saved = await web.put("/api/admin/zulip", json={"channel": "alerts", "topic": "models", "api_key": ""})
            data = saved.json()
            assert (data["channel"], data["topic"], data["key_ending"]) == ("alerts", "models", "0000")
            assert data["source"]["channel"] == "admin" and data["source"]["api_key"] == "env"
            data = (await web.put("/api/admin/zulip", json={"api_key": "admin-zulip-key-9999", "site": "https://z.example.com/"})).json()
            assert data["key_ending"] == "9999" and data["site"] == "https://z.example.com"
            assert "admin-zulip-key" not in str(data)
            assert (await web.put("/api/admin/zulip", json={"site": "javascript:alert(1)"})).status_code == 422

            data = (await web.put("/api/admin/zulip", json={"all_models": False, "models": ["mock/GLM-5.3"]})).json()
            assert data["models"] == ["mock/GLM-5.3"]
            data = (await web.put("/api/admin/zulip", json={"all_models": True})).json()
            assert data["models"] is None

            answer = await web.post("/api/admin/zulip/test")
            assert answer.status_code == 200 and answer.json()["last"]["error"] is None
            assert fake.sent[-1]["to"] == "alerts" and "Test message" in fake.sent[-1]["content"]
            fake.status = 400
            answer = await web.post("/api/admin/zulip/test")
            assert answer.status_code == 502 and "does not exist" in answer.json()["detail"]

            data = (await web.delete("/api/admin/zulip")).json()
            assert data["channel"] == "ops" and data["key_ending"] == "0000"

    asyncio.run(go())


def test_zulip_needs_all_settings():
    from app.zulip import Zulip

    zulip = Zulip(settings(), Database(":memory:"))
    assert not zulip.active and zulip.overview()["complete"] is False
    zulip.notify([{"model": "m", "before": "healthy", "after": "failed"}], 1)
    assert not zulip.tasks


def test_zulip_certificate_checking():
    from app.zulip import Zulip

    def zulip(**values):
        return Zulip(settings(**ZULIP_ENV, **values), Database(":memory:"))

    # Follows MH_TLS_VERIFY unless MH_ZULIP_TLS_VERIFY is set.
    for values, expected in [
        ({}, True),
        ({"tls_verify": "false"}, False),
        ({"tls_verify": "false", "zulip_tls_verify": "true"}, True),
        ({"zulip_tls_verify": "off"}, False),
    ]:
        z = zulip(**values)
        assert z.overview()["check_certificate"] is expected
        assert z.verify(z.config()) is expected

    # The admin page can turn checking off, or back on with the system's CAs.
    z = zulip()
    z.save({"check_certificate": False})
    assert z.verify(z.config()) is False
    z = zulip(tls_verify="false")
    z.save({"check_certificate": True})
    assert z.verify(z.config()) is True

    def untrusted(request):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    from app.zulip import ZulipError

    z = Zulip(settings(**ZULIP_ENV), Database(":memory:"), httpx.MockTransport(untrusted))
    with pytest.raises(ZulipError, match="certificate is not trusted"):
        asyncio.run(z.send("hi"))
