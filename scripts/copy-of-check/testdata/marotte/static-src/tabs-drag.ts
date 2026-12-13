// Twin of web-terminal-ui src/features/tabs/{index,strip}.ts; when changing drag
// behaviour or its constants, check the other app. Both judge a live drag's viewport
// against the PRESS-time frame, so a move a hold lifted across still ends the drag.
// marotte-only: a mouse drags on the pointer path (`MOUSE_DRAG`, `pointerDragActivation`'s mouse
// case) where the twin keeps native drag and drop; the drop targets over `#tab-sections` (another
// `data-drop` section's list or header, History's close); no press on a row in a `data-folded` list;
// `yieldDragToMenu`; and `caught-fling.ts`'s verdict, where the twin listens for a scroll during the press.

import { announce } from "./legacy-ui/announce.js";
import { caughtFling, watchForFlings } from "./caught-fling.js";

import type { ViewportBox } from "./viewport-frame.js";
import { onViewportChange, viewportBox, viewportMoved } from "./viewport-frame.js";

/** How long a press must hold, and how far it may stray meanwhile, to become a drag.
 *  A `holdMs` of 0 means no hold: travel past `slopPx` starts the drag. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts DragActivation ruled: .kiro/steering/marotte-client.md "Module rules"
interface DragActivation {
  readonly holdMs: number;
  readonly slopPx: number;
}

// 8px is Android's touch slop and bounds `context-hold.ts`'s touch hold as well; 150ms clears its
// 100ms tap window and wins the race against the platform long press. A mouse competes with no
// native pan, so a time gate there is pure latency.
// https://android.googlesource.com/platform/frameworks/base/+/refs/heads/main/core/java/android/view/ViewConfiguration.java
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts TOUCH_DRAG ruled: .kiro/steering/marotte-client.md "Module rules"
export const TOUCH_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts PEN_DRAG ruled: .kiro/steering/marotte-client.md "Module rules"
export const PEN_DRAG: DragActivation = { holdMs: 150, slopPx: 8 };
export const MOUSE_DRAG: DragActivation = { holdMs: 0, slopPx: 5 };

/** How long (ms) the pointer must have been un-moved before a position report at an
 *  unchanged position is believed as "stopped". A still pointer delivers no
 *  pointermove, so a live drag re-reports its last position on a tick of this
 *  length; `REORDER_REST_MS` is the net for a tick that gets starved. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_STILL_MS ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_STILL_MS = 50;

/** Fallback: commit the pending slot this long after the last MOVEMENT. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_REST_MS ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_REST_MS = 450;

/** Travel (px) along the strip's axis below which the pointer counts as still, so a
 *  resting hand's tremor does not keep pushing the slot out. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_MOVE_EPS_PX ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_MOVE_EPS_PX = 3;

/** The slide every displaced row takes. `translate`, never `transform`: a running
 *  CSS animation on `transform` (a row's entry) outranks the inline style. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_SHIFT_TRANS ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_SHIFT_TRANS = "translate 0.2s cubic-bezier(0.2, 0, 0, 1)";

/** When the inline slide comes off the rows and the stylesheet has them back. A
 *  margin past the transition rather than its end event, which an interrupted
 *  transition never fires. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_SETTLE_MS ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_SETTLE_MS = 300;

/** How long `.tab-slotted` stays on a row that just took the slot. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts REORDER_SLOT_FADE_MS ruled: .kiro/steering/marotte-client.md "Module rules"
export const REORDER_SLOT_FADE_MS = 300;

/** The activation rules for a `PointerEvent.pointerType`. An unknown type takes the
 *  touch rules, because hold-plus-slop can never hijack a scroll and distance-only
 *  can. */
export function pointerDragActivation(pointerType: string): DragActivation {
  switch (pointerType) {
    case "mouse":
      return MOUSE_DRAG;
    case "pen":
      return PEN_DRAG;
    default:
      return TOUCH_DRAG;
  }
}

/** Whether travel `(dx, dy)` from the press origin is past `rule`'s slop. ONE metric
 *  for the strip: the drag reads it, and so does `tabs.ts`'s tap guard, because two
 *  metrics could call one gesture both a reorder and an activation. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts exceedsSlop ruled: .kiro/steering/marotte-client.md "Module rules"
export function exceedsSlop(dx: number, dy: number, rule: DragActivation): boolean {
  return Math.hypot(dx, dy) > rule.slopPx;
}

/** The last position seen along the strip's axis, and when it last moved by more than
 *  REORDER_MOVE_EPS_PX. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts RestState ruled: .kiro/steering/marotte-client.md "Module rules"
interface RestState {
  at: number | null;
  movedAt: number;
}

/** Folds one position report into `rest` and answers whether the pointer has now been
 *  still for REORDER_STILL_MS. */
// copy-of: @cplieger/web-terminal-ui@9.1.0-dev.16/src/features/tabs/strip.ts noteRestSample ruled: .kiro/steering/marotte-client.md "Module rules"
export function noteRestSample(rest: RestState, pos: number, now: number): boolean {
  const moved = rest.at === null || Math.abs(pos - rest.at) > REORDER_MOVE_EPS_PX;
  rest.at = pos;
  if (moved) {
    rest.movedAt = now;
  }
  return !moved && now - rest.movedAt >= REORDER_STILL_MS;
}
