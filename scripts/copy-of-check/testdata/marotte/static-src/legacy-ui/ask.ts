// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/ask.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { el, untracked } from "@cplieger/reactive";
import { listenBackdrop } from "./dialog.js";
import { dialogEngine, type DialogEngine, type DialogFacet } from "./dialog-engine.js";
import { asked } from "./ask-checks.js";
import { holdUnsaved, recheckUnsaved } from "../unsaved.js";
const INPUT_ID = "uip-ask-input";
const slots: Record<Shape, Slot | null> = { boolean: null, input: null };
