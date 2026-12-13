// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/announce.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { acquireRegions, regionsOf } from "./live-regions.js";
import type { Politeness } from "./live-regions.js";
import { trackedModals, whenUncovered } from "./modal-host.js";
/** Gap (ms) between clearing the region and setting the new text: the
 *  empty-then-text change is what makes assistive tech re-announce identical
 *  text, and a microtask gap is too short for it to see two mutations. */
export const ANNOUNCE_DELAY_MS = 100;
/** Root mounts still held, oldest first; the newest one's host is the root. */
const roots: RootMount[] = [];
const pending = new Map<Politeness, ReturnType<typeof setTimeout>>();
/** The regions holding an announcement's text, emptied before a modal's close or
 *  removal uncovers them: a browser can read an alert region again when exposed
 *  (Chromium, ui/accessibility/ax_event_generator.cc OnIgnoredChanged). */
const written = new Set<HTMLElement>();
