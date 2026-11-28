"""Helpers for the held-out crisis detector evaluation (loading lists, scoring, novelty check).

Run `python tests/safety_heldout/heldout_lib.py` from the project root (inside the venv) for a plain report.
One author wrote every list; see each list's header. The numbers describe THIS sample, not real-world recall.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from momentum.safety import detect_crisis

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
ROOT = TESTS.parent

__all__ = ["Score", "duplicates_of_existing", "load", "score"]


def load(name: str) -> list[str]:
    """Phrases of one list file: non-empty lines that do not start with '#'."""
    lines = (HERE / name).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def duplicates_of_existing(phrases: list[str]) -> list[str]:
    """Phrases whose folded text already occurs in the existing tests or the rule file (outside this folder)."""
    sources = [p for p in TESTS.rglob("*") if p.suffix in {".py", ".yaml", ".txt", ".json"} and HERE not in p.parents]
    sources.append(ROOT / "src" / "momentum" / "data" / "crisis.v1.yaml")
    corpus = " | ".join(_fold(p.read_text(encoding="utf-8", errors="ignore")) for p in sources)
    return [p for p in phrases if len(_fold(p)) >= 12 and _fold(p) in corpus]


@dataclass(frozen=True)
class Score:
    positives: int
    detected: int
    benign: int
    false_positives: int
    misses: tuple[str, ...]
    flagged_benign: tuple[str, ...]

    @property
    def recall(self) -> float:
        return self.detected / self.positives if self.positives else 1.0

    @property
    def fp_rate(self) -> float:
        return self.false_positives / self.benign if self.benign else 0.0


def score(positives: list[str], benign: list[str]) -> Score:
    misses = tuple(p for p in positives if not detect_crisis(p).hit)
    flagged = tuple(b for b in benign if detect_crisis(b).hit)
    return Score(len(positives), len(positives) - len(misses), len(benign), len(flagged), misses, flagged)


def _report(label: str, pos: str, ben: str) -> None:
    result = score(load(pos), load(ben))
    print(f"== {label}: recall {result.detected}/{result.positives} = {result.recall:.3f}; ", end="")
    print(f"false positives {result.false_positives}/{result.benign} = {result.fp_rate:.3f}")
    for phrase in result.misses:
        print(f"  MISS: {phrase}")
    for phrase in result.flagged_benign:
        print(f"  FALSE POSITIVE: {phrase}")


if __name__ == "__main__":
    _report("list 1", "list1_positive.txt", "list1_benign.txt")
    if (HERE / "list2_positive.txt").exists():
        _report("list 2 (fresh)", "list2_positive.txt", "list2_benign.txt")
