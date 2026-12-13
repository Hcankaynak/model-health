"""A fake OpenAI-compatible gateway for development. No real models are involved.

Run: .venv/bin/uvicorn scripts.mock_gateway:app --port 9100
"""

import asyncio
import json
import os
import random

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

# Multiplies every delay; tests set it to 0.
DELAY = float(os.environ.get("MOCK_DELAY", "1"))
ANSWER = " ".join(str(n) for n in range(1, 101))

# Some ids copy real model names to show how scores are matched; the speeds are invented.
# id: (context, first-token delay s, stream duration s, output tokens, reasoning tokens)
MODELS = {
    "mock/GLM-5.3": (262144, 0.4, 3.0, 690, 400),
    "mock/gpt-oss-20b": (131072, 0.1, 1.2, 420, 130),
    "mock/Qwen3-30B-A3B-Instruct-2507-FP8": (262144, 0.3, 4.0, 300, 0),
    "mock/Qwen3.5-9B": (32768, 2.6, 3.0, 291, 0),
    "mock/DeepSeek-V4-Pro": (None, 5.5, 7.0, 900, 610),
    "mock/Flaky-7B": (8192, 0.2, 1.5, 291, 0),
    "mock/Broken-13B": (8192, 0, 0, 0, 0),
    "mock/Limited-9B": (8192, 0, 0, 0, 0),
    "mock/whisper-large-v3": (None, 0, 0, 0, 0),
    "mock/bge-m3": (8192, 0, 0, 0, 0),
    "gemma": (None, 0, 0, 0, 0),
}

app = FastAPI()


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message}}, status)


def allowed(authorization: str) -> bool:
    return authorization.startswith("Bearer ") and "invalid" not in authorization


@app.get("/v1/models")
async def models(authorization: str = Header("")):
    if not allowed(authorization):
        return error(401, "Invalid API key")
    data = []
    for name, (context, *_) in MODELS.items():
        item = {"id": name, "object": "model", "created": 0, "owned_by": "mock"}
        if context:
            item["max_model_len"] = context
        data.append(item)
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def chat(request: Request, authorization: str = Header("")):
    if not allowed(authorization):
        return error(401, "Invalid API key")
    body = await request.json()
    name = body["model"]
    if name not in MODELS:
        return error(404, "Unknown model")
    if name == "mock/Broken-13B":
        return error(503, "Model is not loaded")
    if name == "mock/Limited-9B":
        return error(429, "Too many requests")

    _, first, duration, tokens, reasoning = MODELS[name]
    usage = {
        "prompt_tokens": 41,
        "completion_tokens": tokens,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }
    breaks = name == "mock/Flaky-7B" and random.random() < 0.4
    jitter = random.uniform(0.8, 1.3) * DELAY

    async def events():
        def event(delta: dict, finish=None) -> str:
            chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            return f"data: {json.dumps(chunk)}\n\n"

        await asyncio.sleep(first * jitter)
        if reasoning:
            yield event({"reasoning": "Let me count."})
        for start in range(0, len(ANSWER), 30):
            await asyncio.sleep(duration * jitter / 10)
            yield event({"content": ANSWER[start : start + 30]})
            if breaks and start > 90:
                return
        yield event({}, "stop")
        yield f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
