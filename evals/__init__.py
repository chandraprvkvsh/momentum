"""Scenario library runner and quality evaluation for Momentum (PLAN section 8, ADDENDUM-1 D).

`python -m evals.run --mode fake|live --scenarios ids --out runs/<ts>` runs scenario YAML files from `scenarios/`
against the real services with either the scripted fake LLM (exact assertions) or the live endpoint (invariants only).
"""
