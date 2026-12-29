import { useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";

// 仅在版本切换前记录当前标签页的导航位置，不持久化表单、配置或凭据。
type LocationKey = "tab" | "repository" | "agent" | "ruleKind" | "eventRule" | "scheduledRule" | "provider" | "scope"
  | "change" | "event" | "execution" | "repositoryCI" | "repositoryGit"
  | `diagnosis:${string}` | `agentTab:${string}` | `messageFilter:${string}` | `child:${string}`;
type LocationValue = string | null | { kind: "agent" | "preflight"; id: string }
  | { repository_id: string; number: number; snapshot_key: string } | { event_id: string };
type Locations = Partial<Record<LocationKey, LocationValue>>;
export type MessagePosition = {
  lastId: number;
  anchor?: { key: string; top: number };
  panels: Record<string, boolean>;
  scrolls: Record<string, number>;
};
type DrawerPosition = { key: string; top: number; logTop?: number; messages?: MessagePosition };
type ReturnPoint = {
  locations: Locations;
  drawers?: DrawerPosition[];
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

// 消息和 CI 日志共用同一个跟随阈值，避免重载改变用户的阅读模式。
export function followsLogEnd(log: HTMLElement) {
  return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
}

// 仅在更新前读取一次布局。键由界面固定前缀和数字日志 ID 组成，不读取消息正文。
function messagePosition(viewport: HTMLElement, following: boolean): MessagePosition | undefined {
  const position: MessagePosition = { lastId: Number(viewport.dataset.lastLogId ?? 0), panels: {}, scrolls: {} };
  if (!following) {
    const bounds = viewport.getBoundingClientRect();
    for (const entry of viewport.querySelectorAll<HTMLElement>("[data-message-anchor]")) {
      const rect = entry.getBoundingClientRect();
      if (rect.bottom > bounds.top && rect.top < bounds.bottom) {
        position.anchor = { key: entry.dataset.messageAnchor!, top: rect.top - bounds.top };
        break;
      }
    }
  }
  // 只登记偏离默认展开状态的面板，以及实际滚动过的命令、输出和原始记录。
  for (const panel of viewport.querySelectorAll<HTMLElement>("[data-message-panel]")) {
    position.panels[panel.dataset.messagePanel!] = panel instanceof HTMLDetailsElement
      ? panel.open : panel.getAttribute("aria-expanded") === "true";
  }
  for (const part of viewport.querySelectorAll<HTMLElement>("[data-message-scroll]")) {
    if (part.scrollTop) position.scrolls[part.dataset.messageScroll!] = part.scrollTop;
  }
  // 只跟随末尾且没有需要恢复的展开项时，沿用正常首屏加载和日志订阅。
  if (following && !Object.keys(position.panels).length && !Object.keys(position.scrolls).length) return;
  return position;
}

// 首次渲染已经按保存的展开状态创建内容。先恢复内部滚动，再按消息相对位置校正列表。
export function restoreMessagePosition(viewport: HTMLElement, saved?: MessagePosition, logTop?: number) {
  if (saved) {
    for (const part of viewport.querySelectorAll<HTMLElement>("[data-message-scroll]")) {
      const top = saved.scrolls[part.dataset.messageScroll!];
      if (top != null) part.scrollTop = top;
    }
  }
  if (logTop == null) {
    viewport.scrollTop = viewport.scrollHeight;
    return;
  }
  if (saved?.anchor) {
    for (const entry of viewport.querySelectorAll<HTMLElement>("[data-message-anchor]")) {
      if (entry.dataset.messageAnchor !== saved.anchor.key) continue;
      const top = entry.getBoundingClientRect().top - viewport.getBoundingClientRect().top;
      viewport.scrollTop += top - saved.anchor.top;
      return;
    }
  }
  // 旧版记录没有消息标识，日志窗口移动后也可能找不到原记录。
  viewport.scrollTop = logTop;
}

// 只记录可恢复抽屉的位置。已经跟随日志末尾时，新页面直接跟随最新输出。
function drawerPositions(): DrawerPosition[] {
  return Array.from(document.querySelectorAll<HTMLElement>("[data-update-drawer]"), drawer => {
    const log = drawer.querySelector<HTMLElement>(".run-message-viewport, .preflight-live-output");
    const following = !log || followsLogEnd(log);
    return {
      key: drawer.dataset.updateDrawer!,
      top: drawer.querySelector(".run-drawer-body")?.scrollTop ?? 0,
      logTop: following ? undefined : log.scrollTop,
      messages: log?.matches(".run-message-viewport") ? messagePosition(log, following) : undefined,
    };
  });
}

export function reloadWithLocation(target?: string) {
  const next: ReturnPoint = {
    locations, drawers: drawerPositions(), target, source: version, time: Date.now(),
    page: window.scrollY, main: document.querySelector("main")?.scrollTop ?? 0,
  };
  history.replaceState({ ...history.state, teamworkUpdate: next }, "");
  window.location.reload();
}

// 页面仍自行持有导航状态，只有当前挂载的菜单和详情参与下次恢复。
export function usePageLocation<T extends LocationValue>(key: LocationKey, initial: T) {
  const state = useState<T>(() => restoring ? (point?.locations[key] ?? initial) as T : initial);
  const [value] = state;
  useLayoutEffect(() => {
    // 列表行还包含标题、错误信息等业务内容，只允许标识字段进入页面历史。
    if (value === null || typeof value === "string") {
      locations[key] = value;
    } else if ("event_id" in value) {
      locations[key] = { event_id: value.event_id };
    } else if ("snapshot_key" in value) {
      locations[key] = { repository_id: value.repository_id, number: value.number, snapshot_key: value.snapshot_key };
    } else {
      locations[key] = { kind: value.kind, id: value.id };
    }
    return () => { delete locations[key]; };
  }, [key, value]);
  return state;
}

// 先在挂载时接收一次性位置，再等本层接口返回。轮询、切换页签和重新打开不能重复定位。
export function useDrawerPosition(key: string, ready: boolean) {
  const ref = useRef<HTMLElement>(null);
  const pending = useRef(restoring ? point?.drawers?.find(item => item.key === key) : undefined);
  useLayoutEffect(() => {
    const saved = pending.current;
    const drawer = ref.current;
    if (!saved) return;
    const clear = () => { pending.current = undefined; };
    if (!drawer || saved.key !== key) return clear();
    if (ready) {
      const body = drawer.querySelector(".run-drawer-body");
      if (body) body.scrollTop = saved.top;
      clear();
      return;
    }
    const events = ["wheel", "touchstart", "pointerdown", "keydown"];
    for (const event of events) drawer.addEventListener(event, clear);
    return () => { for (const event of events) drawer.removeEventListener(event, clear); };
  }, [key, ready]);
  return {
    attributes: { ref, "data-update-drawer": key },
    logTop: pending.current?.logTop,
    messages: pending.current?.messages,
  };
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
