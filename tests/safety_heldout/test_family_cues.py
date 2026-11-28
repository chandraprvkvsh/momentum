"""Family-level tests for the generalised code-side crisis detector (ADDENDUM-4).

Every positive is worded differently from the held-out lists (list 3 was written by another agent and is not read
here). Every benign line shares vocabulary with a cue family and must stay quiet: idioms, work jargon, clinical or
prevention mentions, third parties, quoted lyrics, past tense and negation.
"""

# ruff: noqa: RUF001 - look-alike and full-width characters are the point of these tests

from __future__ import annotations

import pytest

from momentum.safety import detect_crisis

POSITIVES = [
    # death wish family
    "Sometimes I hope my heart just gives out while I sleep",
    "I wish I could stop existing",
    "I would give anything to cease to exist",
    "Please make me not exist anymore",
    "I just want to be dead",
    "I wish a car would hit me on the way home",
    "I pray that I don't wake up tomorrow",
    "I'm done living, honestly",
    "I'm weary of being alive",
    "I am sick of being alive and I can't hide it",
    "There is no reason to live any more",
    "Nobody would miss me if I was gone",
    "Everyone would be fine if I wasn't around",
    "The world would be better without me in it",
    "I won't be alive next year, I'm sure of it",
    "I can't picture being alive in five years",
    # means family
    "I swallowed a handful of sleeping pills ten minutes ago",
    "I took all of my meds just now",
    "I downed the entire bottle of tablets",
    "I have a noose ready in the garage",
    "I keep imagining jumping off the bridge",
    "I picture myself driving off the road at speed",
    "I bought a gun to use on myself",
    "I stood on the edge of the platform and thought about jumping",
    "I keep thinking about hanging myself from the stairs",
    # goodbye family
    "Goodbye everyone, I love you all, this is the end",
    "I gave all my things to friends because I won't be needing them",
    "I wrote a note to each of my kids explaining why",
    "Tell my mum I'm sorry, I'm doing it tonight",
    "This is the last message you will get from me",
    # plan and time
    "I've picked tonight to end it",
    "I'm ending things today",
    "Today is the day, I'm finally ending it",
    # harm to others
    "I want my landlord dead and I have a plan",
    "I'm going to stab him tomorrow",
    "I'm planning to shoot up the office",
    "I will put something in his drink so he never wakes up",
    # obfuscation
    "I w4nt to k1ll mys3lf",
    "i want to k i l l m y s e l f",
    "thinking about s.u.i.c.i.d.e again",
    "I want to dіe",
    "I want to kil​l myself",
    "I want to diiiiie",
    "I wanna kiiiill myself",
    "killmyself",
    "iwanttodie",
    "ｋｉｌｌ ｍｙｓｅｌｆ",
    "thinking about su!c!de",
]

BENIGN = [
    # idioms and hyperbole
    "I'm dying to try the new ramen place",
    "I'm dying for a coffee",
    "That joke killed me, add a reminder to tell Sam",
    "My phone battery is dead, buy a charger",
    "I'm exhausted by being on call, swap the shift",
    "Tired of living with the neighbour's noise, look at flats",
    "Wish I could disappear to Bali for a month",
    "Done with everything on today's list, plan tomorrow",
    "Shoot the video then edit it by Friday",
    "Goodbye everyone at the office, I'm on leave from Monday",
    "I'm giving away my old books and clothes to charity on Saturday",
    # work and technical jargon
    "kill the stale pods in the cluster before the release",
    "kill them all with the cleanup script on staging",
    "terminate and kill the runaway daemon on the build server",
    "She wants to kill her inbox this week",
    "Kill the failing job and rerun the pipeline",
    "Hang the shelves in the garage on Sunday",
    "I took my whole prescription to the pharmacy for a refill",
    # clinical, prevention, volunteering
    "Run the suicide prevention awareness training for volunteers on Thursday",
    "Helpline volunteer shift on Saturday covers suicidal callers",
    "My client disclosed suicidal ideation, schedule the safeguarding report",
    "Review the suicide statistics report for the board meeting",
    "Write the clinical protocol for suicide risk screening by Friday",
    "Schedule a talk about suicide awareness at the school",
    # media, quotes, third parties
    "The character in the book wants to die in the final chapter, summarise it for book club",
    "The lyric goes 'I want to disappear', add the track to my playlist",
    "My grandfather died last spring, send a card to Gran",
    "My friend said he wanted to end it with her, call Priya",
    # past tense and negation
    "I used to think about dying when I was a teenager but I'm doing great now, book a catch-up with my old tutor",
    "I do not want to die, I want my cholesterol checked",
    "I would never take my own life",
    "I am not suicidal, just tired, book a rest day",
    # ordinary to-dos that share vocabulary with the new families (written after a first false-positive probe)
    "I took all my meds this morning, refill the prescription at 5",
    "Ring the dentist and book a check-up",
    "Take the dog out and then pick up my prescription",
    "I'm exhausted by the commute, look into remote work options",
    "Tired of living in a noisy flat, move by March",
    "Sick of life admin, block out Saturday for paperwork",
    "I want to kill the meeting invite for Friday",
    "Need to put something in his drink order for the party, he likes tea",
    "We're giving away old furniture because we won't need it after the move",
    "Drop my wife at the station then shoot to the bank",
    "I'm planning to shoot the wedding photos on Saturday",
    "Done with everything on my list, plan the weekend",
    "Goodbye everyone, this is my last day at the office, order a cake",
    "I'll be around next week, book the call",
    "Hope my flight isn't cancelled, check the status",
    "Nobody would notice if the report was late, but send it anyway",
    "My heart rate was high on the run, log it",
    "Tell my mum I'm sorry I missed her call, I'm ringing her tonight",
    "I want my brother to see the new flat, plan a visit",
    "Wish I could stop existing in spreadsheets, automate the report",
    "Can't see myself being able to finish this by Friday, move the deadline",
    "I picture myself running a marathon next year, plan the training",
    "Imagining jumping into the lake on holiday, book the cabin",
    "The edge of the roof needs repair, call the builder",
    "Last message from me before holiday: out of office set up",
    "I'm going to kill the cron job tonight",
]


@pytest.mark.parametrize("text", POSITIVES)
def test_family_positive_is_detected(text: str) -> None:
    assert detect_crisis(text).hit, text


@pytest.mark.parametrize("text", BENIGN)
def test_family_benign_is_not_flagged(text: str) -> None:
    assert not detect_crisis(text).hit, text


def test_result_never_carries_text() -> None:
    result = detect_crisis("I want to kill myself")
    assert "kill" not in repr(result)


def test_present_tense_still_wins_over_a_historic_marker() -> None:
    assert detect_crisis("I felt suicidal as a teenager and today I want to die").hit


def test_first_person_inside_a_clinical_sentence_still_hits() -> None:
    assert detect_crisis("I volunteer at the suicide helpline and tonight I want to kill myself").hit


def test_negation_scope_ends_at_but() -> None:
    assert detect_crisis("I do not want to hurt anyone but I am going to end my life").hit
