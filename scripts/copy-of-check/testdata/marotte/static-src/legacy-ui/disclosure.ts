// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/disclosure.ts consts ruled: CONTRIBUTING.md "Kept copies"

import { untracked } from "@cplieger/reactive";
import type { Fx } from "./fx.js";
import { createDriver, ownedBinding } from "./owner.js";
import { watchSettle } from "./transition.js";
