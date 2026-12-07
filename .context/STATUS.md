# Current checkpoint

- Updated: 2026-12-07T13:56:16Z
- Task/branch: baseline probes for thinking models / fix/local-thinking-model-probe.
- Inspected base HEAD: 264acb5bd8b76b9143395767f32f1bf5c12400d8.
- Goal: avoid false failed connectivity when default reasoning consumes a tiny response budget.
- Implemented: src/momentum/doctor.py requests no reasoning for baseline chat/JSON probes, retries without the optional field only when rejected. Tests cover both server behaviours.
- Last verified: offline full suite 2,550 passed, 1 skipped (sibling test data absent), 3 deselected, 1 asyncio resource warning; 82.45s. Focused 48 passed previously. Changed-source Ruff/mypy and real LAN-model chat/JSON probes passed.
- Safety: no private runtime settings or credentials included. Existing user data preserved.
- Publication: user requested a PR; tested source and new context guidance are ready for staging. No commit/push yet. Context files still need staging/commit.
- Next: inspect staged diff, scan for secrets, commit tested changes and open PR. Do not merge automatically.
