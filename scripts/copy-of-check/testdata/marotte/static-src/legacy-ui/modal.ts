// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/modal.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { el, untracked } from "@cplieger/reactive";
import { listenBackdrop } from "./dialog.js";
import { dialogEngine, type DialogEngine, type DialogFacet } from "./dialog-engine.js";
import { SUPERSEDED, ownedBinding } from "./owner.js";
import { _resetScrollLockForTest, flushScrollLock, holdScrollLock } from "./scroll-lock.js";
