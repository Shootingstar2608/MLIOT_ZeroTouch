# Files & Data provider tests (Owner C)

Tests use synthetic task files in a per-test temporary directory. FakeTaskContext
executes the same fixed helper scripts as the provider, changing only their /app
root to the synthetic directory. No real task payload, grader, API key, Docker
or LLM is used.

```bash
source .venv/bin/activate
python -m pytest tests/files -v
```

XLSX behavior tests require the pinned Openpyxl dependency in the **test** Python
environment. Install the team's dev extras using the lockfile from the repo root:

```bash
python -m pip install -c requirements-lock.txt -e '.[dev,docs]' ./kit
```

The real provider needs Openpyxl within the **task container**, not merely on the
harness host. On the first XLSX operation, the provider checks imports and, if
missing, installs the pinned package and dependency through the task's allowed
pip index. The bounded installation runs inside the task. Tests mock that install
path so they do not access the network.

See local handoff `docs/modules/C-files.md` for runtime validation instructions and
the evidence obtained so far. The team ignores `docs/`; share it separately or
coordinate including the specific file in the PR.

## Handoff and local example evidence (2026-12-24)

Latest offline checks: `tests/files` **46 passed**; `tests/files` together
with `tests/core/test_adapter.py` and `tests/core/test_contracts_registry.py`
**53 passed** (`LITELLM_LOCAL_MODEL_COST_MAP=True`). `compileall`, `pip check`,
and `git diff --check` passed. No full-suite/CI claim.

| Example | Local job identifier | Reward / valid | Recorded tokens | Job elapsed |
| --- | --- | --- | ---: | ---: |
| D2 before dependency fix | `2026-12-24__17-42-01` | 1.0 / true | 45,184 | 101.2 s |
| D2 after dependency fix | `2026-12-24__18-13-29` | 1.0 / true | 14,158 | 59.4 s |

D2 (`d2.tra-nhieu-ma.s0004`) is the required first runtime acceptance in the
team spec. The repeat run passed 7/7 graded cells and all three gates; both
workbook inspections succeeded, and the agent used one shell transformation.
The agent did not select `file_write_output` in that run. Recorded tokens fell
68.7% from the earlier individual run; this is not a repeated benchmark.

These are local example results, not Public batch or Portal scores.

Owner A review is requested for the dev extra/lockfile changes and the bounded,
task-local package bootstrap; no core, contract or runner edits are included.
The full offline suite previously hung in the unchanged Harbor integration
baseline; do not claim full-suite green. A dedicated thousands-separator
fixture and broader runtime coverage are still outstanding.
