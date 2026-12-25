import { createContext, useCallback, useContext, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { api } from "./api";
import { pendingBuild, reloadWithLocation } from "./browserNavigation";
import { RESTART_TIMEOUT_MS } from "./overviewRefresh";
import type { ConfigDocument, RuntimeStatus } from "./types";
import type { OverviewReconnect } from "./overviewRefresh";

type Activity = "editing" | "saving";
type ConfigSnapshot = { revision: string; document: ConfigDocument; error?: string };
export const UpdateGuard = createContext<((kind: Activity) => () => void) | null>(null);

// 编辑器刚打开时就冻结基准版本，避免输入框尚未失焦、草稿尚未标脏时被替换。
export function useUpdateGuard(editing: boolean, saving: boolean) {
  const register = useContext(UpdateGuard);
  useLayoutEffect(() => {
    if (saving || editing) return register?.(saving ? "saving" : "editing");
  }, [register, editing, saving]);
}

export function useBrowserUpdates(options: {
  status: RuntimeStatus;
  reconnect: OverviewReconnect;
  revision: string;
  loading: boolean;
  tokenEditing: boolean;
  editing: boolean;
  saving: boolean;
  refresh: () => Promise<void>;
  receive: (document: ConfigDocument, revision: string) => void;
}) {
  const [activity, setActivity] = useState({ editing: 0, saving: 0 });
  const register = useCallback((kind: Activity) => {
    setActivity(counts => ({ ...counts, [kind]: counts[kind] + 1 }));
    return () => setActivity(counts => ({ ...counts, [kind]: counts[kind] - 1 }));
  }, []);
  const saving = options.saving || activity.saving > 0;
  const editing = options.editing || activity.editing > 0;
  const blockedByForm = saving || editing || options.loading;
  const blocked = blockedByForm || options.tokenEditing;
  const { status, revision, refresh, reconnect } = options;
  const remote = status.saved_config_revision ?? status.config_revision;
  const changed = Boolean(remote && revision && remote !== revision);
  const build = pendingBuild(status.ui_version);
  const [failure, setFailure] = useState("");
  const receive = useEffectEvent(options.receive);
  const request = useRef<AbortController | null>(null);

  useEffect(() => {
    // 切回窗口一般会同时触发两个事件，将同一轮唤醒合并为一次状态请求。
    let timer: number | undefined;
    const resume = () => {
      clearTimeout(timer);
      if (document.visibilityState === "visible") {
        timer = window.setTimeout(() => { void refresh().catch(() => undefined); }, 60);
      }
    };
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
    return () => {
      window.removeEventListener("focus", resume);
      document.removeEventListener("visibilitychange", resume);
      clearTimeout(timer);
    };
  }, [refresh]);

  // 跨版本、进入编辑或本地保存时废弃旧请求。同一版本轮询期间允许慢请求完成。
  useLayoutEffect(() => {
    setFailure("");
    return () => {
      request.current?.abort();
      request.current = null;
    };
  }, [revision, remote, blocked, status.ui_version]);

  const target = build?.target;
  const repeated = build?.repeated;
  useEffect(() => {
    // 自动交接期间继续轮询状态，等后台可用再刷新页面或同步配置。
    if (blocked || !revision || status.backend_update?.state === "restarting" || reconnect === "waiting") return;
    // 只有登记了恢复位置的只读详情可随版本重载，嵌套的确认框仍会阻止更新。
    if (target && !repeated && !document.querySelector('[role="dialog"]:not([data-update-drawer]), [role="alertdialog"]:not(dialog), dialog[open]')) {
      reloadWithLocation(target);
      return;
    }
    if (!changed || status.config_error || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    void api<ConfigSnapshot>("/api/config", { cache: "no-store", signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted) return;
        if (result.error || !result.revision || !result.document) throw new Error("配置暂不可用");
        setFailure("");
        if (result.revision !== revision) receive(result.document, result.revision);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailure("同步配置失败，已保留当前配置，稍后自动重试。");
      })
      .finally(() => {
        if (request.current === controller) request.current = null;
      });
  }, [status, revision, changed, blocked, target, repeated, reconnect]);

  function loadLatest() {
    if (saving) return;
    if (editing && !window.confirm("加载最新配置会放弃当前页面所有未保存的修改，确定继续吗？")) return;
    reloadWithLocation(target);
  }

  // 手动放弃编辑时才重建所有局部表单。普通配置同步始终在当前页面内完成。
  const messages = [
    reconnect === "waiting" && "后台正在更新，等待恢复连接。当前保留上次数据。",
    reconnect === "timeout" && `后台更新已超过 ${RESTART_TIMEOUT_MS / 1000} 秒，概览数据尚未恢复，仍在自动重试。`,
    target && repeated && "页面仍是旧版本，已暂停自动刷新。",
    target && !repeated && (editing || saving) && "发现新版界面，结束编辑后将自动更新。",
    changed && editing && !saving && "其他用户已更新配置，当前草稿已保留。",
    failure,
  ].filter(Boolean);
  const banner = messages.length > 0 ? (
    <div className="browser-update-notice" role={reconnect === "timeout" ? "alert" : "status"}>
      <span>{messages.join(" ")}</span>
      {!saving && (changed || repeated) && <button type="button" className="button secondary"
        onClick={loadLatest}>{changed ? "加载最新配置" : "重新加载界面"}</button>}
    </div>
  ) : null;
  return { register, blockedByForm, banner };
}
