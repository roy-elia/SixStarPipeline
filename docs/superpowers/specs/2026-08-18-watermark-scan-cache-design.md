---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# Caching the source watermark scan

## The waste

`_scan_source_watermark_regions` is the heaviest step in the render chain: an
ffmpeg per-pixel mask pass over every sampled frame, measured at roughly 31
seconds on an idle machine against a 120 second budget
(`SOURCE_ANALYSIS_TIMEOUT_SECONDS`). It runs first, before Remotion is
involved, and it is the step that has been losing renders - three of the five
failures on 2026-08-18 were `TimeoutError: source watermark timing analysis
timed out`, each after the narrowed-window retry, so each burned two scans and
produced nothing.

Nothing about that result is remembered. A revision re-renders the *same
source*, so the scan runs again from scratch and pays the full cost a second
and third time. The hook-only revision path exists precisely to avoid
rebuilding the video around a new hook, and it still rescans every frame of
footage it is not changing.

## What is cached

The result of one scan: the detected regions and the note explaining a narrowed
window.

```python
tuple[tuple[_WatermarkCleanupRegion, ...], str | None]
```

`_WatermarkCleanupRegion` is a frozen dataclass of `start`, `end`,
`y_position`, `x_position`, `width`, `height` and a mask of `height` rows of
`width` bytes. All of it is JSON-serialisable; the mask is the only field large
enough to be worth encoding compactly (base64 over the raw bytes).

## The key

This path decides whether a foreign creator's watermark can reach a published
video, so a wrong cache hit is a rights incident, not a cosmetic bug. The key
is therefore everything the answer depends on:

- **The source's content hash.** `services.media_integrity.sha256_file`, not the
  path: the same URL re-downloaded can differ, and two threads reuse one cached
  file.
- **The origin account.** Detection is account-aware; the same footage under a
  different account is a different question.
- **The scan window**, rounded to milliseconds. `_source_scan_window` returns
  the whole source when it fits inside `source_watermark_max_scan_seconds` and
  the padded approved window otherwise, so a re-cut that moves the window must
  miss.
- **A detector version constant**, bumped whenever the mask pass, its
  thresholds, or the region geometry change. This is what makes a behaviour
  change invalidate every stored answer, and it must be bumped by anyone
  touching the detector. Follow `ANALYSIS_CACHE_VERSION` in
  `services/media_analysis_cache.py`, which carries its meaning in the string
  (`source-analysis-v18-window-bounded-scan`).

## What is not cached

A scan that timed out. Storing "we found nothing" after an overrun would turn a
transient contention failure into a permanent false clean, which is the exact
shape of the bug that publishes someone else's watermark. Only a scan that ran
to completion is stored, whether it found regions or confirmed there were none.

## Where it lives

`services/watermark_scan_cache.py`, following `media_analysis_cache.py`:
private `0700` directory under `runs/.cache/`, atomic `0600` JSON writes
through a temp file, a TTL from settings, and no raising on read failure - a
cache miss must be indistinguishable from a cold start.

The call site is `services/renderer.py`, inside the `_remotion_lock()` block
that already serialises the scan. Read before taking the lock, so a cache hit
does not queue behind another route's scan; write after a successful scan.

## Expected saving

A hook-only revision drops from a full scan to a file hash. On 2026-08-18 that
is 3 revision rounds plus the retries inside the 5 failures, so between four
and eight scans that need not have run - somewhere around three to six minutes
of the machine's day, concentrated in exactly the window where contention was
already losing renders.

It does not make a first render faster. Nothing here reduces the cost of
scanning a source the machine has never seen.

## Testing

- A second scan of the same source, account and window returns the stored
  regions without invoking ffmpeg.
- A different source hash, a different account, a moved window, or a bumped
  detector version each miss.
- A timed-out scan stores nothing, and the next attempt still scans.
- A corrupt or unreadable cache entry is a miss, not an error.
- The stored mask survives the round trip byte for byte, since a mask that
  decodes wrongly repairs the wrong pixels.

## Not in scope

Caching across machines, or sharing the cache with the media-analysis cache.
They answer different questions and version independently.
