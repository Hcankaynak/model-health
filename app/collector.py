"""The background loop: discover models, test each one, keep the current state."""

import asyncio
import contextlib
import logging
import time
from collections import deque
from statistics import fmean

import httpx

from .config import Settings
from .db import Database
from .prober import http_error_code, probe
from .scores import Scores
from .selection import automatic_skip, skip_reason

log = logging.getLogger("model_health")


class RateLimiter:
    """Allows at most `limit` requests in any 60-second window."""

    def __init__(self, limit: int, window: float = 60):
        self.limit, self.window = limit, window
        self.sent: deque[float] = deque()
        self.lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            if len(self.sent) >= self.limit:
                await asyncio.sleep(max(0, self.sent[0] + self.window - time.monotonic()))
                self.sent.popleft()
            self.sent.append(time.monotonic())


class DiscoveryError(Exception):
    def __init__(self, code: str, http_status: int | None = None):
        super().__init__(code)
        self.code, self.http_status = code, http_status


def summarize(samples: list[dict]) -> dict:
    good = [s for s in samples if s["status"] == "ok"]

    def mean(key: str):
        values = [s[key] for s in good if s[key] is not None]
        return fmean(values) if values else None

    return {
        "attempts": len(samples),
        "successes": len(good),
        "truncated": sum(bool(s["truncated"]) for s in samples),
        **{key: mean(key) for key in ("ttft_s", "total_s", "output_tokens", "tps")},
    }


def health_of(summary: dict, settings: Settings) -> str:
    if summary["successes"] == 0:
        return "failed"
    if summary["successes"] < summary["attempts"]:
        return "degraded"
    ttft, total = summary["ttft_s"] or 0, summary["total_s"]
    if ttft > settings.ttft_red_s or total > settings.total_red_s:
        return "slow"
    if ttft > settings.ttft_green_s or total > settings.total_green_s:
        return "fair"
    return "healthy"


class Collector:
    def __init__(self, settings: Settings, db: Database, client: httpx.AsyncClient):
        self.settings, self.db, self.client = settings, db, client
        self.scores = Scores(settings.scores_path)
        self.choices: dict[str, bool] = db.get_setting("sweep_choices", {})
        self.references: dict[str, str] = db.get_setting("score_references", {})
        self.wake = asyncio.Event()
        self.limiter = RateLimiter(settings.requests_per_minute)
        self.slots = asyncio.Semaphore(settings.concurrency)
        self.models: dict[str, dict] = {}
        self.phase = "starting"
        self.cycle = 0
        self.progress = {"done": 0, "total": 0}
        self.error: dict | None = None
        self.sweep_started_at: float | None = None
        self.last_completed_at: float | None = None
        self.next_run_at: float | None = None
        # Told after each sweep which models changed health: on_changes(changes, cycle).
        self.on_changes = None
        self.changes: list[dict] = []

    async def run_forever(self) -> None:
        while True:
            started = time.time()
            try:
                await self.sweep()
            except Exception:
                # Keep the monitor alive whatever one sweep does.
                log.exception("Sweep crashed")
                self.phase = "error"
                self.error = {"error": "worker_error", "http_status": None}
            # Count from the start of the sweep, so points are evenly spaced.
            # A sweep that overruns the interval is followed by the next one at once.
            wait = min(self.settings.interval, max(0, started + self.settings.interval - time.time()))
            self.next_run_at = time.time() + wait
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), wait)
            self.wake.clear()

    @property
    def sweeping(self) -> bool:
        return self.phase in ("starting", "discovering", "testing")

    def sweep_now(self) -> bool:
        """Start a sweep without waiting for the interval. False if one is already running."""
        if self.sweeping:
            return False
        self.wake.set()
        return True

    @property
    def api_key(self) -> str:
        return self.db.get_setting("api_key") or self.settings.api_key

    def set_api_key(self, key: str | None) -> None:
        self.db.set_setting("api_key", key)
        self.wake.set()

    def skip_reason(self, model_id: str) -> str | None:
        return skip_reason(model_id, self.settings.exclude_models, self.choices)

    def save_choices(self, sweep: dict[str, bool], references: dict[str, str | None]) -> None:
        before = dict(self.choices)
        for model_id, wanted in sweep.items():
            # Only store real choices, so other models keep following the automatic rules.
            automatic = automatic_skip(model_id, self.settings.exclude_models) is None
            if wanted == automatic:
                self.choices.pop(model_id, None)
            else:
                self.choices[model_id] = wanted
        for model_id, name in references.items():
            if name:
                self.references[model_id] = name
            else:
                self.references.pop(model_id, None)
        self.db.set_setting("sweep_choices", self.choices)
        self.db.set_setting("score_references", self.references)
        self.refresh_scores()
        if self.choices != before:
            self.wake.set()

    def match_score(self, model_id: str) -> dict:
        return self.scores.match(model_id, self.references.get(model_id))

    def refresh_scores(self) -> None:
        for model in self.models.values():
            model["intelligence"] = self.match_score(model["id"])

    async def sweep(self) -> None:
        self.phase = "discovering"
        self.next_run_at = None
        self.sweep_started_at = time.time()
        self.progress = {"done": 0, "total": 0}
        self.cycle = self.db.start_sweep(self.sweep_started_at)
        self.changes = []
        was_down = self.error is not None
        try:
            found = await self.discover()
        except DiscoveryError as exc:
            log.warning("Model discovery failed: %s (HTTP %s)", exc.code, exc.http_status)
            self.error = {"error": exc.code, "http_status": exc.http_status}
            self.phase = "error"
            self.db.finish_sweep(self.cycle, time.time(), exc.code)
            if not was_down and self.last_completed_at is not None:
                text = f":red_circle: **The gateway cannot be tested** ({exc.code}"
                text += f", HTTP {exc.http_status})" if exc.http_status else ")"
                self.report({"model": None, "text": text})
            return

        self.error = None
        if was_down and self.last_completed_at is not None:
            self.report({"model": None, "text": ":green_circle: **The gateway answers again.**"})
        self.update_models(found)
        testable = [m for m in self.models.values() if not m["skip_reason"]]
        self.progress = {"done": 0, "total": len(testable)}
        self.phase = "testing"
        await asyncio.gather(*(self.test(model) for model in testable))

        self.last_completed_at = time.time()
        self.db.finish_sweep(self.cycle, self.last_completed_at, None)
        self.db.prune(self.last_completed_at - self.settings.retention_days * 86400)
        self.phase = "idle"
        log.info("Sweep %s: tested %s models", self.cycle, len(testable))
        self.report()

    def report(self, *extra: dict) -> None:
        """Pass this sweep's health changes on, if anything listens."""
        changes = [*extra, *self.changes]
        self.changes = []
        if changes and self.on_changes:
            try:
                self.on_changes(changes, self.cycle)
            except Exception:
                log.exception("Could not report health changes")

    def auth(self, key: str | None = None) -> dict:
        key = key or self.api_key
        return {"Authorization": f"Bearer {key}"} if key else {}

    async def discover(self, key: str | None = None) -> list[dict]:
        """List the gateway's models. `key` tries a key that is not saved yet."""
        try:
            response = await self.client.get(
                "models", headers=self.auth(key), timeout=min(30, self.settings.timeout)
            )
        except httpx.TimeoutException:
            raise DiscoveryError("timeout") from None
        except (httpx.TransportError, httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
            log.warning("Could not reach %smodels: %s: %s", self.client.base_url, type(exc).__name__, exc)
            raise DiscoveryError("network_or_config_error") from None
        if response.status_code != 200:
            # The key is never logged, only its last 4 characters to tell keys apart.
            used = key or self.api_key
            log.warning(
                "GET %smodels answered HTTP %s (key ending %s): %s",
                self.client.base_url,
                response.status_code,
                used[-4:] if len(used) >= 12 else "?",
                response.text[:300].replace("\n", " "),
            )
            raise DiscoveryError(http_error_code(response.status_code), response.status_code)
        try:
            return [m for m in response.json()["data"] if isinstance(m["id"], str)]
        except (ValueError, KeyError, TypeError):
            raise DiscoveryError("protocol_error", 200) from None

    def update_models(self, found: list[dict]) -> None:
        models = {}
        for meta in found:
            model_id = meta["id"]
            reason = self.skip_reason(model_id)
            context, source = meta.get("max_model_len"), "max_model_len"
            if context is None:
                context = self.settings.context_overrides.get(model_id)
                source = "CONTEXT_OVERRIDES" if context is not None else None
            # A model that is no longer tested must not keep, or be picked for, an old result.
            previous = {} if reason else self.models.get(model_id, {})
            models[model_id] = {
                "id": model_id,
                "health": "skipped" if reason else "checking",
                "skip_reason": reason,
                # Until the new result arrives, keep showing the previous one.
                "cycle": previous.get("cycle"),
                "checked_at": previous.get("checked_at"),
                "samples": previous.get("samples", []),
                "summary": previous.get("summary"),
                "context_window_tokens": context,
                "context_source": source,
                "intelligence": self.match_score(model_id),
            }
        self.models = models

    async def test(self, model: dict) -> None:
        async def one_run() -> dict:
            async with self.slots:
                await self.limiter.wait()
                return await probe(
                    self.client,
                    self.auth(),
                    model["id"],
                    self.settings.prompt,
                    self.settings.max_tokens,
                    self.settings.timeout,
                )

        samples = await asyncio.gather(*(one_run() for _ in range(self.settings.runs)))
        for sample in samples:
            self.db.add_sample(self.cycle, model["id"], sample)
        summary = summarize(samples)
        # Compared with the last result while this process runs; the first one after a start is not.
        before = health_of(model["summary"], self.settings) if model["summary"] else None
        health = health_of(summary, self.settings)
        if before is not None and before != health:
            failures = sorted({s["status"] for s in samples if s["status"] != "ok"})
            self.changes.append(
                {"model": model["id"], "before": before, "after": health, "reason": ", ".join(failures)}
            )
        model.update(
            samples=samples,
            summary=summary,
            health=health,
            cycle=self.cycle,
            checked_at=time.time(),
        )
        self.progress["done"] += 1

    def visible_models(self) -> list[dict]:
        """Only the models selected for testing. Follows a new selection at once."""
        return [
            m
            for m in self.models.values()
            if not m["skip_reason"] and self.skip_reason(m["id"]) is None
        ]

    def history(self, since: float) -> dict:
        """Past results of the selected models. The others stay stored, only hidden."""
        data = self.db.history(since)
        data["series"] = {m: v for m, v in data["series"].items() if self.skip_reason(m) is None}
        return data

    def score_list(self) -> list[dict]:
        """Every model in the score database, best first, with the ids we test it under."""
        tested: dict[str, list[str]] = {}
        for model in self.visible_models():
            tested.setdefault(model["intelligence"]["name"], []).append(model["id"])
        ranked = sorted(self.scores.by_name.values(), key=lambda m: -m["score"])
        return [
            {"rank": rank, **m, "tested_as": tested.get(m["name"], [])}
            for rank, m in enumerate(ranked, 1)
        ]

    def status(self) -> dict:
        s = self.settings
        visible = self.visible_models()
        return {
            "phase": self.phase,
            "now": time.time(),
            "cycle": self.cycle,
            "sweep_started_at": self.sweep_started_at,
            "last_completed_at": self.last_completed_at,
            "next_run_at": self.next_run_at,
            "progress": self.progress,
            "collector_error": self.error,
            "config": {
                "interval": s.interval,
                "timeout": s.timeout,
                "max_tokens": s.max_tokens,
                "runs": s.runs,
                "requests_per_minute": s.requests_per_minute,
                "prompt": s.prompt,
                "thresholds": {
                    "ttft_green_s": s.ttft_green_s,
                    "ttft_red_s": s.ttft_red_s,
                    "total_green_s": s.total_green_s,
                    "total_red_s": s.total_red_s,
                    "tps_green": s.tps_green,
                    "tps_yellow": s.tps_yellow,
                },
            },
            "models": visible,
            "hidden_models": len(self.models) - len(visible),
        }

    def pick(self, kind: str) -> str | None:
        """The model to use now, chosen among those that are currently working.

        fastest: highest tokens/sec. smartest: highest intelligence score.
        best: smartest among healthy models above the green tokens/sec line.
        """
        # A failed discovery means the last results no longer describe the gateway.
        if self.error:
            return None
        working = [
            m
            for m in self.visible_models()
            if m["summary"] and m["summary"]["successes"] and m["summary"]["tps"]
        ]

        def speed(m):
            return m["summary"]["tps"]

        def score(m):
            value = m["intelligence"]["score"]
            return -1 if value is None else value

        if kind == "fastest":
            return max(working, key=speed)["id"] if working else None
        if kind == "smartest":
            working = [m for m in working if score(m) >= 0]
        else:
            # Judge the summary, because "health" reads "checking" during a sweep.
            good = [
                m
                for m in working
                if speed(m) > self.settings.tps_green
                and health_of(m["summary"], self.settings) == "healthy"
            ]
            working = good or working
        return max(working, key=lambda m: (score(m), speed(m)))["id"] if working else None
