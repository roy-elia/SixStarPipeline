/**
 * The channel's fire ramp.
 *
 * Lives apart from any one component because the cinematic intro title and the
 * sign-off tag both wear it, and a second copy would drift the first time
 * either was tuned.
 */
export const PALE = "#FFEFB0";
export const GOLD_HI = "#FFD978";
export const GOLD = "#F5A623";
export const ORANGE = "#FF6A00";
export const RED = "#E8341C";
export const DEEP = "#7A1500";

/**
 * The ramp as a vertical text fill: pale gold at the top burning down to red.
 * Paint it with `background-clip: text` over a transparent colour.
 *
 * Declared in ramp order above rather than alphabetically, because the order
 * is the design — reading the constants top to bottom is reading the gradient.
 * DEEP sits outside it, as the extrude under the type rather than a stop in it.
 */
export const FIRE_TEXT_GRADIENT =
  `linear-gradient(180deg, ${PALE} 0%, ${GOLD_HI} 20%, ${GOLD} 50%,` +
  ` ${ORANGE} 84%, ${RED} 100%)`;

/**
 * The plate laid under the sign-off tag when it is standing in for a removed
 * source mark.
 *
 * Black rather than anything from the ramp above: it is furniture, not
 * decoration, and it has to read as the same nothing the contain-fit letterbox
 * bars already are. A branded slab would announce that something was covered.
 */
export const PLATE = "#000000";
