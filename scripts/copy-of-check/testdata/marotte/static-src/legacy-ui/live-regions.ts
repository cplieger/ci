// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/live-regions.ts consts ruled: CONTRIBUTING.md "Kept copies"

import { el } from "@cplieger/reactive";
const mounts = new WeakMap<HTMLElement, Mount>();
/** The owner that never releases. */
const forLife = Symbol("live-region owner for the host's life");
