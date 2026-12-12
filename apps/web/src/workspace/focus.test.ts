import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { captureFocusIntent, focusAsApplication, focusOnNextFrame } from "./focus";

describe("focusOnNextFrame", () => {
  const frames: FrameRequestCallback[] = [];
  const flush = () => frames.splice(0).forEach((frame) => frame(0));
  const element = (tag: string) => document.body.appendChild(document.createElement(tag));
  let heading: HTMLElement;

  beforeEach(() => {
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((frame) => frames.push(frame));
    heading = element("h2");
    heading.tabIndex = -1;
  });

  afterEach(() => {
    vi.restoreAllMocks();
    frames.length = 0;
    document.body.replaceChildren();
  });

  it("moves focus when nothing else has claimed it", () => {
    focusOnNextFrame(() => heading);
    flush();
    expect(heading).toHaveFocus();
  });

  it("moves focus from the control that asked for the move", () => {
    const button = element("button");
    button.focus();
    focusOnNextFrame(() => heading);
    flush();
    expect(heading).toHaveFocus();
  });

  it("allows an application-controlled focus transition while rendering", () => {
    const toggle = element("button");
    const link = element("a");
    toggle.focus();
    focusOnNextFrame(() => heading);
    focusAsApplication(link);
    flush();
    expect(heading).toHaveFocus();
  });

  it("allows render focus on a script-only landmark while the destination becomes ready", () => {
    const main = element("main");
    main.tabIndex = -1;
    focusOnNextFrame(() => heading);
    main.focus();
    flush();
    expect(heading).toHaveFocus();
  });

  it("ignores interaction events from a disabled control that cannot claim focus", () => {
    const button = element("button") as HTMLButtonElement;
    button.disabled = true;
    focusOnNextFrame(() => heading);
    button.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
    flush();
    expect(heading).toHaveFocus();
  });

  it("leaves focus alone after a user or assistive technology moves it", () => {
    const button = element("button");
    const composer = element("textarea");
    button.focus();
    focusOnNextFrame(() => heading);
    composer.focus();
    flush();
    expect(composer).toHaveFocus();
  });

  it("leaves focus alone when the person moved before an async move became due", () => {
    const button = element("button");
    const composer = element("textarea");
    button.focus();
    const intent = captureFocusIntent();
    composer.focus();
    focusOnNextFrame(() => heading, intent);
    flush();
    expect(composer).toHaveFocus();
  });

  it("does not interrupt typing before a delayed frame", () => {
    const composer = element("textarea");
    composer.focus();
    focusOnNextFrame(() => heading);
    composer.dispatchEvent(new KeyboardEvent("keydown", { key: "W", bubbles: true }));
    flush();
    expect(composer).toHaveFocus();
  });

  it("does not interrupt pasting before a delayed frame", () => {
    const composer = element("textarea");
    composer.focus();
    focusOnNextFrame(() => heading);
    composer.dispatchEvent(new Event("paste", { bubbles: true }));
    flush();
    expect(composer).toHaveFocus();
  });

  it("does not interrupt a user tabbing to another interactive control", () => {
    const first = element("button");
    const second = element("button");
    first.focus();
    focusOnNextFrame(() => heading);
    first.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true }));
    second.focus();
    flush();
    expect(second).toHaveFocus();
  });

  it("only runs the newest repeated or overtaking transition", () => {
    const first = element("h2");
    const second = element("h2");
    first.tabIndex = -1;
    second.tabIndex = -1;
    focusOnNextFrame(() => first);
    focusOnNextFrame(() => second);
    flush();
    expect(first).not.toHaveFocus();
    expect(second).toHaveFocus();
  });

  it("reaches a target that renders after the first frame (#234)", () => {
    const late = document.createElement("h2");
    late.tabIndex = -1;
    focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    flush(); // the frame runs before React has committed the heading
    late.id = "late-heading";
    document.body.appendChild(late);
    flush();
    expect(late).toHaveFocus();
  });

  it("does not focus a late target after the user acts first (#234)", () => {
    const late = document.createElement("h2");
    late.tabIndex = -1;
    const composer = element("textarea");
    focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    flush();
    composer.focus();
    composer.dispatchEvent(new KeyboardEvent("keydown", { key: "W", bubbles: true }));
    late.id = "late-heading";
    document.body.appendChild(late);
    flush();
    expect(composer).toHaveFocus();
  });

  it("lets a newer transition overtake one still waiting for its target (#234)", () => {
    const late = document.createElement("h2");
    late.tabIndex = -1;
    focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    flush();
    focusOnNextFrame(() => heading);
    late.id = "late-heading";
    document.body.appendChild(late);
    flush();
    expect(heading).toHaveFocus();
  });

  it("never lets a superseded transition steal focus once its target renders later (#234)", () => {
    const late = document.createElement("h2");
    late.tabIndex = -1;
    focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    flush(); // the first transition's target has not rendered yet
    focusOnNextFrame(() => heading);
    flush(); // the newer transition places focus
    expect(heading).toHaveFocus();
    late.id = "late-heading";
    document.body.appendChild(late);
    for (let frame = 0; frame < 40 && frames.length > 0; frame += 1) flush();
    expect(heading).toHaveFocus();
    expect(frames).toHaveLength(0);
  });

  it("stops a pending retry its owner cancels, even when the target renders later (#234)", () => {
    const late = document.createElement("h2");
    late.tabIndex = -1;
    const cancel = focusOnNextFrame(() => document.querySelector<HTMLElement>("#late-heading"));
    flush(); // the target has not rendered, so a retry is pending
    cancel();
    late.id = "late-heading";
    document.body.appendChild(late);
    for (let frame = 0; frame < 40 && frames.length > 0; frame += 1) flush();
    expect(late).not.toHaveFocus();
    expect(frames).toHaveLength(0);
  });

  it("cancelling an overtaken transition leaves the newer one alone (#234)", () => {
    const cancelOlder = focusOnNextFrame(() => null);
    focusOnNextFrame(() => heading);
    cancelOlder();
    flush();
    expect(heading).toHaveFocus();
  });

  it("stops looking for a target that never renders (#234)", () => {
    focusOnNextFrame(() => null);
    for (let frame = 0; frame < 100 && frames.length > 0; frame += 1) flush();
    expect(frames).toHaveLength(0);
  });

  it("tolerates a target that no longer exists", () => {
    focusOnNextFrame(() => null);
    expect(flush).not.toThrow();
  });
});
