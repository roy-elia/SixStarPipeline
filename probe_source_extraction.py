"""Check that this host's IP can still extract source metadata.

Runs the pipeline's exact yt-dlp discovery command once per account, metadata
only, and reports how many entries came back. Nothing is downloaded, cached,
or recorded. Results carry counts, not titles; error text is bounded and
URL-redacted but may still name a post id. Use it on a new host
(for example a datacenter VM) before relying on it, with and without
``--impersonate``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from typing import Callable

from config import get_settings
from services.scraper import ScraperService
from services.ytdlp_impersonation import YtDlpImpersonationUnavailableError

_TIMEOUT_SECONDS = 120


def probe(
    *,
    platform: str,
    accounts: list[str],
    impersonate: bool,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[dict[str, object]]:
    """Return one bounded, identifier-free result per account."""

    settings = get_settings().model_copy(
        update={
            "mock_scraper": False,
            "tiktok_discovery_provider": "yt_dlp",
            "youtube_discovery_provider": "yt_dlp",
            "tiktok_download_impersonation_enabled": impersonate,
        }
    )
    scraper = ScraperService(settings=settings)
    builder = (
        scraper._ytdlp_tiktok_discovery_command
        if platform == "tiktok"
        else scraper._ytdlp_youtube_discovery_command
    )
    results: list[dict[str, object]] = []
    for account in accounts:
        command = builder(account)
        started = time.monotonic()
        try:
            done = run(
                command,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            results.append({"account": account, "ok": False, "error": "timed out"})
            continue
        entries = sum(1 for line in done.stdout.splitlines() if line.strip())
        result: dict[str, object] = {
            "account": account,
            "ok": done.returncode == 0 and entries > 0,
            "exit": done.returncode,
            "entries": entries,
            "impersonate_flag": "--impersonate" in command,
            "seconds": round(time.monotonic() - started, 1),
        }
        if done.returncode != 0 or entries == 0:
            result["error"] = ScraperService._safe_process_error(done.stderr)
        results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("tiktok", "youtube"), required=True)
    parser.add_argument("--accounts", nargs="+", required=True)
    parser.add_argument(
        "--impersonate",
        action="store_true",
        help="TikTok only: add --impersonate chrome; needs curl_cffi",
    )
    args = parser.parse_args(argv)
    if args.impersonate and args.platform != "tiktok":
        parser.error("--impersonate only applies to TikTok")
    try:
        results = probe(
            platform=args.platform,
            accounts=args.accounts,
            impersonate=args.impersonate,
        )
    except (ValueError, YtDlpImpersonationUnavailableError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 2
    ok = all(result["ok"] for result in results)
    print(
        json.dumps(
            {"ok": ok, "platform": args.platform, "results": results},
            sort_keys=True,
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
