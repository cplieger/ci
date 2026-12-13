// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/dialog.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { untracked } from "@cplieger/reactive";
import {
  dialogEngine,
  existingEngine,
  type DialogEngine,
  type DialogFacet,
} from "./dialog-engine.js";
import { SUPERSEDED, ownedBinding } from "./owner.js";
