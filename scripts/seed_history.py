"""Fill an empty database with invented history for the fake gateway's models.

Stop the app first, then run: .venv/bin/python -m scripts.seed_history
"""

import random
import sys
import time

from app.config import Settings
from app.db import COLUMNS, Database
from scripts.mock_gateway import ANSWER, MODELS

DAYS = 7
OUTAGE_HOURS_AGO = (5.0, 5.5)  # the whole gateway is down in this period
FAILURES = {
    "mock/Broken-13B": ("server_error", 503),
    "mock/Limited-9B": ("rate_limited", 429),
}


def make_sample(model: str, at: float) -> dict:
    sample = dict.fromkeys(COLUMNS) | {"at": at, "truncated": False}
    if model in FAILURES:
        status, http_status = FAILURES[model]
        return sample | {"status": status, "http_status": http_status, "total_s": 0.05}

    _, first, duration, tokens, reasoning = MODELS[model]
    busy = 1.2 if 9 <= time.localtime(at).tm_hour < 18 else 1  # slower in working hours
    factor = random.uniform(0.8, 1.3) * busy
    total = (first + duration) * factor
    sample |= {"http_status": 200, "streamed": True, "ttft_s": first * factor, "total_s": total}
    if model == "mock/Flaky-7B" and random.random() < 0.4:
        return sample | {"status": "incomplete_stream", "total_s": total / 2}
    return sample | {
        "status": "ok",
        "output_tokens": tokens,
        "reasoning_tokens": reasoning,
        "tps": tokens / total,
        "finish_reason": "stop",
        "text_chars": len(ANSWER),
    }


def main() -> None:
    settings = Settings()
    if "mock" not in settings.db_path.name:
        sys.exit(f"Refusing to write invented data to {settings.db_path}: not a mock database.")
    db = Database(settings.db_path)
    if db.history(0)["sweeps"]:
        sys.exit(f"{settings.db_path} already has history. Move it away first.")
    db.conn.execute("PRAGMA synchronous = OFF")

    models = [name for name, spec in MODELS.items() if spec[3] or name in FAILURES]
    now = time.time()
    count = int(DAYS * 86400 / settings.interval)
    for step in range(count, 0, -1):
        at = now - step * settings.interval
        sweep = db.start_sweep(at)
        if OUTAGE_HOURS_AGO[0] <= (now - at) / 3600 <= OUTAGE_HOURS_AGO[1]:
            db.finish_sweep(sweep, at, "network_or_config_error")
            continue
        for model in models:
            db.add_sample(sweep, model, make_sample(model, at))
        db.finish_sweep(sweep, at + 12, None)
    db.close()
    print(f"Added {count} sweeps for {len(models)} models to {settings.db_path}")


if __name__ == "__main__":
    main()
