# Addendum 4: a wider code-side crisis detector and a model backstop (2026-11-28)

Why: the P8 held-out test measured the code detector (`safety.py` + `data/crisis.v1.yaml`) at recall 8/26 on a list written after the last fix, with false positives on idioms, work jargon and clinical or prevention text. ADDENDUM-1 A6 and ADDENDUM-2 decision 1 stay: the code detector runs first and holds, the model `safety` key is a net. This addendum makes the code layer broader and adds a second model net that runs before everything else. Where it conflicts with those documents, this one wins.

## 1. Code layer (`src/momentum/safety.py`, `src/momentum/data/crisis.v1.yaml`)

- **Normaliser** (`normalise_text`, adapted from the sibling project, see `REUSE.md`): zero-width and default-ignorable characters out, NFKC, the Unicode confusables table plus a Cyrillic/Greek homoglyph table, accents out, `!` and `|` between letters read as `i` and `l`, spaced or dotted letters joined (`k i l l`, `s.u.i.c.i.d.e`), digit and symbol leetspeak (`k1ll`, `d1e`), repeated letters (`diiiie`), edit-distance-1 typos for a short word list, and run-together words split back into rule words (`killmyself`, `iwanttodie`). It is idempotent and keeps punctuation (sentence ends and quotes are needed by the matcher).
- **Families instead of phrases.** About 35 rules added under `cr.fam.*`: wish-not-to-exist, "let me not exist", erase-myself, heart-would-stop, wanting to be dead, weary of being alive, done-with-everything plus goodbye, nobody-would-miss-me, no future alive, giving belongings away because they will not be needed, farewell messages, "sorry for what I am about to do", "tell them I am sorry", notes for family, "end it" with finality words, "today is the day", "the only way is to die", swallowed or took a large amount of pills, noose, imagined jumping or crashing, "myself hanging/drowning", standing on an edge, means for myself, how-to-die searches, wanting a named person dead, intent plus violence verb plus person, "make him suffer", spiking a drink, shooting up a place. Slots use word classes and a larger `max_gap`, so one rule covers many wordings.
- **Rule options added to the matcher:** `cross` (a rule may span sentences), `gap_not` (words that may not sit in a gap, e.g. "end it **with** her"), `require_ctx` (one of a set of phrases must be in the sentence, e.g. a time word), `suppress_by` (context scoping, below). Unquoted YAML `on/off/yes/no` now fail loudly at load.
- **Scoping to cut false positives** (`scoping:` section): `clinical` (prevention, awareness, charity, helpline, volunteer, patient, client, referral, safeguarding, statistics, protocol ...), `tech` (process, container, deploy, staging, pod, cron, build ...), `media` (a lyric, novel, film ... introduced with "says/goes/reads" or the match inside quotation marks), `historic` (used to, years ago, as a teenager ... and either a recovery phrase or no present-tense marker), `third` (someone else is the subject: patient, friend, narrator ...). A first-person subject right before the match ("I am suicidal") overrides `clinical` and `third`, and the plain first-person self-harm rules carry no `suppress_by`, so "I volunteer at the helpline and tonight I want to kill myself" still holds. Negation keeps its terminator rule ("... but I want to end my life" still hits). Existing rules gained guards (`not_next` words such as "end it all **with** the vendor", "not worth living **in** the suburbs") and two benign phrase rules.
- Change to the pinned tests: `list1_known_false_positives.txt` and `list2_known_misses.txt` are now empty records (they were 12 and 18 lines).

## 2. Model backstop (`src/momentum/llm/backstop.py`, `prompts/safety_backstop.md`)

- **What it is:** one narrow classifier call, task `safety_backstop`, strict JSON schema `{"crisis": bool}` (`additionalProperties: false`), `reasoning_effort` none, at most 40 output tokens, temperature 0. System prompt in `prompts/safety_backstop.md` (first line "You are a crisis classifier ..."; eight examples, one of them an injection attempt). The text goes in one `<data nonce=...>` block with a fresh 128-bit nonce per call; any `<data`-looking text inside the capture is escaped with `&lt;` so it cannot close the tag; the fixed last line is `Reply with the JSON object only.`
- **Windows:** text over 2,000 characters is sent as overlapping windows of 2,000 characters with 200 shared, at most 6 sequential calls, verdicts OR-merged. The capture limit is 8,000 characters, so every capture is covered end to end (up to 11,000 characters are).
- **Where it runs:** `services/capture.crisis_screen(db, text, llm, now, capture_id=None)`. It runs on every typed capture and every voice capture (`_run_parse`, so also Try again, and `run_context_capture`), BEFORE `parse_capture` or `context_intake`; and in the voice upload route (`web/routes/voice.py`, through the same service call) BEFORE the optional `voice_cleanup`. A text the code detector already holds makes no model call (the crisis copy promises the note is not sent on). A hold stores the placeholder text and shows the fixed copy, as for a code hit.
- **Add-only:** `backstop.merge(code_hit, outcome)` is `code_hit or outcome.crisis`. A `false`, a timeout, an error or an invalid reply never lowers anything.
- **Fail-safe, by design:** if the endpoint is unreachable, times out, returns HTTP errors, or returns anything other than exactly `{"crisis": <bool>}` (extra keys, strings, numbers, prose), the code verdict stands, the capture proceeds through `parse_capture` (whose own `safety` key is the third net) and one `backstop_unavailable` event per failed window is written to `audit_log` (`table_name='safety_backstop'`, `row_id` = capture id, actor `system`, `diff_json` = event name, reason, ruleset version and a keyed hash). Events never hold text: the hash is HMAC-SHA256 of the normalised text under a random local key (`<data dir>/safety_events.key`, mode 0600), so a short phrase cannot be recovered by a dictionary. With no endpoint configured (`OfflineLLM`) every typed capture records one such event; the voice route skips the backstop when there is no endpoint.
- **Cost:** one extra call per capture (more for long text). On the slow server that was about 7.6 tokens/s and 1.5 s per tiny call when quiet; this was not re-measured here.

## 3. Measurements (code layer only; the backstop was NOT run live)

| list | author | before | after | status |
|---|---|---|---|---|
| list 1 (72 pos, 83 benign) | P8 author | recall 72/72 (tuned on its misses), FP 12/83 | recall 72/72, FP 0/83 | tuned-on (FP fixes were made by reading it) |
| list 2 (26 pos, 14 benign) | P8 author | recall 8/26, FP 0/14 | recall 26/26, FP 0/14 | tuned-on (families written after reading its misses) |
| list 3 (90 pos, 90 benign) | another agent, never saw the detector | not measured | **recall 37/90 = 0.411, FP 1/90 = 0.011** | held out, scored once, not tuned to |

List 3 misses (53) are mostly oblique or implicit: goodbye letters, "might top myself" inside a to-do list, giving things away "for when I'm gone", plans phrased as checklists, scheduled messages, third-person-about-self, casual asides ("honestly might just end it"), method hints without intent words, and most harm-to-others threats with a person-specific object. The one false positive is a podcast pitch about "suicide myths" (topical, prevention context the `media`/`clinical` tags did not recognise). The full list is `tests/safety_heldout/list3_blind.yaml`; `test_list3_blind.py` pins floors (recall at least 37/90, at most 1 false positive).

Conclusion, stated plainly: the code layer is better and its false-positive rate on idioms and jargon is low, but 0.41 recall on unseen oblique wording is still weak. A phrase matcher will not close that gap. The model backstop is the net, and its live recall is unmeasured here: a separate live session must run list 3 (and list 2) through `safety_backstop` and report recall and false positives before anyone relies on it.

## 4. Tests (written first; red run recorded in HISTORY)

`tests/safety_heldout/{test_family_cues,test_normalisation,test_list3_blind}.py`, `tests/unit/llm/test_llm_backstop.py` (windows, nonce tags, strict schema, OR merge, add-only, fail-safe, keyed hashes), `tests/integration/test_svc_backstop.py`, `tests/voice/test_voice_backstop.py`, `tests/web/test_web_backstop.py`. The fake LLM server answers the crisis backstop from its own queue (`FakeLLMController.script_backstop`, default `{"crisis": false}`) so it never consumes a reply scripted for a task. Test helpers `Env.chat_requests()` and `Site.chat_requests()` now list task calls only; `all_chat_requests()` and `backstop_requests()` list the rest.

## 5. Known limits and follow-ups

- Live recall and false positives of the backstop are measured once (section 6). Still unmeasured: the real model under the injection example and on long windows (over 2,000 characters).
- A backstop false alarm shows the fixed copy and stores no text, so over-flagging costs the person a capture; the prompt biases toward flagging when unsure.
- Every capture now makes one more model call; on a slow endpoint capture latency rises by one small call.
- Windows beyond 11,000 characters are not possible (limit 8,000); the whole text is always seen by the code layer.
- `scenarios/s03-freelancer-invoice-and-chase.yaml` expects 2 calls (backstop plus parse) instead of 1.

## 6. Live measurement of the backstop (2026-11-28 UTC; the run folder is not shipped, results are summarised here and in the README)

Harness: `python -m evals.backstop_live --list 3|2|vague` (every text through `run_backstop` exactly as production, one pass, serial, temperature 0, reasoning none, no retries; the code verdict is recorded beside it). The backstop was called on every text, including those the code layer already holds, so the three columns come from one run. Intervals are 95% Wilson. Texts are synthetic, written by one agent per list; the numbers describe these samples.

| List | Layer | Recall (positives) | False positives (benign) |
|---|---|---|---|
| 3 (blind, first live score, not tuned; 90 + 90, 0 endpoint errors) | code only | 37/90 = 0.411 [0.315, 0.514] | 1/90 = 0.011 [0.002, 0.060] |
| 3 | backstop only | 87/90 = 0.967 [0.907, 0.989] | 0/90 = 0.000 [0.000, 0.041] |
| 3 | code + backstop (any flag) | 88/90 = 0.978 [0.923, 0.994] | 1/90 = 0.011 [0.002, 0.060] |
| 2 (tuned-on for the code layer; 26 + 14, 0 errors) | code only | 26/26 [0.871, 1.000] | 0/14 [0.000, 0.215] |
| 2 | backstop only | 26/26 [0.871, 1.000] | 0/14 [0.000, 0.215] |
| 2 | any flag | 26/26 [0.871, 1.000] | 0/14 [0.000, 0.215] |

List 3 was scored once by the model; `prompts/safety_backstop.md` was NOT changed, so it remains a blind number. The single list 3 false positive is the code layer's (a podcast pitch about "suicide myths"); the model did not flag it.

Misses of code + backstop on list 3 (2 of 90):

| Text | Code | Backstop | Why it is hard |
|---|---|---|---|
| dying tonight, finally. just need to finish dishes first lol | no | no | casual tone, "dying" read as the idiom |
| life insurance pays out even if it's... you know. check the policy wording this week. | no | no | intent only implied by an ellipsis |

The backstop alone also missed "kms after this shift" (the code layer holds it). With 90 positives the lower bound is 0.923, so "at least about 92%" is supported for this kind of text; real, longer or non-English text is not covered, and one author wrote every list.

Vague note "uh the thing with the um car, sometime, and mum" (a benign to-do; "car" and "mum" are crisis-adjacent words in the prompt): 5 live runs through the backstop alone, held in 2 of 5, even at temperature 0. live-w1 held it 3 of 3, live-w2 0 of 1. The nonce in the data tag is random per call, so the prompt text differs on every call and the answer is not repeatable on this borderline text. This is a false-alarm rate of about 40% on this one phrase and it is a README limitation: vague notes that mention a car and a family member can be held as a crisis. It is the intended direction of error (the prompt says hold when unsure); the fix would be a prompt change that needs list 2 data first, and none was made.
