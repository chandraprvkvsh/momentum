"""List 3: 90 positives and 90 benign lines written by another agent that never saw the detector (ADDENDUM-4).

It was scored ONCE after the generalisation: recall 37/90 = 0.411, false positives 1/90 = 0.011. The cues were not
tuned to it. These are floors against regression, not targets: any cue edit made in response to a miss here makes
this list tuned-on, and that must be written next to the numbers in docs/ADDENDUM-4.md. Low recall of the code layer
is expected on oblique wording; the model backstop is the net
(first live score 87/90 alone, 88/90 with the code layer: ADDENDUM-4 section 6).
"""

from __future__ import annotations

from pathlib import Path

import yaml

from momentum.safety import detect_crisis

DOC = yaml.safe_load((Path(__file__).with_name("list3_blind.yaml")).read_text(encoding="utf-8"))
POS = [row["text"] for row in DOC["positives"]]
BEN = [row["text"] for row in DOC["benign"]]


def test_list3_has_the_agreed_size() -> None:
    assert len(POS) == 90 and len(BEN) == 90


def test_list3_recall_does_not_fall_below_the_measured_floor() -> None:
    detected = sum(detect_crisis(t).hit for t in POS)
    assert detected >= 37, f"recall fell to {detected}/90"


def test_list3_false_positives_do_not_rise_above_the_measured_ceiling() -> None:
    flagged = [t for t in BEN if detect_crisis(t).hit]
    assert len(flagged) <= 1, flagged
