"""Decides which models are tested."""

import re

NON_TEXT = re.compile(
    r"whisper|tts|speech|audio|embed|rerank|flux|stable-diffusion|sdxl|"
    r"(^|[/_-])(bge|e5|gte)-",
    re.I,
)


def automatic_skip(model_id: str, exclude: list[str]) -> str | None:
    """The reason to skip a model nobody has made a choice about, or None to test it."""
    if any(re.search(pattern, model_id, re.I) for pattern in exclude):
        return "Excluded by EXCLUDE_MODELS pattern"
    if NON_TEXT.search(model_id):
        return "Model name suggests audio/image/other non-text use (heuristic)"
    if re.fullmatch(r"[a-z]+", model_id, re.I):
        return "Model name is a generic alias without version"
    return None


def skip_reason(model_id: str, exclude: list[str], choices: dict[str, bool]) -> str | None:
    """A choice made on the admin page wins over the automatic rules."""
    if model_id in choices:
        return None if choices[model_id] else "Not selected for testing"
    return automatic_skip(model_id, exclude)
