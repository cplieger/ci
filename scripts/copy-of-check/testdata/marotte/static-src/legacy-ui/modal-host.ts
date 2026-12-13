// copy-of: @cplieger/ui@1.2.0-dev.7/src/primitives/modal-host.ts consts ruled: .kiro/steering/marotte-client.md "Module rules"

const openedAt = new WeakMap<HTMLDialogElement, number>();
// Observing a node again replaces its options, so OPEN_RECORDS must cover OWN_OPEN:
// a tracked dialog can also be the root of its tree.
const OWN_OPEN: MutationObserverInit = {
  attributes: true,
  attributeFilter: ["open"],
  attributeOldValue: true,
};
const OPEN_RECORDS: MutationObserverInit = { ...OWN_OPEN, subtree: true };
// Started at load, an import-time effect by design: an opening made before it
// is lost, since no platform API reports it later.
const additions = new MutationObserver(rank);
/** The open modals whose closing, reopening or removal uncovers what they hide, while
 *  `pendingClear` waits for that. */
const covering = new Set<HTMLDialogElement>();
// A modal removed from its tree leaves the top layer with no `open` record (HTML, the
// dialog removing steps), so the parent of each node on its path up to the document is
// watched. moveBefore() changes that path and keeps the modal in the top layer (DOM, the
// move algorithm), and its record lands on the old path, so each record walks it again.
const removals = new MutationObserver(() => {
  if (leftCovering()) {
    uncover();
    return;
  }
  for (const dialog of covering) {
    cover(dialog);
  }
});
/** The observed shadow roots, whose open dialogs `document` queries miss. */
const shadowRoots = new Set<WeakRef<ShadowRoot>>();
const observed = new WeakSet<Node>();
/** The dialogs trackOpens tracks, wherever they are now. */
const tracked = new Set<WeakRef<HTMLDialogElement>>();
const isTracked = new WeakSet<HTMLDialogElement>();
