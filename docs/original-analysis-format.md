---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Original creator-analysis format

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

The next format should reduce dependence on third-party match footage rather
than make reuse edits more aggressive. Build it as a separate route so the
existing rights and publishing gates stay unchanged.

## Proposed episode

- 60–90 seconds, vertical.
- One original presenter or licensed voice explains one current tennis idea.
- The opening states the claim in the first two seconds.
- Three short sections: context, evidence, conclusion.
- Visuals are operator-owned recordings, licensed stills/data, or original
  diagrams. Third-party match footage remains subject to the rights ledger.
- The final sentence gives one grounded takeaway, not an engagement-bait
  question.

## Delivery path

1. Add an `original_analysis` source type whose provenance record points to
   operator-owned script, voice, and visual assets.
2. Generate a fact-checked script and a shot list before rendering.
3. Render through a dedicated Remotion composition so highlight-specific
   watermark, crop, and source-window logic cannot leak into this route.
4. Keep the existing Telegram approval, metadata grounding, private-first
   publish, and performance-retention controls.
5. Run a ten-post private/unlisted canary, then compare settled retention and
   subscriber conversion against the highlight baseline only after Google has
   accepted derived-metric use.

## Implemented decisions

- operator-recorded voice only;
- operator-owned visuals or original diagrams only;
- 60–90 seconds, weekly;
- a separate series, never a fallback for a dry highlight route.

Create the episode kit, edit its brief and diagram templates, and drop exactly
one operator recording into its `recordings/` directory. Assembly calculates
all asset hashes and produces the strict manifest:

```bash
.venv/bin/python prepare_original_analysis.py init \
  --root runs/original-analysis --episode-id week-one-analysis
.venv/bin/python prepare_original_analysis.py assemble \
  runs/original-analysis/week-one-analysis
.venv/bin/python prepare_original_analysis.py validate \
  runs/original-analysis/week-one-analysis/manifest.json
.venv/bin/python prepare_original_analysis.py render \
  runs/original-analysis/week-one-analysis/manifest.json \
  --output runs/original-analysis/episode.mp4
```

The manifest rejects remote assets, paths outside its directory, modified
assets, synthetic or third-party voices, non-original visual kinds, hooks over
two seconds, and durations outside 60–90 seconds. The dedicated Remotion
composition contains none of the highlight crop, replay, watermark-repair, or
source-audio logic. Rendering produces the review candidate plus an adjacent
`.provenance.json` sidecar containing the validated manifest. It does not
publish or silently enter the highlight route.

Record each private/unlisted canary and its human review; the commands cannot
accept public visibility and cannot publish:

```bash
.venv/bin/python prepare_original_analysis.py record-canary \
  runs/original-analysis/week-one-analysis --video runs/original-analysis/episode.mp4 \
  --visibility unlisted --platform-reference youtube:VIDEO_ID
.venv/bin/python prepare_original_analysis.py approve-canary \
  runs/original-analysis/week-one-analysis --reviewed-by operator \
  --notes "Voice, facts, rights, framing, and metadata reviewed."
```

Run ten outputs through this private/unlisted review before considering a
scheduled publisher. Performance comparison remains blocked until Google
accepts derived metric use.
