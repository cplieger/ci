// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/popover.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { untracked } from "@cplieger/reactive";
import { directFx, type Fx } from "./fx.js";
import {
  POPUP_KEYS,
  createPopupCore,
  normalizePopupKey,
  readOptions,
  type PopupConfig,
} from "./popup-core.js";
import type { PopupOptions } from "./popup-core.js";
const PLACEMENT_KEYS = [
  "placement",
  "align",
  "offset",
  "flip",
  "clamp",
  "matchAnchorWidth",
  "margin",
  "stretch",
] as const;
// The anchor is the trigger and is constructor-bound, so `trigger` is never read.
const POPOVER_KEYS = [...POPUP_KEYS.filter((k) => k !== "trigger"), ...PLACEMENT_KEYS];
