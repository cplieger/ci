// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/popup-core.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { untracked } from "@cplieger/reactive";
import { isContextPressRelease } from "./context-press.js";
import type { Fx } from "./fx.js";
import { topmostOpenDialog } from "./modal-host.js";
import { createDriver, ownedBinding, type Driver } from "./owner.js";
import { watchSettle } from "./transition.js";
export const POPUP_KEYS = [
  "trigger",
  "closeOnOutside",
  "closeOnEscape",
  "isolateEscape",
  "group",
  "initialFocus",
  "returnFocus",
  "haspopup",
  "onOpen",
  "onClose",
] as const;
const groups = new Map<string, Set<Member>>();
