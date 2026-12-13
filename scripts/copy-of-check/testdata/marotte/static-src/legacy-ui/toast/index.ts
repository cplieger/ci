// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/toast/index.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

import { ToastEngine } from "./engine.js";
import type { ToastLevel, ToastOptions, ToastRetry } from "./engine.js";
import { createToastView } from "./view.js";
import type { ToastHandle } from "./view.js";
/** Default shared toaster (built lazily on first use; lives for the app's
 *  lifetime — never dispose it). */
export const toast: Toaster = {
  show: (message, opts) => getSingleton().show(message, opts),
  info: (message) => getSingleton().info(message),
  success: (message) => getSingleton().success(message),
  error: (message, retry) => getSingleton().error(message, retry),
  clear: (): void => {
    getSingleton().clear();
  },
  dispose: (): void => {
    getSingleton().dispose();
  },
};
