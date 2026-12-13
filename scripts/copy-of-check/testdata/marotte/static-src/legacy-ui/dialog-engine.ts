// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/dialog-engine.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import type { Fx } from "./fx.js";
import { keepRegions } from "./live-regions.js";
import { trackOpens } from "./modal-host.js";
import { type SUPERSEDED, createDriver } from "./owner.js";
import { type FocusPlace, type Press, lastPress, placesOf, standInFor } from "./scripted-focus.js";
import { watchSettle } from "./transition.js";
const engines = new WeakMap<HTMLDialogElement, DialogEngine>();
/** Each engine's own call under way, told of every `beforetoggle` of its dialog as the
 *  dispatch starts. */
const starts = new WeakMap<HTMLDialogElement, (e: ToggleEvent) => void>();
const startRoots = new WeakSet<ShadowRoot>();
