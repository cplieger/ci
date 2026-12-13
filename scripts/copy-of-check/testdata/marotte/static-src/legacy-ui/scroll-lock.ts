// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/scroll-lock.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import type { StyleProp } from "./fx.js";
import { createDriver, type Driver } from "./owner.js";
const PROPS: readonly LockProp[] = ["position", "top", "left", "right", "width", "overflow"];
/** Each holder's live state, read at every check. */
const holders = new Map<symbol, () => boolean>();
