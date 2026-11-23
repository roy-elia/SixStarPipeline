"""Validate or render an operator-owned original analysis episode."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from services.original_analysis import (
    load_and_validate_manifest,
    render_original_analysis,
)
from services.original_analysis_workflow import (
    approve_private_canary,
    assemble_episode_manifest,
    canary_program_status,
    initialize_episode_workspace,
    private_canary_status,
    record_private_canary,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    initialize = commands.add_parser("init")
    initialize.add_argument("--root", type=Path, required=True)
    initialize.add_argument("--episode-id", required=True)
    assemble = commands.add_parser("assemble")
    assemble.add_argument("workspace", type=Path)
    validate = commands.add_parser("validate")
    validate.add_argument("manifest", type=Path)
    render = commands.add_parser("render")
    render.add_argument("manifest", type=Path)
    render.add_argument("--output", type=Path, required=True)
    canary = commands.add_parser("record-canary")
    canary.add_argument("workspace", type=Path)
    canary.add_argument("--video", type=Path, required=True)
    canary.add_argument("--visibility", choices=("private", "unlisted"), required=True)
    canary.add_argument("--platform-reference", required=True)
    approve = commands.add_parser("approve-canary")
    approve.add_argument("workspace", type=Path)
    approve.add_argument("--reviewed-by", required=True)
    approve.add_argument("--notes", required=True)
    status = commands.add_parser("status")
    status.add_argument("workspace", type=Path)
    program_status = commands.add_parser("program-status")
    program_status.add_argument("--root", type=Path, required=True)
    program_status.add_argument("--target", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = initialize_episode_workspace(args.root, episode_id=args.episode_id)
        elif args.command == "assemble":
            result = {"manifest": str(assemble_episode_manifest(args.workspace))}
        elif args.command == "validate":
            manifest, _ = load_and_validate_manifest(args.manifest)
            result: object = {
                "episode_id": manifest.episode_id,
                "duration_seconds": manifest.duration_seconds,
                "valid": True,
            }
        elif args.command == "render":
            result = render_original_analysis(
                args.manifest,
                args.output,
                project_dir=Path(__file__).resolve().parent / "watermark",
            )
        elif args.command == "record-canary":
            result = record_private_canary(
                args.workspace,
                rendered_video=args.video,
                visibility=args.visibility,
                platform_reference=args.platform_reference,
            )
        elif args.command == "approve-canary":
            result = approve_private_canary(
                args.workspace,
                reviewed_by=args.reviewed_by,
                notes=args.notes,
            )
        elif args.command == "status":
            result = private_canary_status(args.workspace)
        else:
            result = canary_program_status(args.root, target=args.target)
    except (FileExistsError, OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
