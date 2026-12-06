import { useLayoutEffect, useRef } from "react";

interface ScrollSnapshot {
  height: number;
  top: number;
}

/**
 * Keep the reader's place when older messages are prepended.
 *
 * The caller captures the scroll container's height before requesting an older
 * page (`begin`); when the message list changes, the growth is added to
 * `scrollTop`, so the message that was at the top stays visually fixed.
 */
export function useThreadScrollAnchor<T extends HTMLElement>(revision: unknown) {
  const scrollRef = useRef<T>(null);
  const pending = useRef<ScrollSnapshot | null>(null);

  const begin = () => {
    const element = scrollRef.current;
    if (element) pending.current = { height: element.scrollHeight, top: element.scrollTop };
  };

  const cancel = () => {
    pending.current = null;
  };

  useLayoutEffect(() => {
    const element = scrollRef.current;
    const snapshot = pending.current;
    if (!element || !snapshot) return;
    element.scrollTop = snapshot.top + (element.scrollHeight - snapshot.height);
    pending.current = null;
  }, [revision]);

  return { scrollRef, begin, cancel };
}
