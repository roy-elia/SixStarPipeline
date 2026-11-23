"""YouTube-grounded metadata engine: collector, analyst, and writer.

The collector reads public YouTube Data API v3 metadata for seed channels into
SQLite. The analyst turns that data into a short ``playbook.md`` with one Claude
call a week. The writer drafts per-video metadata with Claude, following the
playbook, and falls back to the pipeline's local model whenever it cannot
produce valid output.
"""
