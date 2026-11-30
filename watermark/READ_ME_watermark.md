# AlcarazAttack watermark — final

## Files

    AlcarazAttack_watermark_ALPHA.mov      ProRes 4444 + alpha, 1215x2160, 60fps, 286 frames (4.77s)
                                           (47 MB master, kept outside the repository)
    AlcarazAttack_watermark_preview.mp4    920x280 preview of the band, CRF 14
    AlcarazAttack_watermark.comp           the Fusion composition, portable copy
    awm4/                                  the 286 source PNGs (RGBA) — keep as master

Everything else — six old .comp backups, the old 1080 frames, the
resolution-test renders, the old preview and the helper scripts — is in
_to_delete/. Drag that folder to the Trash.

To reopen the composition later: Fusion page -> right-click the node
graph -> Paste Settings, or File > Import Fusion Composition, and point
it at AlcarazAttack_watermark.comp.

Drop the .mov on a track above your edit. It carries straight alpha, so
no keying, no blend mode.

## How to place it

Scale to 42–45% of frame width. In Resolve that is Zoom 0.62 on the
Transform. Below about 31% the outline phase stops being readable —
0.58 is the hard floor.

## About resolution — read this before asking for "4K"

DaVinci Resolve **Free** hard-caps render height at 2160 px. I proved it
with a sweep of single-frame renders:

    1215 x 2160   OK
    2160 x 2160   OK
    3840 x 2160   OK
    1440 x 2560   FAILS  "Invalid argument"
    2160 x 3840   FAILS  "Invalid argument"

So true portrait 4K (2160x3840) is Resolve Studio only. 1215x2160 is the
largest canvas this 9:16 comp can render in the Free version, and it is
what the master now uses.

That is not a quality problem in practice: the watermark is scaled DOWN
to ~45% when you place it, so on a 1080x1920 delivery the wordmark is
still oversampled. The "low quality" you saw earlier was the old preview
file — 1560x420 h264, a tiny compressed strip — not the watermark itself.

If you ever need a genuinely huge master: either move to Resolve Studio,
or the comp can be re-tuned onto a 3840x2160 landscape canvas with the
lockup filling the width (~3.5x more pixels on the wordmark). That is a
full re-tune of every normalised coordinate, not a settings change.

## What changed in this pass

- Timeline / comp canvas 1080x1920 -> 1215x2160
- Text_outline.Thickness2  0.028 -> 0.048   (outline was too thin to read)
- Text_MadeBy  Bold -> ExtraBold, Size 0.0376 -> 0.043
- Text_MadeBy.CharacterSpacing 0.93 -> 1.18
- Glow_MadeBy  XGlowSize 8, Gain 1.4, all Scales 1.0
  (2.4 blew MADE BY into a solid white blob — this was the actual bug)
- All glow sizes rescaled 1.125x for the larger canvas
- TmpSaver node deleted, comp and project saved

## Rebuilding the exports from awm4/

    ffmpeg -y -framerate 60 -start_number 0 -i awm4/wm_%04d.png \
      -c:v prores_ks -profile:v 4444 -pix_fmt yuva444p10le -alpha_bits 16 \
      -vendor apl0 AlcarazAttack_watermark_ALPHA.mov

## Cleanup

Old 1080 frames, the resolution-test renders and the old preview are in
_to_delete/ — drag that folder to the Trash when you're happy.


## How close is this to the sample?

Measured against the reference recording, normalised to wordmark cap height:

    phase timing        all 8 phase moments land on the same frame   EXACT
    bar height          3.04 x cap   (reference 3.02)                EXACT
    bar aspect          1:7.5        (reference 1:8.0)               6% off
    glow falloff        matched at +6 / +10 / +14 px                 close

Three differences remain, all of them known:

1. Colour. Orange instead of magenta - that was the brief.
2. Character count. ALCARAZATTACK is 13 characters, EXAMPLE_CREATOR_D is 6. At the
   same lockup width our letters are half as wide, so proportions tuned
   to the letters and proportions tuned to the whole lockup cannot both
   match. Bar and MADE BY are tuned to the letters.
3. Font. The sample uses a squared techno face (Eurostile / Good Times
   family). This is Unbounded ExtraBold - the closest match available
   without installing a new font.

One deliberate deviation: MADE BY is about 45% larger relative to the
wordmark than the sample, and the outline stroke is heavier. At 13
characters the sample-accurate weights were illegible at real playback
size. If you ever want sample-exact instead of legible:

    Text_outline.Thickness2 = 0.028
    Text_MadeBy.Size = 0.030, Style = "Bold"

## Font: Orbitron Black

The sample's face is the Good Times family (commercial, unobtainable here).
Orbitron is the closest match available and is what this build uses -
flat-topped A, straight-leg R, squared E, matching the sample's construction.
SIL Open Font License, free for commercial use. The .ttf files are in
Orbitron_font/ and must stay installed on the Mac for the comp to render.

Fitted so no other geometry had to move:

    Text_Solid.Size    0.0769      wordmark x 294-933  w 640  (was 639)
    Text_outline.Size  0.0769      centre 613.5        (was 613.0)
    Text_MadeBy.Size   0.0577      MADE BY  w 254      (identical)
    Text_MadeBy.CharacterSpacing 1.05

Against the sample, normalised to wordmark cap height:

    phase timing        all 8 beats land on the same frame     EXACT
    bar height          3.04 x cap   (sample 3.02)             EXACT
    MADE BY width       0.397 x wordmark  (sample 0.419)       close
    MADE BY centring    613.5 vs 613.5                         EXACT
    oblique             comp 0.280   (sample 0.266 measured)   close
    letterform          Orbitron vs Good Times                 close

Remaining difference is colour (orange, by choice) and the fact that
ALCARAZATTACK is 13 characters against the sample's 6.

## Everything else

_to_delete/ holds every earlier version - old comps, old exports, old
frame sequences, helper scripts. Drag it to the Trash. Nothing you are
keeping depends on anything inside it.
