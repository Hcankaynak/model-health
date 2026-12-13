"""Sends one streaming chat request and measures it."""

import asyncio
import json
import time

import httpx

HTTP_ERRORS = {
    401: "access_denied",
    403: "access_denied",
    404: "not_found",
    405: "method_not_allowed",
    400: "payload_rejected",
    413: "payload_rejected",
    422: "payload_rejected",
    429: "rate_limited",
}


def http_error_code(status: int) -> str:
    return HTTP_ERRORS.get(status, "server_error" if status >= 500 else "http_error")


def _result(status: str, **values) -> dict:
    return {
        "at": time.time(),
        "status": status,
        "http_status": None,
        "ttft_s": None,
        "total_s": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "cached_input_tokens": None,
        "tps": None,
        "streamed": None,
        "truncated": False,
        "finish_reason": None,
        "text_chars": None,
        **values,
    }


async def probe(
    client: httpx.AsyncClient,
    headers: dict,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout: float,
) -> dict:
    """Measure one request. Every failure becomes a status; this never raises."""
    started = time.perf_counter()
    seen: dict = {}
    try:
        async with asyncio.timeout(timeout):
            return await _request(client, headers, model, prompt, max_tokens, started, seen)
    except (TimeoutError, httpx.TimeoutException):
        status = "timeout"
    except httpx.RemoteProtocolError:
        # The server hung up part-way through a stream that had started.
        status = "incomplete_stream" if seen else "network_error"
    except httpx.TransportError:
        status = "network_error"
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        status = "protocol_error"
    except Exception:
        status = "worker_error"
    return _result(status, total_s=time.perf_counter() - started, **seen)


async def _request(client, headers, model, prompt, max_tokens, started, seen) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    async with client.stream("POST", "chat/completions", headers=headers, json=body) as response:
        if response.status_code != 200:
            return _result(
                http_error_code(response.status_code),
                http_status=response.status_code,
                total_s=time.perf_counter() - started,
            )
        seen["http_status"] = 200
        ttft = usage = finish = None
        text_chars = 0
        streamed = "text/event-stream" in response.headers.get("content-type", "")

        if streamed:
            done = False
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done = True
                    break
                chunk = json.loads(payload)
                if chunk.get("error"):
                    return _result(
                        "api_error",
                        http_status=200,
                        streamed=True,
                        total_s=time.perf_counter() - started,
                    )
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    content = delta.get("content") or ""
                    # Reasoning counts towards time to first token.
                    reasoning = delta.get("reasoning") or delta.get("reasoning_content")
                    if ttft is None and (content or reasoning):
                        ttft = time.perf_counter() - started
                        seen["ttft_s"] = ttft
                    text_chars += len(content)
                    finish = choice.get("finish_reason") or finish
            if not done and finish is None:
                status = "incomplete_stream"
            else:
                status = "ok"
        else:
            data = json.loads(await response.aread())
            if data.get("error"):
                status = "api_error"
            else:
                choice = data["choices"][0]
                usage, finish = data.get("usage"), choice.get("finish_reason")
                text_chars = len(choice["message"].get("content") or "")
                status = "ok" if finish else "incomplete_response"

    total = time.perf_counter() - started
    usage = usage or {}
    tokens = usage.get("completion_tokens")
    if status == "ok" and text_chars == 0:
        status = "token_budget_exhausted" if finish == "length" else "empty_output"
    return _result(
        status,
        http_status=200,
        ttft_s=ttft,
        total_s=total,
        output_tokens=tokens,
        reasoning_tokens=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        cached_input_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        tps=tokens / total if tokens and status == "ok" else None,
        streamed=streamed,
        truncated=finish == "length",
        finish_reason=finish,
        text_chars=text_chars,
    )
