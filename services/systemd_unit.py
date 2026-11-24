"""Render the VM's pipeline unit for the LLM providers configured in .env.

The unit's shape depends on the providers, and a drop-in cannot express that:
systemd cannot reset ``Requires=``/``After=`` from a drop-in, and
``LoadCredentialEncrypted=`` makes the unit fail to start when the encrypted
blob is missing. So the installer renders the whole unit:

- Ollama stays a hard dependency unless every live LLM call goes to Claude.
- The CPU-tuned local-vision pins (900 s timeout, 2 candidates) apply only
  while vision runs on Ollama.
- The encrypted Anthropic credential is loaded only when a Claude provider is
  configured.

Rendering reads provider names from Settings and nothing else from .env.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from services.anthropic_key import CREDENTIAL_NAME, CREDSTORE_PATH

# Six Star runs beside the tennis pipeline on the same VM, so every host-wide
# name it owns (unit, temp directory) must differ from the tennis one.
PIPELINE_UNIT = "sixstar-pipeline.service"
SERVICE_TMPDIR = "/var/tmp/sixstar-pipeline"
TENNIS_PIPELINE_UNIT = "alcaraz-attack-pipeline.service"
CREDENTIAL_DIRECTIVE = f"LoadCredentialEncrypted={CREDENTIAL_NAME}:{CREDSTORE_PATH}"

# Local vision runs on CPU on the VM. One comparison request measured 8 m 55 s
# on 2 OCPU (2026-10-15), so the 120 s default timed out every call; two
# candidates per run keep discovery plus a render inside --pipeline-timeout.
OLLAMA_VISION_ENVIRONMENT = (
    ("SOURCE_VISION_TIMEOUT_SECONDS", "900"),
    ("SOURCE_VISION_CANDIDATE_LIMIT", "2"),
)


@dataclass(frozen=True)
class UnitNeeds:
    ollama: bool
    anthropic: bool
    ollama_vision: bool

    def as_dict(self) -> dict[str, bool]:
        return {
            "ollama": self.ollama,
            "anthropic": self.anthropic,
            "ollama_vision": self.ollama_vision,
        }


def unit_needs(settings: Any) -> UnitNeeds:
    """What the unit must load, from the configured providers alone."""

    vision_on_claude = settings.source_vision_provider == "anthropic"
    text_on_claude = settings.llm_provider == "anthropic"
    vision_needs_ollama = settings.source_vision_enabled and not vision_on_claude
    # Ollama is dropped only once nothing can reach it: text on Claude, and
    # vision either off or on Claude. Any other mix keeps today's dependency.
    ollama = not text_on_claude or vision_needs_ollama
    return UnitNeeds(
        ollama=ollama,
        anthropic=settings.uses_anthropic_api(),
        ollama_vision=not vision_on_claude,
    )


def service_environment(
    needs: UnitNeeds, *, project_root: str, home: str
) -> list[tuple[str, str]]:
    """The unit's Environment= pairs, shared with the run-with-key wrapper."""

    pairs = [
        ("HOME", home),
        ("PATH", f"{project_root}/.venv/bin:/usr/local/bin:/usr/bin:/bin"),
        ("PYTHONUNBUFFERED", "1"),
        ("SOURCE_CREATOR_TEXT_OCR_ENGINE", "tesseract"),
        ("FFMPEG_BIN", "/usr/bin/ffmpeg"),
        ("FFPROBE_BIN", "/usr/bin/ffprobe"),
        ("REMOTION_NODE_BIN", "/usr/local/bin/node"),
        ("REMOTION_RENDER_TIMEOUT_SECONDS", "3600"),
        ("CLEAN_PLATE_TIMEOUT_SECONDS", "2400"),
        ("CLEAN_PLATE_WORKERS", "1"),
    ]
    if needs.ollama_vision:
        pairs.extend(OLLAMA_VISION_ENVIRONMENT)
    pairs.append(("TMPDIR", SERVICE_TMPDIR))
    for name, value in pairs:
        if any(character in value for character in ' "\\\n'):
            raise ValueError(f"{name} must not contain spaces, quotes or newlines")
    return pairs


def render_pipeline_unit(
    template: str,
    needs: UnitNeeds,
    *,
    project_root: str,
    user: str,
    group: str,
    home: str,
) -> str:
    environment = "\n".join(
        f'Environment="{name}={value}"'
        for name, value in service_environment(needs, project_root=project_root, home=home)
    )
    replacements = {
        "@@OLLAMA_AFTER@@": " ollama.service" if needs.ollama else "",
        "@@OLLAMA_REQUIRES@@": "Requires=ollama.service" if needs.ollama else "",
        "@@ENVIRONMENT@@": environment,
        "@@ANTHROPIC_CREDENTIAL@@": CREDENTIAL_DIRECTIVE if needs.anthropic else "",
        "@@PROJECT_ROOT@@": project_root,
        "@@SERVICE_USER@@": user,
        "@@SERVICE_GROUP@@": group,
        "@@SERVICE_HOME@@": home,
    }
    for value in (project_root, user, group, home):
        if not value or "\n" in value or "@@" in value:
            raise ValueError("unit values must be non-empty single lines")
    lines: list[str] = []
    for line in template.splitlines():
        stripped = line.strip()
        if stripped in {"@@OLLAMA_REQUIRES@@", "@@ANTHROPIC_CREDENTIAL@@"} and not (
            replacements[stripped]
        ):
            continue
        for marker, value in replacements.items():
            line = line.replace(marker, value)
        lines.append(line)
    rendered = "\n".join(lines) + "\n"
    if "@@" in rendered:
        raise ValueError("the unit template has an unknown placeholder")
    return rendered
