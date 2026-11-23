export const ORIGINAL_ANALYSIS_FPS = 30;

export const originalAnalysisDurationInFrames = (seconds: number): number => {
  if (!Number.isFinite(seconds) || seconds < 60 || seconds > 90) {
    throw new Error("original analysis duration must be between 60 and 90 seconds");
  }
  return Math.round(seconds * ORIGINAL_ANALYSIS_FPS);
};
