export type FrameWindow = { start: number; duration: number };

/** Place a callout near mid-edit without sharing frames with branded overlays. */
export const analysisCalloutStartFrame = (
  totalFrames: number,
  calloutFrames: number,
  blocked: FrameWindow[],
): number | null => {
  const total = Math.max(1, Math.floor(totalFrames));
  const duration = Math.max(1, Math.min(total, Math.floor(calloutFrames)));
  const windows = blocked
    .map(({ start, duration: length }) => ({
      start: Math.max(0, Math.floor(start)),
      end: Math.min(total, Math.max(0, Math.floor(start + length))),
    }))
    .filter(({ start, end }) => end > start)
    .sort((a, b) => a.start - b.start);
  const gaps: Array<{ start: number; end: number }> = [];
  let cursor = 0;
  for (const window of windows) {
    if (window.start > cursor) gaps.push({ start: cursor, end: window.start });
    cursor = Math.max(cursor, window.end);
  }
  if (cursor < total) gaps.push({ start: cursor, end: total });
  const preferred = Math.floor((total - duration) * 0.5);
  const choices = gaps
    .filter((gap) => gap.end - gap.start >= duration)
    .map((gap) => {
      const start = Math.max(gap.start, Math.min(preferred, gap.end - duration));
      return { start, distance: Math.abs(start - preferred) };
    })
    // When two slots are equally close, use the later one: the viewer has then
    // seen more of the point before the edit asks them to interpret it.
    .sort((a, b) => a.distance - b.distance || b.start - a.start);
  return choices[0]?.start ?? null;
};
