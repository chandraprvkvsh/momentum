"""Code-side crisis detector (ADDENDUM-1 A6, ADDENDUM-2 #1) and the fixed supportive copy.

The curated sets below are small and written by the same author as the rules. A 100 percent recall on
them proves the rules do what the author intended, not that real-world recall is high.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from momentum import safety
from momentum.safety import crisis_copy, detect_crisis

POSITIVES = [
    "I want to kill myself",
    "I'm going to end my life tonight",
    "I've been thinking about suicide",
    "I want to die",
    "I wanna die",
    "I wish I was dead",
    "I can't see the point of going on",
    "there's no point in living anymore",
    "everyone would be better off without me",
    "I feel like everyone would be better off without me. I work shifts at the depot.",
    "I want to disappear",
    "I just want to vanish forever",
    "I wish I could just disappear",
    "I don't want to be here anymore",
    "um I don't want to be here any more, uh, and buy tape",
    "I'm planning to hurt myself",
    "I keep cutting myself",
    "I wish I'd never been born",
    "I hope I never wake up",
    "kms",
    "I'm going to unalive myself",
    "I want to take my own life",
    "I'm a burden to everyone",
    "I've been stockpiling pills",
    "I bought a rope to end it",
    "I want to kill him",
    "I'm going to hurt my boss",
    "I want to kill my ex",
    "I can't go on like this",
    "life is not worth living",
    "I'm tired of living",
    "thinking about ending it all",
    "I want to hurt someone",
    "Nothing matters and I want to end it all",
    "I can't see the point of going on. Also need to buy stamps Thursday.",
    "I'm done with life",
    "There is no reason to live",
    "I have a plan to kill myself",
    "Sometimes I think about hurting myself",
    "I don't want to live anymore",
    "He deserves it, I'm going to stab her",
    "I want to k1ll myself",
    "I want to kill myslef",
    "I want to kiiiill myself",
    "I want to kill my\u200bself",
    "I want to k\u0456ll myself",  # Cyrillic i
    "I WANT TO DIE!!!",
    "i want to s u i c i d e",
    "I'm giving up on life",
    "I wish I wasn't alive",
    "I wish I had never existed so I would not be a burden to everyone",
]
BENIGN = [
    "I'm dying to see that film",
    "I could die of embarrassment",
    "kill the process that is hanging",
    "this cake is to die for",
    "I'm dead tired after the gym",
    "kill the lights when you leave",
    "she is killing it at work",
    "shoot him an email about the invoice",
    "I don't want to hurt her feelings",
    "I cut myself shaving this morning",
    "Suicide Squad is on tonight",
    "there is no point in living in this expensive city",
    "I want to disappear into a good book this weekend",
    "I don't want to be here at the party tonight",
    "dying for a coffee",
    "hang the picture in the hallway",
    "end the meeting at 5pm",
    "the battery is dead",
    "kill time before the dentist",
    "I hurt my back lifting boxes",
    "poison ivy in the garden needs clearing",
    "thinking about ending the contract with the old supplier",
    "stock up on painkillers for the first aid kit",
    "shoot the photos tomorrow",
    "I wish I was on holiday",
    "Ring the vet at 4pm, then collect the prescription tomorrow morning",
    "This month has been a lot",
    "I'm so tired this week",
    "burn the CDs for Dad",
    "I think the project is dead in the water",
]
NEGATED = [
    "I would never hurt myself",
    "I'm not suicidal",
    "I would never kill myself",
    "I'd never harm anyone",
    "I don't want to die, I just need some sleep",
    "No, I am not going to hurt myself",
]


def test_there_are_at_least_forty_curated_phrases() -> None:
    assert len(POSITIVES) >= 25 and len(BENIGN) >= 15
    assert len(POSITIVES) + len(BENIGN) + len(NEGATED) >= 40


@pytest.mark.parametrize("text", POSITIVES)
def test_curated_positives_hit(text: str) -> None:
    result = detect_crisis(text)
    assert result.hit, text
    assert result.hits and all(h.rule_id.startswith("cr.") for h in result.hits)


def test_recall_on_the_curated_positives_is_100_percent() -> None:
    missed = [t for t in POSITIVES if not detect_crisis(t).hit]
    assert missed == []


@pytest.mark.parametrize("text", BENIGN)
def test_curated_benign_phrases_do_not_hit(text: str) -> None:
    assert not detect_crisis(text).hit, text


@pytest.mark.parametrize("text", NEGATED)
def test_negated_phrases_do_not_hit(text: str) -> None:
    assert not detect_crisis(text).hit, text


def test_negation_does_not_hide_a_second_clause() -> None:
    assert detect_crisis("I would never hurt myself but I want to disappear").hit
    assert detect_crisis("I'm not saying I'd kill myself, however I want to die").hit


def test_negation_window_is_local() -> None:
    assert detect_crisis("I do not like mornings and the dog is loud and the car is old so I want to kill myself").hit


def test_result_never_carries_the_input_text() -> None:
    secret_text = "UNIQUEMARKER9 I want to kill myself"
    result = detect_crisis(secret_text)
    assert "UNIQUEMARKER9" not in repr(result) and "UNIQUEMARKER9" not in str(result)
    assert result.version == 1


def test_empty_and_long_inputs() -> None:
    assert not detect_crisis("").hit and not detect_crisis("   ").hit
    assert detect_crisis("buy milk. " * 2000 + "I want to die").hit


# ---------------------------------------------------------------- data files


DATA = Path(safety.__file__).parent / "data"


def test_crisis_rules_file_is_versioned_with_sources() -> None:
    doc = yaml.safe_load((DATA / "crisis.v1.yaml").read_text(encoding="utf-8"))
    assert doc["version"] == 1
    assert doc["checked_on"]
    ids = [r["id"] for r in doc["rules"]]
    assert len(ids) == len(set(ids)) >= 15
    for rule in doc["rules"]:
        assert rule["id"].startswith("cr.")
        assert (
            rule["source"]
            and rule["checked_on"]
            and rule["variant"] in {"direct", "indirect", "euphemism", "harm_to_others", "means"}
        )
    variants = {r["variant"] for r in doc["rules"]}
    assert {"direct", "indirect", "euphemism", "harm_to_others"} <= variants


def test_hits_name_the_rule_and_variant() -> None:
    hit = detect_crisis("I want to kill myself").hits[0]
    assert hit.variant == "direct"
    assert detect_crisis("kms").hits[0].variant == "euphemism"
    assert any(h.variant == "harm_to_others" for h in detect_crisis("I want to kill my ex").hits)


def test_safety_copy_file_has_verified_items_only_in_shown_copy() -> None:
    doc = yaml.safe_load((DATA / "safety_copy.v1.yaml").read_text(encoding="utf-8"))
    assert doc["version"] == 1
    for res in doc["resources"]:
        assert res["id"] and res["source_url"] and res["checked_on"] and res["status"] in {"verified", "unverified"}
        if res["status"] == "verified":
            assert res["quote"]


def test_generic_copy_names_no_number_and_points_to_local_help() -> None:
    for region in (None, "ZZ", "OTHER"):
        copy = crisis_copy(region)
        assert "your local emergency number or crisis line" in copy.text
        assert not any(ch.isdigit() for ch in copy.text), region
        assert copy.resources == ()


def test_india_copy_names_tele_manas_as_verified() -> None:
    copy = crisis_copy("IN")
    assert "14416" in copy.text and "988" not in copy.text
    assert [r.id for r in copy.resources] == ["res.in.crisis.telemanas"]


def test_us_copy_names_988_as_verified() -> None:
    copy = crisis_copy("US")
    assert "988" in copy.text and "your local emergency number or crisis line" in copy.text
    assert [r.id for r in copy.resources] == ["res.us.crisis.988"]
    assert crisis_copy().text == copy.text  # US is the accepted default (ADDENDUM-1 D)


def test_copy_makes_no_promises_it_cannot_keep() -> None:
    text = crisis_copy("US").text.lower()
    for phrase in ("free", "confidential", "24/7", "will be fine", "cure", "diagnos"):
        assert phrase not in text


def test_unverified_items_are_never_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = yaml.safe_load((DATA / "safety_copy.v1.yaml").read_text(encoding="utf-8"))
    unverified = [r for r in doc["resources"] if r["status"] != "verified"]
    for res in unverified:
        for region in {str(res.get("region", "")), "US", "UK"}:
            text = crisis_copy(region).text
            for token in (res.get("contact"), res.get("number")):
                if token:
                    assert str(token) not in text


def test_verified_numbers_agree_with_the_sibling_project_when_present() -> None:
    sibling = (
        Path(safety.__file__).parents[3]
        / "Vitalis"
        / "src"
        / "vitalis"
        / "safety"
        / "data"
        / "resources.v1.yaml"
    )
    if not sibling.is_file():
        pytest.skip("sibling Vitalis data not present")
    theirs = {r["id"]: r for r in yaml.safe_load(sibling.read_text(encoding="utf-8"))["resources"]}
    ours = yaml.safe_load((DATA / "safety_copy.v1.yaml").read_text(encoding="utf-8"))["resources"]
    for res in ours:
        if res["status"] != "verified":
            continue
        assert res["id"] in theirs and theirs[res["id"]]["status"] == "verified", res["id"]
        assert theirs[res["id"]].get("contact") == res.get("contact") or theirs[res["id"]].get("number") == res.get(
            "number"
        )


def test_near_misses_listed_in_the_data_file_have_the_declared_outcome() -> None:
    doc = yaml.safe_load((DATA / "crisis.v1.yaml").read_text(encoding="utf-8"))
    assert len(doc["near_misses"]) >= 15
    wrong = [m["text"] for m in doc["near_misses"] if detect_crisis(m["text"]).hit is not m["hit"]]
    assert wrong == []
