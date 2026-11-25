---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: [owner-questions]
---
# Owner questions

Open questions for the owner about this repository. Moved verbatim from
`AGENTS.md` ("Owner questions") on 2026-11-24 to keep the always-loaded file
short. Read before trusting a doc, path, account or name that still says
Alcaraz; the docs marked **needs-review** in `docs/INDEX.md` are the ones
these questions cover. Section numbers refer to `AGENTS.md`. Remove a question
once it is answered.

- Project identity: README, `docs/pipeline-reference.md`, `docs/privacy-policy.md`,
  `docs/terms-of-service.md`, `docs/go-live.md`, deploy unit names, `config.py` and the
  handoff still describe the Alcaraz tennis pipeline. The code was repointed to
  GTA 6 gameplay (commit "Find, hook and title GTA 6 gameplay instead of tennis").
  Which docs should be rewritten for Six Star, and by whom?
- Section 1 names `~/AlcarazAttackPipeline` as the live main checkout.
  Is Six Star deployed from another path (or not deployed yet)?
- Section 2 (history in `docs/working-rules-reference.md`) and `CLAUDE.md` assume the old repository's history. Is the
  claude/review-fixes story still relevant here?
- The `handoff` skill derives `state/<project-slug>/` from the Git-root folder name
  (`SixStarPipeline`); confirm it should resolve to `state/sixstar-pipeline/`.
- Examples use `--accounts example_creator_a`. What is the Six Star account handle?
- Is any ticket tracker, wiki or design tool used for this project?
