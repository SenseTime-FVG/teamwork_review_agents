export type OverviewRefreshState = {
  busy: boolean;
  error: string;
  disconnected?: boolean;
};

// 仅后台明确通知重启才开始等待。各表独立恢复，状态接口先恢复时不闪出旧的网络错误。
export const RESTART_TIMEOUT_MS = 30_000;
export type OverviewReconnect = "idle" | "waiting" | "timeout";

export function reconnectState(
  current: OverviewReconnect, restarting: boolean, refreshes: OverviewRefreshState[],
): OverviewReconnect {
  if (current === "idle") return restarting ? "waiting" : "idle";
  return restarting || refreshes.some(state => state.disconnected) ? current : "idle";
}

// 只合并断连提示，接口返回的认证、参数和业务错误仍在各自区域展示。
export function visibleRefresh(state: OverviewRefreshState, reconnect: OverviewReconnect) {
  return reconnect !== "idle" && state.disconnected ? { ...state, error: "" } : state;
}

export function createOverviewRefresher<T>(
  load: (path: string) => Promise<T>,
  accept: (result: T) => void,
  publish: (state: OverviewRefreshState) => void,
) {
  let scope: string | undefined;
  let generation = 0;
  let pending: Promise<void> | null = null;
  let state: OverviewRefreshState = { busy: false, error: "" };

  const update = (next: OverviewRefreshState) => {
    state = next;
    publish(next);
  };
  const invalidate = () => {
    // 筛选或分页改变时立即隔离旧响应，包括迟到的错误及按钮收尾。
    generation++;
    scope = undefined;
    pending = null;
    update({ busy: false, error: "" });
  };

  return {
    invalidate,
    refresh(path: string, manual = false): Promise<void> {
      if (scope !== path) invalidate();
      scope = path;
      // 同范围的轮询、手动点击共用请求，慢响应不会被三秒轮询不断作废。
      // 手动重试期间仍保留断连标记，直至请求确实恢复。
      if (manual) update({ ...state, busy: true, error: "" });
      if (pending) return pending;
      const request = ++generation;
      pending = Promise.resolve().then(() => load(path)).then((result) => {
        if (generation !== request) return;
        accept(result);
        update({ busy: state.busy, error: "" });
      }).catch((reason: unknown) => {
        if (generation !== request) return;
        // 只识别请求层标注的断连，渲染或解析数据时的异常仍正常报错。
        update({
          busy: state.busy,
          error: reason instanceof Error ? reason.message : "请求失败，请稍后重试",
          ...(reason instanceof Error && reason.name === "NetworkError" ? { disconnected: true } : {}),
        });
      }).finally(() => {
        if (generation !== request) return;
        pending = null;
        update({ ...state, busy: false });
      });
      return pending;
    },
  };
}
