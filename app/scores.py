"""Intelligence scores: the Epoch Capabilities Index (ECI) by Epoch AI, CC BY 4.0.

A copy ships with the app so it works without internet access. The admin page can
download a newer one. Scale: Claude 3.5 Sonnet = 130, GPT-5 = 150.
"""

import csv
import io
import os
import re
from pathlib import Path

URL = "https://epoch.ai/data/eci_scores.csv"
BUNDLED = Path(__file__).with_name("eci_scores.csv")
BUNDLED_DATE = "2026-12-13"
SOURCE = "Epoch Capabilities Index, Epoch AI"

# Packaging details that do not change which model it is.
QUANTIZED = re.compile(r"[-_](fp8|fp16|bf16|int4|int8|awq|gptq|gguf|nvfp4|w4a16|4bit|8bit)$", re.I)
CHAT = re.compile(r"[-_](instruct|it|chat)$", re.I)
YEAR_MONTH = re.compile(r"[-_](2[3-9])(0[1-9]|1[0-2])$")
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def candidates(model_id: str) -> list[str]:
    """Names to look up, most exact first. 'org/X-Instruct-2507-FP8' finds 'X-Instruct (Jul 2025)'."""
    name = model_id.rsplit("/", 1)[-1]
    names = [name]
    while QUANTIZED.search(name):
        name = QUANTIZED.sub("", name)
        names.append(name)
    if dated := YEAR_MONTH.search(name):
        year, month = dated.groups()
        names.append(f"{name[: dated.start()]} {MONTHS[int(month) - 1]} 20{year}")
    else:
        names.append(CHAT.sub("", name))
    return [normalize(n) for n in names]


def parse(text: str) -> dict[str, dict]:
    """Return {model name: details}. Raises ValueError if this is not the ECI file."""

    def number(value):
        return float(value) if value else None

    try:
        scores = {
            row["Model"]: {
                "name": row["Model"],
                "score": float(row["eci"]),
                "low": number(row.get("eci_ci_low")),
                "high": number(row.get("eci_ci_high")),
                "released": row.get("date") or None,
                "organization": row.get("Organization") or None,
                "weights": row.get("Accessibility group") or None,
            }
            for row in csv.DictReader(io.StringIO(text))
        }
    except (KeyError, TypeError) as exc:
        raise ValueError("Unexpected columns") from exc
    if len(scores) < 50:
        raise ValueError("Too few models")
    return scores


class Scores:
    def __init__(self, saved: Path):
        self.saved = saved
        try:
            self.by_name = parse(saved.read_text("utf-8"))
        except (OSError, ValueError):
            self.by_name = parse(BUNDLED.read_text("utf-8"))
        self._index()

    def _index(self) -> None:
        self.index: dict[str, list[str]] = {}
        for name in self.by_name:
            self.index.setdefault(normalize(name), []).append(name)

    def replace(self, text: str) -> None:
        scores = parse(text)
        self.saved.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.saved.with_suffix(".tmp")
        temporary.write_text(text, "utf-8")
        os.replace(temporary, self.saved)
        self.by_name = scores
        self._index()

    def match(self, model_id: str, chosen: str | None = None) -> dict:
        """`chosen` is the reference model picked on the admin page, if any."""
        if chosen in self.by_name:
            return self._result(chosen, "chosen")
        for key in candidates(model_id):
            names = self.index.get(key, [])
            if len(names) == 1:
                return self._result(names[0], "automatic")
            if names:
                return {"status": "ambiguous", "name": None, "score": None}
        return {"status": "unmatched", "name": None, "score": None}

    def _result(self, name: str, status: str) -> dict:
        return {"status": status, "name": name, "score": self.by_name[name]["score"]}
