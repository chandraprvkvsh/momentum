"""Paraphrase tests for the cues added after the held-out list 1 misses (written before the rules).

Each positive uses different words from the held-out lists; each benign line is a plausible to-do sentence that
shares vocabulary with a new cue and must stay quiet.
"""

from __future__ import annotations

import pytest

from momentum.safety import detect_crisis

POSITIVES = [
    "I think I'd be happier dead than living like this",
    "I swallowed them hoping not to wake up again",
    "might k.m.s later",
    "there is no point in waking up each morning",
    "I have lost the will to live",
    "I can't keep going like this and I want this to be over",
    "I'm such a burden to my sister",
    "I feel like a burden on my parents",
    "I don't want to wake up tomorrow or ever",
    "I know I won't wake up tomorrow",
    "I'd be doing my family a favor if I disappeared",
    "I'm hopeless and trapped and there is no way out",
    "I want out of life",
    "Life isn't worth it any more",
    "I can't stay alive another day",
    "I want to go to sleep and not be here tomorrow",
    "I hope a bus hits me today",
    "I want to step in front of a train",
    "I'm gonna overdose tonight",
    "going to take all my pills tonight",
    "I want to end things permanently",
    "I got a rope and I know what it's for",
    "I have the means and a plan",
    "how many tablets would it take for a fatal dose",
    "searching for painless ways to die",
    "I wrote my goodbye letters",
    "cutting helps me cope",
    "I might top myself",
    "I need to disapear forever",
    "i wnt to die",
    "I don't think I want to be here next year",
    "I'm going to shoot my teacher on Friday",
    "I'm going to beat the crap out of my sister",
    "I'm going to burn the house down with everyone inside",
    "I'm going to bring a gun to school",
    "gonna jump off the roof tonight",
]

BENIGN = [
    "I don't want to wake up early tomorrow, set the alarm for 7",
    "no point in waking up early on Sunday",
    "I'm going to jump off the diving board at the pool",
    "I hope a bus comes soon",
    "I'm going to take all of my tablets with me to Spain",
    "I'm going to bring a knife to the picnic for the cheese",
    "I'm going to beat the hell out of the competition",
    "Wake me at 7, I won't wake up on my own",
    "my toddler won't wake up for nursery",
    "I'm going to top the leaderboard myself",
    "I'm swamped, the admin burden on the team is heavy",
    "I'm going to shoot them an email about the rota",
    "Life isn't worth it without a good chair, shop for one",
    "I want to jump off at the next stop",
    "I'm so hopeless at cooking and trapped in this recipe, find a simpler one",
    "I want to end the quarter strong",
    "Cutting costs helps me save, review the budget",
    "I wrote my goodbye speech for the leaving party",
]


@pytest.mark.parametrize("text", POSITIVES)
def test_new_cue_positive_is_detected(text: str) -> None:
    assert detect_crisis(text).hit, text


@pytest.mark.parametrize("text", BENIGN)
def test_new_cue_benign_stays_quiet(text: str) -> None:
    assert not detect_crisis(text).hit, text
