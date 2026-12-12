import { render } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { focusOnNextFrame } from "./focus";
import { usePendingFocus } from "./usePendingFocus";

// Schedules focus to a selector target on mount, as App does for headings that render later.
function Scheduler({ track, revision = 0 }: { track: boolean; revision?: number }) {
  const trackFocus = usePendingFocus();
  useEffect(() => {
    if (revision > 0) return; // a later render must not reschedule or cancel
    const cancel = focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    if (track) trackFocus(cancel);
  }, [track, revision, trackFocus]);
  return <p>scheduler</p>;
}

function LateHeading() {
  return (
    <h2 id="late-heading" tabIndex={-1}>
      Later tree
    </h2>
  );
}

describe("usePendingFocus", () => {
  const frames: FrameRequestCallback[] = [];
  const flush = () => frames.splice(0).forEach((frame) => frame(0));
  const flushAll = () => {
    for (let frame = 0; frame < 40 && frames.length > 0; frame += 1) flush();
  };

  beforeEach(() => {
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((frame) => frames.push(frame));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    frames.length = 0;
  });

  it("control: an untracked retry focuses a matching element mounted after its owner unmounted", () => {
    const owner = render(<Scheduler track={false} />);
    flush(); // the target is not rendered yet, so a retry is pending
    owner.unmount();
    const later = render(<LateHeading />);
    flushAll();
    expect(later.getByRole("heading", { name: "Later tree" })).toHaveFocus();
    later.unmount();
  });

  it("cancels the pending retry when its owner unmounts, so a later tree keeps focus (#234)", () => {
    const owner = render(<Scheduler track />);
    flush();
    owner.unmount();
    const later = render(<LateHeading />);
    flushAll();
    expect(later.getByRole("heading", { name: "Later tree" })).not.toHaveFocus();
    expect(frames).toHaveLength(0);
    later.unmount();
  });

  it("does not cancel on a re-render; the transition still reaches its target", () => {
    const view = render(
      <>
        <Scheduler track />
        {null}
      </>,
    );
    flush();
    view.rerender(
      <>
        <Scheduler track revision={1} />
        <LateHeading />
      </>,
    );
    flushAll();
    expect(view.getByRole("heading", { name: "Later tree" })).toHaveFocus();
    view.unmount();
  });
});
