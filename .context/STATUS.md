# Current checkpoint

- Updated: 2026-12-07T14:25:58Z
- Task/branch: baseline probes for thinking models / fix/local-thinking-model-probe.
- Inspected base HEAD: 4275200f545802cd0f45d330881fda065923a5f3 (tested source commit inspected for this publication checkpoint).
- Goal: avoid false failed connectivity when default reasoning consumes a tiny response budget.
- Implemented: src/momentum/doctor.py requests no reasoning for baseline chat/JSON probes, retries without the optional field only when rejected. Tests cover both server behaviours.
- Last verified: offline full suite 2,550 passed, 1 skipped (sibling test data absent), 3 deselected, 1 asyncio resource warning; 82.45s. Focused 48 passed previously. Changed-source Ruff/mypy and real LAN-model chat/JSON probes passed.
- Safety: no private runtime settings or credentials included. Existing user data preserved.
- Publication: tested source commit 4275200f545802cd0f45d330881fda065923a5f3 pushed on fix/local-thinking-model-probe; PR open: https://github.com/chandraprvkvsh/momentum/pull/1.
- Next: Review the open PR; do not automatically merge. Detailed validation and limitations remain above and in the verification notes. Command: gh pr view 1 --repo chandraprvkvsh/momentum.

- Final handoff: requested source PR is open; no automatic merge. Checkpoint publication is recorded by the following documentation commit. Private runtime/configuration remains outside Git.
