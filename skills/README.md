# Glovebox skills

Four portable skills cover downstream use, deployment, agent steering, and evidence-based evaluation. Each `SKILL.md` has a focused trigger description; its `references/` folder holds deeper checklists, and `evals/evals.json` records realistic prompts with expected behavior.

| Skill | Trigger summary |
| --- | --- |
| [`glovebox-usage`](glovebox-usage/SKILL.md) | Create and operate downstream manifests, overlays, local lifecycle, pins, dbt slim runs, lock checks, holds, sweeps, and session chains. |
| [`glovebox-deploy`](glovebox-deploy/SKILL.md) | Choose and secure DuckDB, SPCS, S3/Iceberg, BigQuery, or Databricks topologies. |
| [`glovebox-steer`](glovebox-steer/SKILL.md) | Configure Director/Worker prompts, governed tools, trust boundaries, projections, budgets, and sequential handoffs. |
| [`glovebox-eval`](glovebox-eval/SKILL.md) | Run conformance checks and verify exact diffs, pinned production comparisons, acceptance bundles, and signed receipts. |

## Install by symlink

Run from the Glovebox repository root. Create the destination root first. Each skill folder must stay intact so the `SKILL.md`, references, and evals remain together.

| Client | Project-level skill directory | User-level skill directory |
| --- | --- | --- |
| Codex | `.agents/skills/` | `~/.agents/skills/` |
| Claude Code | `.claude/skills/` | `~/.claude/skills/` |
| Antigravity | `.agents/skills/` | `~/.gemini/config/skills/` |
| T3 Code | Active T3 provider's `config/skills/` | Provider-specific; use the active provider's configured skills root |

For example, install one skill into a project root (create `.agents/skills` first):

```bash
ln -s "$(pwd)/skills/glovebox-usage" .agents/skills/glovebox-usage
```

For a user-level root, create it and substitute the desired skill and root:

```bash
mkdir -p ~/.agents/skills
ln -s "$(pwd)/skills/glovebox-usage" ~/.agents/skills/glovebox-usage
```

Repeat for each skill, changing `glovebox-usage` to `glovebox-deploy`, `glovebox-steer`, or `glovebox-eval`. For Claude Code, use `.claude/skills` or `~/.claude/skills`; for Antigravity, use `.agents/skills` or `~/.gemini/config/skills`. For T3, use the `config/skills` folder beneath the active provider's userdata directory; that provider path is installation-specific. Avoid installing duplicate skill names into multiple roots visible to the same client.

The directory names above follow the clients' current skill discovery conventions; consult the official [Codex skill guide](https://developers.openai.com/codex/skills), [Claude Code skills guide](https://docs.anthropic.com/en/docs/claude-code/skills), and [Antigravity skills guide](https://antigravity.google/docs/skills) if a client changes its discovery path.

## Validate and evaluate

Run a structural check over the suite after editing:

```bash
python3 - <<'PY'
import json
from pathlib import Path

root = Path("skills")
for name in ("glovebox-usage", "glovebox-deploy", "glovebox-steer", "glovebox-eval"):
    skill = root / name
    text = (skill / "SKILL.md").read_text()
    assert text.startswith("---\n") and "\n---\n" in text[4:]
    header = text.split("\n---\n", 1)[0]
    assert f"name: {name}" in header and "description:" in header
    assert len(text.splitlines()) < 500
    for ref in (skill / "references").glob("*.md"):
        assert ref.is_file()
    evals = json.loads((skill / "evals/evals.json").read_text())
    assert evals["skill_name"] == name and evals["evals"]
    for case in evals["evals"]:
        assert isinstance(case["prompt"], str) and case["prompt"]
        assert isinstance(case["expected_output"], str) and case["expected_output"]
        assert case["expectations"]
print("4 skills passed structure, reference, and eval JSON checks")
PY
```

Then run the evaluation prompts in each skill's `evals/evals.json` through the target agent with and without that skill. Compare whether the expected behaviors and assertions hold; update the skill when an eval exposes ambiguity. These evals check the assistant's response behavior and do not replace Glovebox runtime conformance or signed execution receipts.
