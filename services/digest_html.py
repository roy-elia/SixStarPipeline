"""Render the deep report as one self-contained HTML document.

The digest is sent as a Telegram document and opened on a phone, so this has
to be one file with nothing to fetch: no CDN, no font import, no script. Every
value that did not originate in this codebase - a competitor title, a scraped
pattern - is third-party scrape output landing in a document someone opens,
so it goes through `html.escape` on the way in.
"""

from __future__ import annotations

from html import escape

from services.competitor_intelligence import ChannelProfile, PatternScore
from services.digest_analysis import Finding, display_name
from services.digest_report import DeepReport, VideoReview

_STYLE = """
:root { color-scheme: light dark; }
body {
  margin: 0;
  padding: 1rem;
  font-family: -apple-system, system-ui, sans-serif;
  line-height: 1.4;
  max-width: 40rem;
}
h1 { font-size: 1.3rem; margin-bottom: 0.2rem; }
h2 {
  font-size: 1rem;
  margin-top: 2rem;
  border-bottom: 1px solid currentColor;
  padding-bottom: 0.2rem;
}
.meta { opacity: 0.7; font-size: 0.9rem; margin-bottom: 1rem; }
.finding { margin: 0.9rem 0; padding-left: 0.8rem; border-left: 3px solid currentColor; }
.finding .headline { font-weight: 600; }
.finding .evidence { opacity: 0.8; font-size: 0.9rem; }
.finding .action { font-size: 0.9rem; }
.thin { color: #b45309; font-weight: 600; }
.video { margin: 1.2rem 0; }
.video .title { font-weight: 600; }
.video .numbers { opacity: 0.8; font-size: 0.9rem; margin-bottom: 0.3rem; }
.channel-table-wrap { overflow-x: auto; }
.channel-table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
.channel-table th, .channel-table td {
  text-align: left;
  padding: 0.2rem 0.4rem;
  border-bottom: 1px solid currentColor;
}
.channel-table td.handle { word-break: break-word; }
.empty { opacity: 0.7; font-style: italic; }
.gaps { margin: 0.6rem 0; }
.method-notes { opacity: 0.6; font-size: 0.85rem; }
.method-notes li { margin: 0.4rem 0; }
"""


def render_html(report: DeepReport) -> str:
    """Build the full digest document. Nothing here reaches the network."""

    body = "\n".join(
        (
            _header(report),
            _do_this_week(report.actions),
            _this_weeks_gaps(report.gaps),
            _your_posts(report.videos),
            _competitors(report.channels, report.patterns),
            _trends(report.rising, report.fading),
            _method_and_limits(report.method_notes),
        )
    )
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Weekly digest</title>\n"
        f"<style>{_STYLE}</style>\n"
        "</head>\n"
        f"<body>\n{body}\n</body>\n"
        "</html>\n"
    )


def _header(report: DeepReport) -> str:
    period = (
        f"{report.period_start.isoformat()} to {report.period_end.isoformat()}"
    )
    generated = report.generated_at.strftime("%Y-%m-%d %H:%M UTC")
    derived_label = (
        f"<br>{escape(report.derived_metrics_label)}"
        if report.derived_metrics_label
        else ""
    )
    return (
        "<h1>Weekly digest</h1>\n"
        f'<p class="meta">{escape(period)}<br>'
        f"Generated {escape(generated)}<br>"
        f"Baseline: {report.baseline_posts:,} measured posts{derived_label}</p>"
    )


def _do_this_week(actions: tuple[Finding, ...]) -> str:
    if not actions:
        return (
            "<h2>Do this week</h2>\n"
            '<p class="empty">Nothing cleared the evidence bar this week.</p>'
        )
    findings = "\n".join(_finding_block(finding) for finding in actions)
    return f"<h2>Do this week</h2>\n{findings}"


def _this_weeks_gaps(gaps: tuple[str, ...]) -> str:
    if not gaps:
        return ""
    items = "\n".join(f"<li>{escape(gap)}</li>" for gap in gaps)
    return f'<h2>This week\'s gaps</h2>\n<ul class="gaps">\n{items}\n</ul>'


def _your_posts(videos: tuple[VideoReview, ...]) -> str:
    if not videos:
        return (
            "<h2>Your posts</h2>\n"
            '<p class="empty">No posts were published in the period.</p>'
        )
    blocks = "\n".join(_video_block(video) for video in videos)
    return f"<h2>Your posts</h2>\n{blocks}"


def _competitors(
    channels: tuple[ChannelProfile, ...], patterns: tuple[PatternScore, ...]
) -> str:
    parts = ["<h2>Competitors</h2>"]
    if not channels:
        parts.append('<p class="empty">No competitor channels captured.</p>')
    else:
        rows = "\n".join(
            "<tr>"
            f'<td class="handle">{escape(channel.handle)}</td>'
            f"<td>{channel.subscribers:,}</td>"
            f"<td>{channel.videos}</td>"
            f"<td>{channel.median_duration:.0f}s</td>"
            f"<td>{channel.median_views:,.0f}</td>"
            "</tr>"
            for channel in channels
        )
        parts.append(
            '<div class="channel-table-wrap">\n'
            '<table class="channel-table">\n<tr>'
            "<th>Channel</th><th>Subs</th><th>Videos</th>"
            "<th>Median dur.</th><th>Median views</th></tr>\n"
            f"{rows}\n</table>\n</div>"
        )
    if not patterns:
        parts.append('<p class="empty">No patterns ranked highly enough to show.</p>')
    else:
        items = "\n".join(
            "<li>"
            f"<strong>{escape(display_name(pattern.kind, pattern.pattern))}</strong> "
            f"&mdash; {pattern.median_outperformance:.2f}x "
            f"({_plural(pattern.samples, 'sample')}, "
            f"{_plural(pattern.channels, 'channel')})"
            "</li>"
            for pattern in patterns
        )
        parts.append(f"<ol>\n{items}\n</ol>")
    return "\n".join(parts)


def _trends(rising: tuple[Finding, ...], fading: tuple[Finding, ...]) -> str:
    if not rising and not fading:
        return (
            "<h2>Trends</h2>\n"
            '<p class="empty">No pattern had enough uploads in both cohorts to '
            "show a direction.</p>"
        )
    parts = ["<h2>Trends</h2>"]
    if rising:
        parts.append("<h3>Rising</h3>")
        parts.extend(_finding_block(finding) for finding in rising)
    if fading:
        parts.append("<h3>Fading</h3>")
        parts.extend(_finding_block(finding) for finding in fading)
    return "\n".join(parts)


def _method_and_limits(method_notes: tuple[str, ...]) -> str:
    if not method_notes:
        return ""
    items = "\n".join(f"<li>{escape(note)}</li>" for note in method_notes)
    return f"<h2>Method and limits</h2>\n<ul class=\"method-notes\">\n{items}\n</ul>"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _finding_block(finding: Finding) -> str:
    thin_marker = (
        f'<div class="thin">Thin evidence: {_plural(finding.samples, "sample")}.</div>'
        if finding.thin
        else ""
    )
    return (
        '<div class="finding">'
        f'<div class="headline">{escape(finding.headline)}</div>'
        f'<div class="evidence">{escape(finding.evidence)}</div>'
        f'<div class="action">{escape(finding.action)}</div>'
        f"{thin_marker}"
        "</div>"
    )


def _video_block(video: VideoReview) -> str:
    numbers = [f"{video.views:,} views"]
    if video.retention is not None:
        retention = f"{video.retention:.0f}% retention"
        if video.retention_delta is not None:
            if abs(video.retention_delta) < 0.5:
                retention += " (about the same as your median)"
            else:
                sign = "+" if video.retention_delta >= 0 else ""
                retention += f" ({sign}{video.retention_delta:.0f} vs. median)"
        numbers.append(retention)
    if video.duration_seconds is not None:
        numbers.append(f"{video.duration_seconds:.0f}s")
    if video.origin_account:
        numbers.append(escape(video.origin_account))
    tips = "\n".join(_finding_block(tip) for tip in video.tips)
    return (
        '<div class="video">'
        f'<div class="title">{escape(video.title)}</div>'
        f'<div class="numbers">{" &middot; ".join(numbers)}</div>'
        f"{tips}"
        "</div>"
    )


__all__ = ["render_html"]
