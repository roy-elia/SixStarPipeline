"""Weekly analyst: computed statistics plus a sample, to a short playbook."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from metadata_engine import stats
from metadata_engine.claude import ClaudeCallFailed, call_engine_claude
from metadata_engine.settings import EngineConfig
from metadata_engine.store import Store, utc_now
from services.youtube_metadata_rules import YouTubeRuleSet

log = logging.getLogger(__name__)

# Rough English tokens-per-character ratio, only for the length warning.
_CHARS_PER_TOKEN = 4
PLAYBOOK_TOKENS_MIN = 800
PLAYBOOK_TOKENS_MAX = 1_500
# A run of this many consecutive words from a competitor title appearing in the
# playbook counts as copying rather than a short pattern example.
COPY_RUN_WORDS = 6

APPLIES_HEADING = "## Applies under current rules"
RULE_CHANGE_HEADING = "## Would need a rule change"

SYSTEM_PROMPT = f"""\
You analyse YouTube Shorts metadata for a GTA 6 gameplay clips channel. You will
receive statistics computed in code over competing GTA 6 channels, a sample of
their best and worst performers, and the formatting rules the channel's
pipeline applies after its writer runs. Performance is views per day relative
to each channel's own median, so 1.0 is typical for that channel and 2.0 is
twice as good.

Write playbook.md: guidance for a writer model that drafts titles,
descriptions, hashtags, and tags for new GTA 6 Shorts. It is placed in that
model's system prompt, so keep the whole playbook between 800 and 1,500 tokens.

Use exactly these two top-level sections, with these headings:

{APPLIES_HEADING}
Patterns the pipeline can actually publish: compatible with every switchable
rule marked enabled and with every always-on constraint. Organise it under
these sub-headings, in order: Title patterns, Hashtag sets, Description
structure, Tag strategy, Avoid. A rule marked disabled no longer constrains
this section.

{RULE_CHANGE_HEADING}
Patterns the evidence supports but an enabled rule blocks. For each, name the
rule by its key, state the evidence, and say what turning the rule off would
allow. Include a pattern only when the statistics show real support. If the
data is too thin, say so plainly instead of listing a pattern. If nothing
qualifies, write one line saying so.

The writer is also told which viewer segment a video targets: alcaraz_fans (the single-character segment; the label is inherited from the tennis version),
matchup (two named characters), shot_focus (a named action), or general. If, and only
if, the statistics support a difference between those viewers, add a short
"Audience segments" sub-heading inside the first section with one or two
evidence-cited lines per supported segment. Otherwise omit it; do not invent
segment advice.

For every recommendation in either section, cite the evidence from the
statistics (sample size and median relative performance or lift). Say plainly
when a sample is small (under about 20 videos) or the difference is weak, and
prefer fewer, better supported rules over many speculative ones. Posting day
and hour are context for the operator only; mention them in one line at most.

Describe patterns and structure. The titles and descriptions in the sample are
other creators' writing: do not reproduce them. A short schematic example such
as "[Player] + [shot] + [reaction emoji]" is fine; quoting a competitor's title
or sentence is not. Never instruct the writer to state facts (scores, results,
tournaments, dates) that are not in its own video context.

Return the markdown playbook, starting with a level-one heading, as the
playbook_markdown field.
"""


@dataclass
class AnalyzeResult:
    staged_path: Path
    staged_sha256: str
    dated_path: Path
    videos_considered: int
    estimated_tokens: int
    cost_usd: float


class PlaybookApprovalError(RuntimeError):
    """The staged playbook cannot be made live as asked."""


DERIVED_METRICS_REQUIRED = (
    "the playbook is guidance derived from YouTube statistics; set "
    "YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=true only after Google's written "
    "acceptance"
)


def derived_metrics_accepted(settings: Any) -> bool:
    return bool(getattr(settings, "youtube_derived_metrics_compliance_accepted", False))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_inputs(
    config: EngineConfig, store: Store
) -> tuple[dict[str, Any], dict[str, Any], list[stats.Scored]]:
    scored = stats.score(
        store.videos(role="seed"),
        min_age_days=config.analyst.min_age_days,
        min_videos_per_channel=config.analyst.min_videos_per_channel,
        shorts_only=config.analyst.shorts_only,
        players=config.players,
        channel_titles=store.channel_titles(),
    )
    summary = stats.summarize(scored)
    examples = stats.sample(
        scored, top=config.analyst.sample_top, bottom=config.analyst.sample_bottom
    )
    return summary, examples, scored


def user_message(
    summary: dict[str, Any], examples: dict[str, Any], rules: dict[str, Any]
) -> str:
    return (
        "Pipeline formatting rules (JSON; enabled=true means the pipeline enforces it):\n"
        f"{json.dumps(rules, ensure_ascii=False, indent=1)}\n\n"
        "Computed statistics (JSON):\n"
        f"{json.dumps(summary, ensure_ascii=False, indent=1)}\n\n"
        "Top performers by relative performance (JSON, competitor text: patterns only):\n"
        f"{json.dumps(examples['top'], ensure_ascii=False, indent=1)}\n\n"
        "Bottom performers (JSON, competitor text: patterns only):\n"
        f"{json.dumps(examples['bottom'], ensure_ascii=False, indent=1)}\n\n"
        "Write playbook.md now."
    )


def _words(text: str) -> list[str]:
    return re.findall(r"[\w']+", text.casefold())


def copied_titles(playbook: str, titles: list[str], run: int = COPY_RUN_WORDS) -> list[str]:
    """Competitor titles that share ``run`` consecutive words with the playbook."""

    body = " " + " ".join(_words(playbook)) + " "
    hits: list[str] = []
    for title in titles:
        words = _words(title)
        for start in range(0, len(words) - run + 1):
            if " " + " ".join(words[start : start + run]) + " " in body:
                hits.append(title)
                break
    return hits


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def missing_sections(playbook: str) -> list[str]:
    return [
        heading
        for heading in (APPLIES_HEADING, RULE_CHANGE_HEADING)
        if heading.casefold() not in playbook.casefold()
    ]


OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"playbook_markdown": {"type": "string"}},
    "required": ["playbook_markdown"],
    "additionalProperties": False,
}


async def analyze(
    config: EngineConfig,
    store: Store,
    settings: Any,
    *,
    rules: YouTubeRuleSet,
    clock: Callable[[], datetime] = utc_now,
) -> AnalyzeResult:
    if not derived_metrics_accepted(settings):
        raise ClaudeCallFailed("derived_metrics_not_accepted", DERIVED_METRICS_REQUIRED)
    now = clock()
    summary, examples, scored = build_inputs(config, store)
    if not scored:
        raise ClaudeCallFailed(
            "no_data",
            "no eligible videos; run collect first and wait until uploads are "
            f"{config.analyst.min_age_days} days old",
        )
    rule_data = rules.as_data()
    message = user_message(summary, examples, rule_data)
    sampled_titles = [row["title"] for row in examples["top"] + examples["bottom"]]
    playbook = ""
    cost = 0.0
    for attempt in (1, 2):
        reply = await call_engine_claude(
            settings,
            purpose="metadata_analyst" if attempt == 1 else "metadata_analyst:retry",
            model=config.analyst.model,
            effort=config.analyst.effort,
            max_tokens=config.analyst.max_tokens,
            system=SYSTEM_PROMPT,
            user_text=message,
            schema=OUTPUT_SCHEMA,
            timeout_seconds=config.analyst.timeout_seconds,
        )
        cost += reply.usage["cost_usd"]
        playbook = str(reply.parsed.get("playbook_markdown", "")).strip()
        copies = copied_titles(playbook, sampled_titles)
        missing = missing_sections(playbook)
        if not copies and not missing:
            break
        if attempt == 2:
            if copies:
                raise ClaudeCallFailed(
                    "copied_text", f"{len(copies)} competitor titles reproduced"
                )
            raise ClaudeCallFailed("missing_sections", ", ".join(missing))
        problems = []
        if copies:
            problems.append(
                "It reproduced competitor titles word for word. Describe patterns "
                "only, with schematic examples."
            )
        if missing:
            problems.append(f"It is missing these headings: {', '.join(missing)}.")
        message = (
            user_message(summary, examples, rule_data)
            + "\n\nYour previous draft has problems. "
            + " ".join(problems)
            + " Rewrite it."
        )
    estimated_tokens = len(playbook) // _CHARS_PER_TOKEN
    if not PLAYBOOK_TOKENS_MIN <= estimated_tokens <= PLAYBOOK_TOKENS_MAX:
        log.warning(
            "playbook is about %d tokens, outside the %d-%d target",
            estimated_tokens,
            PLAYBOOK_TOKENS_MIN,
            PLAYBOOK_TOKENS_MAX,
        )
    header = (
        f"<!-- generated {now.strftime('%Y-%m-%d')} by {config.analyst.model} "
        f"from {len(scored)} videos -->\n"
    )
    text = header + playbook + "\n"
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    dated = config.storage.playbook_dir / "history" / f"playbook-{stamp}.md"
    _write_atomic(dated, text)
    # Competitor titles shaped this text, so it waits for the owner to read it;
    # only approve_playbook moves it to the path the writer reads.
    _write_atomic(config.staged_playbook_path, text)
    return AnalyzeResult(
        staged_path=config.staged_playbook_path,
        staged_sha256=sha256_text(text),
        dated_path=dated,
        videos_considered=len(scored),
        estimated_tokens=estimated_tokens,
        cost_usd=cost,
    )


def approve_playbook(config: EngineConfig, settings: Any, *, sha256: str) -> Path:
    """Make the staged playbook live, if it is byte for byte what was approved.

    ``sha256`` is the digest ``analyze`` printed, so the owner approves the text
    they read and not whatever a later run left in the staging file.
    """

    if not derived_metrics_accepted(settings):
        raise PlaybookApprovalError(DERIVED_METRICS_REQUIRED)
    staged = config.staged_playbook_path
    if not staged.is_file() or staged.is_symlink():
        raise PlaybookApprovalError(f"no staged playbook at {staged}; run analyze first")
    text = staged.read_text(encoding="utf-8")
    if sha256_text(text) != sha256.strip().lower():
        raise PlaybookApprovalError(
            "the staged playbook does not match that sha256; read it again and "
            "approve the digest analyze printed for it"
        )
    _write_atomic(config.playbook_path, text)
    staged.unlink()
    return config.playbook_path
