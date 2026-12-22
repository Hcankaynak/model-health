"""Zulip notifications: a bot posts to a channel when the health of a model changes.

Settings come from .env (MH_ZULIP_*); values saved on the admin page replace them.
"""

import asyncio
import logging
import time

import httpx

from .config import Settings, tls_verify, turned_off
from .db import Database

log = logging.getLogger("model_health")

# Fields that can be set in .env and replaced on the admin page.
FIELDS = ("enabled", "site", "email", "api_key", "channel", "topic", "models", "check_certificate")
ICONS = {
    "healthy": ":green_circle:",
    "fair": ":yellow_circle:",
    "slow": ":orange_circle:",
    "degraded": ":orange_circle:",
    "failed": ":red_circle:",
}


class ZulipError(Exception):
    pass


def describe(health: str | None) -> str:
    if health is None:
        return "not tested"
    return f"{ICONS.get(health, ':white_circle:')} {health}"


def change_message(changes: list[dict], cycle: int) -> str:
    lines = [f"**Model health changed** (sweep {cycle})", ""]
    for c in changes:
        line = f"- `{c['model']}`: {describe(c['before'])} → {describe(c['after'])}"
        if c.get("reason"):
            line += f" ({c['reason']})"
        lines.append(line)
    return "\n".join(lines)


class Zulip:
    def __init__(self, settings: Settings, db: Database, transport=None):
        self.settings, self.db, self.transport = settings, db, transport
        self.last: dict | None = db.get_setting("zulip_last")
        self.tasks: set[asyncio.Task] = set()

    def from_env(self) -> dict:
        s = self.settings
        return {
            "enabled": s.zulip_enabled,
            "site": s.zulip_site,
            "email": s.zulip_email,
            "api_key": s.zulip_api_key,
            "channel": s.zulip_channel,
            "topic": s.zulip_topic,
            "models": None,  # None: every model that is swept
            "check_certificate": not turned_off(self.env_verify),
        }

    @property
    def env_verify(self) -> str:
        """MH_ZULIP_TLS_VERIFY, or MH_TLS_VERIFY when that is not set."""
        return self.settings.zulip_tls_verify.strip() or self.settings.tls_verify

    def verify(self, config: dict):
        if not config["check_certificate"]:
            return False
        # Ticked on the admin page while .env turns checking off: use the system's CAs.
        return True if turned_off(self.env_verify) else tls_verify(self.env_verify)

    @property
    def saved(self) -> dict:
        return self.db.get_setting("zulip", {})

    def config(self) -> dict:
        return self.from_env() | self.saved

    @staticmethod
    def complete(config: dict) -> bool:
        return all(config[k] for k in ("site", "email", "api_key", "channel"))

    @property
    def active(self) -> bool:
        config = self.config()
        return bool(config["enabled"]) and self.complete(config)

    def save(self, changes: dict) -> None:
        """Store the given fields. An empty API key keeps the current one."""
        if not changes.get("api_key"):
            changes.pop("api_key", None)
        if "site" in changes:
            changes["site"] = changes["site"].strip().rstrip("/")
        self.db.set_setting("zulip", self.saved | changes)

    def reset(self) -> None:
        """Forget what was saved on the admin page and use .env again."""
        self.db.set_setting("zulip", None)

    def overview(self) -> dict:
        """What the admin page shows. The API key itself is never sent back."""
        config, saved = self.config(), self.saved
        key = config["api_key"]
        return {
            "enabled": bool(config["enabled"]),
            "active": self.active,
            "complete": self.complete(config),
            "site": config["site"],
            "email": config["email"],
            "channel": config["channel"],
            "topic": config["topic"],
            "models": config["models"],
            "check_certificate": bool(config["check_certificate"]),
            "key_ending": key[-4:] if len(key) >= 12 else None,
            "key_set": bool(key),
            "source": {f: "admin" if f in saved else "env" for f in FIELDS},
            "last": self.last,
        }

    def wanted(self, model_id: str) -> bool:
        models = self.config()["models"]
        return models is None or model_id in models

    async def send(self, content: str, config: dict | None = None) -> None:
        """Post one message to the channel. Raises ZulipError with a readable reason."""
        config = config or self.config()
        if not self.complete(config):
            raise ZulipError("Zulip is not set up: the URL, bot email, API key and channel are all needed.")
        try:
            # Its own client: the gateway key must never reach Zulip, nor the Zulip key the gateway.
            async with httpx.AsyncClient(
                timeout=20,
                transport=self.transport,
                verify=self.verify(config),
            ) as client:
                response = await client.post(
                    f"{config['site']}/api/v1/messages",
                    auth=(config["email"], config["api_key"]),
                    data={
                        "type": "stream",
                        "to": config["channel"],
                        "topic": config["topic"] or "model health",
                        "content": content,
                    },
                )
        except httpx.TimeoutException:
            raise ZulipError("Zulip did not answer in time.") from None
        except (httpx.HTTPError, ValueError, OSError) as exc:
            log.warning("Could not reach Zulip at %s: %s: %s", config["site"], type(exc).__name__, exc)
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                raise ZulipError(
                    "Zulip's HTTPS certificate is not trusted. Untick \"Check Zulip's HTTPS certificate\", "
                    "or set MH_ZULIP_TLS_VERIFY to the path of your CA file."
                ) from None
            raise ZulipError("Zulip cannot be reached. Check the URL.") from None
        if response.status_code == 200:
            return
        try:
            message = response.json().get("msg") or ""
        except ValueError:
            message = ""
        if response.status_code == 401:
            message = "Zulip rejected the bot email or API key."
        log.warning("Zulip answered HTTP %s: %s", response.status_code, response.text[:300].replace("\n", " "))
        raise ZulipError(message or f"Zulip answered HTTP {response.status_code}.")

    def remember(self, error: str | None) -> None:
        self.last = {"at": time.time(), "error": error}
        self.db.set_setting("zulip_last", self.last)

    async def deliver(self, content: str) -> None:
        try:
            await self.send(content)
        except ZulipError as exc:
            self.remember(str(exc))
            log.warning("Zulip message not sent: %s", exc)
        else:
            self.remember(None)

    def notify(self, changes: list[dict], cycle: int) -> None:
        """Called after each sweep with the models whose health changed."""
        if not self.active:
            return
        changes = [c for c in changes if c["model"] is None or self.wanted(c["model"])]
        if not changes:
            return
        gateway = [c for c in changes if c["model"] is None]
        models = [c for c in changes if c["model"] is not None]
        parts = [c["text"] for c in gateway]
        if models:
            parts.append(change_message(models, cycle))
        # Sent in the background, so a slow Zulip never holds up a sweep.
        task = asyncio.create_task(self.deliver("\n\n".join(parts)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
