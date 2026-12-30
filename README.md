# ple-agent-harness

An agent harness for [Physical-Engineering's Last Exam](https://github.com/google-research/ple).

1. **Lead.** One agent reads the project files, keeps a register of requirements, delivers early, then improves the design against its own feasibility checks.
2. **File gate.** A script lists what changed and looks for missing, empty, corrupt or unfinished files.
3. **Checker.** A second agent with a fresh context goes back to the sources, recomputes the governing numbers and looks for a better design. It is told not to change anything, and any file that changes during its check is reported to the lead.
4. **Revision.** The lead verifies each finding before acting on it. Steps 2 to 4 repeat up to `AUDIT_ROUNDS` times.

Both agents can look at PDF pages and pictures, and zoom into them.

| File | Purpose |
|---|---|
| `serve.py` | Phases and time budget |
| `prompts.py` | Role prompts |
| `inventory.py` | File gate |
| `vision.py` | Renders PDF pages and pictures |
| `engine.py` | Model calls, tools and context compaction, modified from the kit's `custom-openai` sample |
| `taskbridge.py` | Serve protocol, copied from the kit |

Settings in `submission.yaml`, under `env`: `AUDIT_ROUNDS`, `AUDIT_EFFORT`, `LEAD_RESERVE`, `REASONING_EFFORT`, `MAX_OUTPUT_TOKENS`, `COMPACT_AT_TOKENS`.

## Test

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt pytest
.venv/bin/python -m pytest -q tests
```

The tests use a scripted model, so they cover control flow and not task scores.

## Licence

Apache 2.0. `engine.py` and `taskbridge.py` derive from google-research/ple.
