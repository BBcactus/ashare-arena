import { useCallback, useEffect, useRef, useState } from "react";

/**
 * 横向滚动条的溢出状态（I33）。
 *
 * 用来给 chip 条 / 日期条加边缘渐隐：只在左右真的还有内容时提示，
 * 不改变原有 `overflow-x-auto` 滚动语义，也不接管滚动位置。
 */
export function useHorizontalOverflow<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [edges, setEdges] = useState({ atStart: true, atEnd: true });

  const measure = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const atStart = el.scrollLeft <= 1;
    const atEnd = el.scrollLeft + el.clientWidth >= el.scrollWidth - 1;
    setEdges((prev) =>
      prev.atStart === atStart && prev.atEnd === atEnd ? prev : { atStart, atEnd }
    );
  }, []);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => {
      el.removeEventListener("scroll", measure);
      observer.disconnect();
    };
  }, [measure]);

  return { ref, ...edges, overflowing: !(edges.atStart && edges.atEnd) };
}
