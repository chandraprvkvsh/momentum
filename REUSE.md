# Reused code

Files copied and adapted from the sibling project `../vitalis` (same author). Nothing is imported across projects; each file below was copied, then changed to fit this project.

| Source (in the Vitalis repository) | Here | What changed |
|---|---|---|
| `vitalis/src/vitalis/safety/normalize.py` | `src/momentum/safety.py` (`_fold`, `_strip_chars`, `_ignorable`, homoglyph table, spaced-letter join) | no contraction expansion (this project's rules use apostrophe-free forms such as `dont`), added `!` and `\|` leetspeak, quote tracking, per-word canonicalisation and run-together word splitting, `normalise_text` entry point |
| `vitalis/src/vitalis/safety/data/confusables_ascii.v1.txt` | `src/momentum/data/confusables_ascii.v1.txt` | copied unchanged (derived from Unicode `confusables.txt`, Unicode License; provenance in the sibling's `data/SOURCES.md`) |
| `vitalis/src/vitalis/safety/data/default_ignorable.v1.txt` | `src/momentum/data/default_ignorable.v1.txt` | copied unchanged (derived from Unicode `DerivedCoreProperties.txt`, Unicode License) |
| `vitalis/src/vitalis/safety/llm_backstop.py` | `src/momentum/llm/backstop.py` | one boolean (`crisis`) instead of six flags, sync client through `momentum.interfaces.LLM` instead of an async callable, no gate object, events returned instead of attached to a gate result; windows (2,000 / 200 overlap / 6), nonce data tags, data-tag defusal (`&lt;`), strict verdict and the add-only OR merge kept |
| `vitalis/src/vitalis/safety/events.py` | `src/momentum/llm/backstop.py` (`_secret`, `_hash`, `BackstopEvent`) | key path from `momentum.paths.data_dir()`; event class reduced to what the backstop writes |
| `vitalis/src/vitalis/safety/prompts/backstop.md` | `prompts/safety_backstop.md` | rewritten for crisis only, planner wording, new examples |

Design reference (not copied): `vitalis/docs/SAFETY.md`, section 7 "The backstop in detail" (windows, OR-merge, add-only second layer, `backstop_unavailable`).
