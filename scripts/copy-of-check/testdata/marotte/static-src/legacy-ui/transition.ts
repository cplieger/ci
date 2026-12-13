// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/transition.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

const SETTLE_FALLBACK_MS = 400;
/** Pending settles, keyed by element: the cancel that detaches one. A WeakMap
 *  so a settle armed against a node that is then dropped retains nothing. */
const inFlight = new WeakMap<HTMLElement, () => void>();
