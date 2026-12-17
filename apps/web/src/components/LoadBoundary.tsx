import { Component, type ReactNode } from "react";

import { StatusBanner } from "./StatusBanner";

interface LoadBoundaryProps {
  /** Rendered instead of the children once they fail to load or render. */
  fallback: ReactNode;
  children: ReactNode;
}

/**
 * Keeps a failure inside one part of the workbench. Without it, a lazily loaded chunk that cannot be
 * fetched (a lost connection, or a deployment that replaced the file) unmounts the whole application
 * and leaves a blank page.
 */
export class LoadBoundary extends Component<LoadBoundaryProps, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/**
 * The failure stated where the part would have been. The browser keeps a failed module import for
 * the life of the page, so reloading is the only retry; the text says what a reload loses.
 */
export function LoadFailure({ what }: { what: string }) {
  return (
    <StatusBanner kind="error">
      <strong>{what} could not be loaded.</strong> The rest of the workbench still works. Reload the
      page to try again; unsent work, such as a typed question or selected files, is not kept.
      <button className="button button--link" type="button" onClick={() => window.location.reload()}>
        Reload page
      </button>
    </StatusBanner>
  );
}
