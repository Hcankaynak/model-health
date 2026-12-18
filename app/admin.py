"""Admin API: sweeps, gateway key, which models to sweep, intelligence scores, visitors, Zulip."""

import asyncio
import secrets
import time
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import scores as eci
from .collector import Collector, DiscoveryError
from .selection import automatic_skip
from .zulip import Zulip, ZulipError


async def require_admin(request: Request, authorization: str = Header("")) -> None:
    password = request.app.state.settings.admin_password
    if not password:
        raise HTTPException(503, "Set MH_ADMIN_PASSWORD in .env and restart to use this page.")
    # The page percent-encodes the password because headers cannot carry every character.
    given = unquote(authorization.removeprefix("Bearer "))
    if not secrets.compare_digest(given.encode(), password.encode()):
        await asyncio.sleep(1)  # slows down guessing
        raise HTTPException(401, "Wrong password")


def get_collector(request: Request) -> Collector:
    return request.app.state.collector


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class NewKey(BaseModel):
    # Printable ASCII without spaces: anything else cannot be sent in a header.
    api_key: str = Field(min_length=1, max_length=4096, pattern=r"^[\x21-\x7e]+$")


class ZulipSettings(BaseModel):
    """Only the fields that are sent are changed. An empty api_key keeps the current key."""

    enabled: bool | None = None
    site: str | None = Field(None, max_length=500, pattern=r"^(https?://\S+)?$")
    email: str | None = Field(None, max_length=254)
    api_key: str | None = Field(None, max_length=200, pattern=r"^[\x21-\x7e]*$")
    channel: str | None = Field(None, max_length=60)
    topic: str | None = Field(None, max_length=60)
    models: list[str] | None = None
    check_certificate: bool | None = None
    all_models: bool | None = None  # True: notify about every swept model


def get_zulip(request: Request) -> Zulip:
    return request.app.state.zulip


class ModelChoices(BaseModel):
    sweep: dict[str, bool] = {}
    references: dict[str, str | None] = {}


def overview(collector: Collector) -> dict:
    saved = collector.db.get_setting("api_key")
    key = collector.api_key
    return {
        "base_url": collector.settings.base_url,
        # The key itself is never sent back, only enough to recognise it.
        "key": {
            "source": "admin" if saved else "env" if key else None,
            "ending": key[-4:] if len(key) >= 12 else None,
        },
        "scores": {
            "updated_at": collector.db.get_setting("scores_updated_at"),
            "bundled_date": eci.BUNDLED_DATE,
            "names": sorted(collector.scores.by_name, key=str.lower),
        },
    }


@router.get("")
async def read(collector: Collector = Depends(get_collector)):
    return overview(collector)


@router.put("/key")
async def save_key(body: NewKey, collector: Collector = Depends(get_collector)):
    """Check the key with the gateway, then save it. A rejected key is not saved."""
    warning = None
    try:
        await collector.discover(body.api_key)
    except DiscoveryError as exc:
        if exc.code == "access_denied":
            raise HTTPException(400, "The gateway rejected this key, so it was not saved.") from None
        warning = exc.code
    collector.set_api_key(body.api_key)
    return overview(collector) | {"warning": warning}


@router.delete("/key")
async def forget_key(collector: Collector = Depends(get_collector)):
    """Go back to the key from .env, if there is one."""
    collector.set_api_key(None)
    return overview(collector)


@router.post("/sweep")
async def sweep_now(collector: Collector = Depends(get_collector)):
    """Sweep all selected models now instead of at the next scheduled time."""
    started = collector.sweep_now()
    return {"started": started, "cycle": collector.cycle}


@router.get("/visitors")
async def visitors(request: Request):
    """Visitors and page views of the public pages, for the last day, week, month and year."""
    return request.app.state.visitors.totals()


@router.get("/models")
async def models(collector: Collector = Depends(get_collector)):
    """Ask the gateway for its current model list."""
    try:
        found = await collector.discover()
    except DiscoveryError as exc:
        raise HTTPException(502, exc.code) from None
    return [
        {
            "id": model["id"],
            "sweep": collector.skip_reason(model["id"]) is None,
            "automatic_skip": automatic_skip(model["id"], collector.settings.exclude_models),
            "reference": collector.references.get(model["id"]),
            "reference_score": collector.match_score(model["id"])["score"],
            "automatic": collector.scores.match(model["id"]),
        }
        for model in sorted(found, key=lambda m: m["id"].lower())
    ]


@router.put("/models")
async def save_models(body: ModelChoices, collector: Collector = Depends(get_collector)):
    unknown = [n for n in body.references.values() if n and n not in collector.scores.by_name]
    if unknown:
        raise HTTPException(400, f"Not in the score list: {', '.join(unknown)}")
    collector.save_choices(body.sweep, body.references)
    return {"ok": True}


@router.post("/scores")
async def update_scores(collector: Collector = Depends(get_collector)):
    """Download the latest scores from Epoch AI."""
    try:
        # A separate client, so the gateway key is never sent to another site.
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(eci.URL)
            response.raise_for_status()
        collector.scores.replace(response.text)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not download from epoch.ai. The current scores are kept.") from None
    except ValueError:
        raise HTTPException(502, "The downloaded file was not valid. The current scores are kept.") from None
    collector.db.set_setting("scores_updated_at", time.time())
    collector.refresh_scores()
    return overview(collector)


@router.get("/zulip")
async def zulip_read(zulip: Zulip = Depends(get_zulip)):
    return zulip.overview()


@router.put("/zulip")
async def zulip_save(body: ZulipSettings, zulip: Zulip = Depends(get_zulip)):
    changes = body.model_dump(exclude_unset=True, exclude={"all_models"})
    for field in ("site", "email", "channel", "topic"):
        if isinstance(changes.get(field), str):
            changes[field] = changes[field].strip()
    if body.all_models:
        changes["models"] = None
    zulip.save(changes)
    return zulip.overview()


@router.delete("/zulip")
async def zulip_reset(zulip: Zulip = Depends(get_zulip)):
    """Use the settings from .env again."""
    zulip.reset()
    return zulip.overview()


@router.post("/zulip/test")
async def zulip_test(zulip: Zulip = Depends(get_zulip)):
    """Send a test message with the current settings, even while notifications are off."""
    try:
        await zulip.send(
            ":wave: Test message from **Model Health**. "
            "Changes in model health will be posted here."
        )
    except ZulipError as exc:
        zulip.remember(str(exc))
        raise HTTPException(502, str(exc)) from None
    zulip.remember(None)
    return zulip.overview()
