// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/live-regions.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { el } from "@cplieger/reactive";
const mounts = new WeakMap<HTMLElement, Mount>();
/** The owner that never releases. */
const forLife = Symbol("live-region owner for the host's life");
