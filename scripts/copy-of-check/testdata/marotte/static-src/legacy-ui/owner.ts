// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/owner.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { createRoot, untracked } from "@cplieger/reactive";
import { fxAt, type Fx } from "./fx.js";
/** Returned by `consult` when the state moved or the driver was released while the guard ran. */
export const SUPERSEDED: unique symbol = Symbol("superseded");
/** Thrown by a pass's checks and caught only by the drive or act that made that pass. */
const STALE: Error = Object.freeze(new Error("@cplieger/ui: stale pass"));
/** A restart needs app code to change the state again inside this driver's own
 *  calls, so this many in one drive is a loop the app made; React bounds the
 *  same mechanism at 50 (NESTED_UPDATE_LIMIT in react-reconciler's ReactFiberWorkLoop.js). */
const RESTART_LIMIT = 50;
