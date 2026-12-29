import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

// 仅用于用户操作的临时提示，加载失败和运行状态告警由各自的数据源管理。
export function useOperationError(tab: string, backButton: HTMLButtonElement | null, setupOpen: boolean) {
  const [alert, setAlert] = useState<{ message: string } | null>(null);
  // 重新进入同一页也算新的一次访问，旧请求晚到时不能再显示或清除新页面的错误。
  const page = useMemo(() => Symbol(), [tab, backButton, setupOpen]);
  const activePage = useRef(page);
  useLayoutEffect(() => {
    activePage.current = page;
    setAlert(null);
  }, [page]);

  const report = useCallback((message: string) => {
    if (activePage.current === page) setAlert(message ? { message } : null);
  }, [page]);

  useEffect(() => {
    if (!alert) return;
    // 同一操作连续失败时也要重新计时，旧计时器只能清除它自己对应的提示。
    const timer = window.setTimeout(() => setAlert(current => current === alert ? null : current), 8000);
    return () => window.clearTimeout(timer);
  }, [alert]);

  return [alert?.message ?? "", report] as const;
}
