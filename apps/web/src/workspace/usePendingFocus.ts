import { useCallback, useEffect, useRef } from "react";

import type { CancelFocus } from "./focus";

/**
 * Remembers a component's latest focus transition and cancels it if the component unmounts before
 * it runs, so a pending retry cannot focus a matching element in a tree mounted afterwards (#234).
 * Only unmount cancels: re-renders and dependency changes leave the pending transition alone.
 */
export function usePendingFocus(): (cancel: CancelFocus) => void {
  const pending = useRef<CancelFocus | null>(null);
  useEffect(() => {
    const slot = pending;
    return () => {
      slot.current?.();
      slot.current = null;
    };
  }, []);
  return useCallback((cancel: CancelFocus) => {
    pending.current = cancel;
  }, []);
}
