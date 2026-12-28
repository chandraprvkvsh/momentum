"""Deterministic planner (PLAN section 4.2, T4/T5/T7): capacity, placement, conflicts, dedupe, replan.

No LLM and no network. Nothing here writes a commitment: placement returns proposals only, and the
end-of-day sweep only changes a past block's status to `slipped` (it never moves a block).
"""
