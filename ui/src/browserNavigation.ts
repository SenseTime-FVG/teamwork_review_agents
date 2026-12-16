import { useLayoutEffect, useState } from "react";
import type { RefObject } from "react";

// 仅在版本切换前记录当前标签页的导航位置，不持久化表单、配置或凭据。
type LocationKey = "tab" | "repository" | "agent" | "ruleKind" | "eventRule" | "scheduledRule" | "provider" | "scope";
type Locations = Partial<Record<LocationKey, string | null>>;
type ReturnPoint = {
  locations: Locations;
  page: number;
  main: number;
  target?: string;
  source?: string;
  time: number;
};

const locations: Locations = {};
const version = document.querySelector<HTMLMetaElement>('meta[name="teamwork-ui-version"]')?.content;
const point: ReturnPoint | undefined = history.state?.teamworkUpdate;
let restoring = !!point && Date.now() - point.time < 60_000;
if (point) {
  // 只在这一次更新时恢复，后续主动刷新沿用原有行为。
  const { teamworkUpdate: _consumed, ...other } = history.state;
  history.replaceState(other, "");
}

// 开发服务器使用 Vite 热更新，只有正式构建才会有版本标识。
export function pendingBuild(remote?: string | null) {
  if (!remote || !version || remote === version) return null;
  // 入口被代理缓存或多台服务暂时不一致时，阻止连续自动重载。
  const repeated = !!point?.target && (
    point.target === remote || (point.source === remote && Date.now() - point.time < 60_000)
  );
  return { target: remote, repeated };
}

export function reloadWithLocation(target?: string) {
  const next: ReturnPoint = {
    locations, target, source: version, time: Date.now(),
    page: window.scrollY, main: document.querySelector("main")?.scrollTop ?? 0,
  };
  history.replaceState({ ...history.state, teamworkUpdate: next }, "");
  window.location.reload();
}

// 页面仍自行持有导航状态，只有当前挂载的菜单和详情参与下次恢复。
export function usePageLocation<T extends string | null>(key: LocationKey, initial: T) {
  const state = useState<T>(() => restoring ? (point?.locations[key] ?? initial) as T : initial);
  const [value] = state;
  useLayoutEffect(() => {
    locations[key] = value;
    return () => { delete locations[key]; };
  }, [key, value]);
  return state;
}

export function useRestorePosition(ready: boolean, main: RefObject<HTMLElement | null>) {
  useLayoutEffect(() => {
    if (!ready || !restoring || !point) return;
    restoring = false;
    // 等详情顶栏和异步列表完成布局。用户开始滚动时立即交还控制。
    const restore = () => {
      window.scrollTo(0, point.page);
      main.current?.scrollTo(0, point.main);
    };
    const observer = new ResizeObserver(restore);
    if (main.current) observer.observe(main.current);
    const frame = requestAnimationFrame(restore);
    const stop = () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      clearTimeout(timer);
      for (const event of events) window.removeEventListener(event, stop);
    };
    const timer = window.setTimeout(stop, 2500);
    const events = ["wheel", "touchstart", "pointerdown", "keydown"];
    for (const event of events) window.addEventListener(event, stop);
    return stop;
  }, [ready, main]);
}
