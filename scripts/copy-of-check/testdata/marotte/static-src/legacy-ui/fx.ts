// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/fx.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { type Press, focusOptions, matchPlatformFocus } from "./scripted-focus.js";
/** The same diffs with no pass: nothing is checked and every throw propagates.
 *  Only the public `placeAnchored` uses it. */
export const directFx: Fx = fxAt({
  check: () => undefined,
  measured: () => undefined,
  collect: (error) => {
    throw error;
  },
});
