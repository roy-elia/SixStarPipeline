---
name: handoff
description: Update the compact project handoff at state/<project-slug>/HANDOFF.md before /compact or task completion.
disable-model-invocation: true
---

Update `state/<project-slug>/HANDOFF.md` (slug = Git-root directory name, lowercase, hyphenated; create the file only if useful). Edit in place; keep it at most 120 lines; never include secrets, transcripts, full diffs, or raw logs. Use exactly this structure:

# Handoff
- Updated: date and branch/commit
- Objective
- Current status
- Changed files
- Verification (commands and results)
- Decisions
- Blockers / risks
- Next concrete actions
- Relevant paths / commands

Preserve still-valid existing content; drop stale or temporary observations. Do nothing if no meaningful state changed.
