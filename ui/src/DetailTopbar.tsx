import { createContext, useContext, useLayoutEffect, useRef, useState } from "react";
import type { RefObject } from "react";
import { createPortal } from "react-dom";

// 详情页保留自己的草稿和操作回调，只把导航和常用操作渲染到固定栏。
type DetailSlots = {
  heading: HTMLDivElement | null;
  actions: HTMLDivElement | null;
  setBackButton: (button: HTMLButtonElement | null) => void;
  mainRef: RefObject<HTMLElement | null>;
  detailOpen: boolean;
};

export const DetailNavigation = createContext<DetailSlots | null>(null);

function useDetailSlots() {
  const slots = useContext(DetailNavigation);
  if (!slots) throw new Error("详情页缺少顶部导航");
  return slots;
}

export function useDetailNavigation(tab: string) {
  const [heading, setHeading] = useState<HTMLDivElement | null>(null);
  const [actions, setActions] = useState<HTMLDivElement | null>(null);
  const [backButton, setBackButton] = useState<HTMLButtonElement | null>(null);
  const mainRef = useRef<HTMLElement>(null);

  // 跨模块时从页首打开，列表位置由各个页面单独保管。
  useLayoutEffect(() => {
    window.scrollTo(0, 0);
    mainRef.current?.scrollTo(0, 0);
  }, [tab]);

  return {
    mainRef, setHeading, setActions, backButton,
    slots: { heading, actions, setBackButton, mainRef, detailOpen: !!backButton },
  };
}

// 每个列表独立保存位置，切换事件和定时规则时不会套用另一份列表的滚动距离。
export function useListPosition() {
  const { mainRef, detailOpen } = useDetailSlots();
  const position = useRef<{ page: number; main: number } | null>(null);
  useLayoutEffect(() => {
    // 返回按钮卸载后，仓库连接等列表上方的内容也已恢复，此时再定位。
    const restore = detailOpen ? null : position.current;
    window.scrollTo(0, restore?.page ?? 0);
    mainRef.current?.scrollTo(0, restore?.main ?? 0);
    if (!detailOpen) position.current = null;
  }, [detailOpen, mainRef]);

  // 在长列表被较短的详情替换前记录，避免浏览器提前截短滚动距离。
  return () => {
    position.current = { page: window.scrollY, main: mainRef.current?.scrollTop ?? 0 };
  };
}

type DetailTopbarProps = {
  kind: "仓库" | "Agent" | "规则" | "定时规则";
  name: string;
  creating: boolean;
  editing: boolean;
  saving: boolean;
  canSave: boolean;
  editBlockedReason?: string;
  migrating?: boolean;
  // 远端切换保留基础目录，和移动仓库目录分开提示。
  syncingRemote?: boolean;
  onBack: () => void;
  onEdit: () => void;
  onCancel: () => void;
  onSave: () => Promise<void>;
};

export function DetailTopbar(props: DetailTopbarProps) {
  const { heading, actions, setBackButton } = useDetailSlots();
  if (!heading || !actions) return null;
  const list = props.kind === "Agent" ? "Agent 列表" : props.kind + "列表";
  const item = props.kind === "Agent" ? " Agent" : props.kind === "定时规则" ? "规则" : props.kind;
  const name = props.name.trim() || "未命名" + item;
  const saveLabel = props.syncingRemote
    ? (props.saving ? "同步中…" : "保存并同步远端")
    : props.migrating
    ? (props.saving ? "迁移中…" : "保存并迁移")
    : (props.saving ? "保存中…" : "保存" + item);

  // 侧栏当前菜单复用此按钮，禁用状态、未保存确认和列表类型始终一致。
  return <>
    {createPortal(
      <div className="detail-breadcrumb">
        <button type="button" ref={setBackButton} className="agent-detail-back" aria-label={props.kind === "Agent" ? "返回 Agent 列表" : "返回" + list}
          disabled={props.saving} onClick={props.onBack}>
          <span aria-hidden="true">←</span>{list}
        </button>
        <span className="detail-divider" aria-hidden="true">/</span>
        <h1 title={name}>{name}</h1>
        <span className={`agent-detail-mode${props.editing ? " editing" : ""}`}>
          {props.creating ? "新建" : props.editing ? "编辑中" : "只读"}
        </span>
      </div>, heading,
    )}
    {createPortal(
      props.editing ? <>
        <button type="button" className="button secondary" disabled={props.saving} onClick={props.onCancel}>取消</button>
        <button type="button" className="button primary" disabled={!props.canSave || props.saving}
          onClick={() => { void props.onSave(); }}>{saveLabel}</button>
      </> : (
        <button type="button" className="button primary" disabled={!!props.editBlockedReason || props.saving}
          title={props.editBlockedReason} onClick={props.onEdit}>编辑{item}</button>
      ), actions,
    )}
  </>;
}
