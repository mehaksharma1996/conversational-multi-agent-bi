export interface FocusIntent {
  readonly revision: number;
}

/** Cancels one scheduled focus transition; a no-op once it has run, been overtaken or cancelled. */
export type CancelFocus = () => void;

let intentRevision = 0;
let transitionRevision = 0;
let applicationFocusDepth = 0;
// About half a second at 60 Hz: long enough for a deferred React commit, short enough that a
// transition whose target never renders cannot move focus much later.
const MAX_TARGET_FRAMES = 30;

// Focus itself is an intent signal, including focus moved through a screen reader. Pointer, keyboard,
// and editing events also invalidate a pending transition before their eventual focus/input effects.
if (typeof document !== "undefined") {
  const recordIntent = () => {
    intentRevision += 1;
  };
  const recordUsableIntent = (event: Event) => {
    const target = event.target;
    if (target instanceof HTMLElement && target.matches(":disabled")) return;
    recordIntent();
  };
  const recordFocusIntent = (event: FocusEvent) => {
    const target = event.target;
    if (
      applicationFocusDepth === 0 &&
      target instanceof HTMLElement &&
      target.tabIndex >= 0
    ) recordIntent();
  };
  document.addEventListener("focusin", recordFocusIntent, true);
  for (const event of ["pointerdown", "keydown", "beforeinput", "paste"]) {
    document.addEventListener(event, recordUsableIntent, true);
  }
}

/** Captures the user-interaction boundary that a later focus transition belongs to. */
export function captureFocusIntent(): FocusIntent {
  return { revision: intentRevision };
}

/** Moves focus while identifying it as application-managed rather than a new user intent. */
export function focusAsApplication(target: HTMLElement | null | undefined): void {
  if (!target) return;
  applicationFocusDepth += 1;
  try {
    target.focus();
  } finally {
    applicationFocusDepth -= 1;
  }
}

/**
 * Moves focus on the next frame if the same user intent still owns the transition. A late frame must
 * not interrupt typing, pasting, Tab navigation, pointer use, or focus on an interactive control.
 * Script-only landmarks/headings and known application-managed focus may change while rendering
 * without cancelling the destination.
 * A newer scheduled transition overtakes an older one, so stale callbacks cannot reclaim focus.
 * The returned function cancels this transition only (for example when its owner unmounts); a newer
 * transition scheduled by anyone else is unaffected.
 */
export function focusOnNextFrame(
  target: () => HTMLElement | null | undefined,
  intent: FocusIntent = captureFocusIntent(),
): CancelFocus {
  const transition = ++transitionRevision;
  let frames = 0;
  let cancelled = false;
  let frame = 0;
  const attempt = () => {
    if (cancelled || transition !== transitionRevision || intent.revision !== intentRevision) return;
    const element = target();
    if (element) {
      focusAsApplication(element);
      return;
    }
    // A frame can run before React commits the target (the scheduler renders in its own task), so
    // keep looking for a bounded number of frames while the same transition and intent own focus.
    frames += 1;
    if (frames < MAX_TARGET_FRAMES) frame = window.requestAnimationFrame(attempt);
  };
  frame = window.requestAnimationFrame(attempt);
  return () => {
    cancelled = true;
    window.cancelAnimationFrame(frame);
  };
}
