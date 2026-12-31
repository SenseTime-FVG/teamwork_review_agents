import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { api } from "./api";
import { activeTemporaryModel } from "./contextWindow";
import { copySelection, localDeadline, remainingTime, validityPayload } from "./temporaryModel";
import type { ValidityMode } from "./temporaryModel";
import type { ConfigDocument, ModelSelection } from "./types";
import "./temporaryModel.css";

type Action = "set" | "extend" | "end";
export type TemporaryModelActions = {
  revision: string;
  locked: boolean;
  onEditing: (editing: boolean) => void;
  onSaved: (document: ConfigDocument, revision: string) => void;
};

type ModelLabel = { providerName: string; concrete: string };

type PanelProps = TemporaryModelActions & {
  document: ConfigDocument;
  resolveModel: (item: ModelSelection) => ModelLabel;
  renderSelection: (item: ModelSelection, change: (item: ModelSelection) => void) => ReactNode;
};

// 只在状态卡片上标记 Provider，模型名中的斜杠原样保留。
function StatusModel({ model }: { model: ModelLabel }) {
  return <><span className="temporary-provider-badge">{model.providerName}</span> {model.concrete}</>;
}

// 独立提交临时设置，常驻配置处于只读模式时也可以直接操作。
export function TemporaryModelPanel(props: PanelProps) {
  const runtime = props.document.runtime;
  const permanent = runtime.default_model ?? { provider: "codex-cli" };
  const temporary = runtime.temporary_model;
  const fallbacks = runtime.default_model_fallbacks ?? [];
  const [now, setNow] = useState(Date.now);
  const active = activeTemporaryModel(props.document, now);
  const currentModel = active && props.resolveModel(active);
  const permanentModel = props.resolveModel(permanent);
  const [action, setAction] = useState<Action | null>(null);
  const [source, setSource] = useState("");
  const [selection, setSelection] = useState<ModelSelection>(permanent);
  const [mode, setMode] = useState<ValidityMode>("hours");
  const [amount, setAmount] = useState("1");
  const [deadline, setDeadline] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const version = useRef(props.revision);
  const expiry = temporary ? Date.parse(temporary.expires_at) : 0;

  useEffect(() => {
    setNow(Date.now());
    if (expiry <= Date.now()) return;
    const timer = window.setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= expiry) window.clearInterval(timer);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [expiry]);

  useEffect(() => {
    if (!action) return;
    const element = dialog.current!;
    element.showModal();
    props.onEditing(true);
    return () => {
      element.close();
      props.onEditing(false);
    };
  }, [action, props.onEditing]);

  function open(next: Action) {
    // 记录打开对话框时的版本，避免并行保存后误改其他人的新配置。
    version.current = props.revision;
    setSelection(active ? copySelection(active) : { provider: permanent.provider });
    setSource("");
    setMode(active && next === "set" ? "deadline" : "hours");
    setDeadline(active ? localDeadline(active.expires_at) : "");
    setAmount("1");
    setError("");
    setAction(next);
  }

  async function submit() {
    if (busy || !action) return;
    setError("");
    setBusy(true);
    try {
      const validity = action === "end" ? {} : validityPayload(mode, amount, deadline, temporary?.expires_at);
      const result = await api<{ document: ConfigDocument; revision: string }>("/api/config/temporary-model", {
        method: "PUT",
        body: JSON.stringify({
          revision: version.current, action, ...validity,
          selection: action === "set" ? { ...selection, model: selection.model?.trim() || undefined } : undefined,
        }),
      });
      props.onSaved(result.document, result.revision);
      setAction(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "临时模型保存失败");
    } finally {
      setBusy(false);
    }
  }

  const title = action === "end" ? "立即结束临时模型" : action === "extend" ? "延长有效期"
    : active ? "修改临时全局模型" : "设置临时全局模型";
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  return <>
    <div className="section-title-row temporary-model-header">
      <div>
        <h2>全局默认模型</h2>
        <p>未指定模型的 Agent 继承全局首选。临时设置只影响新启动的运行。</p>
      </div>
      <div className="button-group">
        <button className="button secondary compact" type="button" disabled={props.locked} onClick={() => open("set")}>
          {active ? "修改临时模型" : "设置临时全局模型"}
        </button>
        {active && <button className="button secondary compact" type="button" disabled={props.locked} onClick={() => open("extend")}>延长有效期</button>}
        {temporary && expiry > now && <button className="button danger compact" type="button" disabled={props.locked} onClick={() => open("end")}>立即结束</button>}
      </div>
    </div>
    {props.locked && <p className="section-note">请先保存或取消当前编辑，再单独设置临时模型。</p>}
    {active && currentModel && <div className="temporary-model-status">
      <div><strong>临时全局模型生效中</strong><span>{remainingTime(expiry - now)}</span></div>
      <b><StatusModel model={currentModel} /></b>
      <small>截止于 {new Date(expiry).toLocaleString()}（{timezone}） · {active.provider === permanent.provider
        && currentModel.concrete === permanentModel.concrete
        ? "与常驻模型相同，回退时会跳过重复节点" : <>第一回退为 <StatusModel model={permanentModel} /></>}</small>
    </div>}
    {temporary && !active && <p className="section-note">
      {expiry <= now ? "临时模型已到期" : "临时模型的 Provider 已停用"}，当前使用常驻全局配置。
    </p>}
    {action && <dialog className="temporary-model-dialog" aria-labelledby="temporary-title" ref={dialog}
      onCancel={event => { event.preventDefault(); if (!busy) setAction(null); }}>
      <h2 id="temporary-title">{title}</h2>
      <fieldset className="config-editor-surface" disabled={busy}>
        {action === "set" && <>
          <label className="field"><span>模型来源</span>
            <select value={source} onChange={event => {
              const value = event.target.value;
              setSource(value);
              setSelection(value ? copySelection(fallbacks[Number(value)]) : { provider: permanent.provider });
            }}>
              <option value="">自定义模型</option>
              {fallbacks.map((item, index) => {
                const model = props.resolveModel(item);
                return <option key={index} value={index}
                  disabled={props.document.model_providers[item.provider]?.enabled === false}>
                  备用 {index + 1} · {model.providerName} / {model.concrete}
                </option>;
              })}
            </select>
          </label>
          {props.renderSelection(selection, setSelection)}
        </>}
        {action !== "end" && <div className="form-grid two temporary-model-validity">
          <label className="field"><span>{action === "extend" ? "延长方式" : "有效期"}</span>
            <select value={mode} onChange={event => setMode(event.target.value as ValidityMode)}>
              <option value="hours">按小时</option><option value="days">按天</option>
              {action === "set" && <option value="deadline">指定截止时间</option>}
            </select>
          </label>
          {mode === "deadline"
            ? <label className="field"><span>截止时间（{timezone}）</span>
                <input type="datetime-local" value={deadline} onChange={event => setDeadline(event.target.value)} />
              </label>
            : <label className="field"><span>{mode === "hours" ? "小时数" : "天数"}</span>
                <input type="number" min="1" step="1" value={amount} onChange={event => setAmount(event.target.value)} />
              </label>}
        </div>}
        <p className="section-note">{action === "end" ? "确认立即恢复常驻配置？正在运行的 Agent 会继续使用原模型链。"
          : action === "extend" ? `从原截止时间 ${new Date(expiry).toLocaleString()} 起延长。`
          : "保存后立即生效，到期自动恢复。选用备用模型不会改变原回退列表。"}</p>
        {error && <p className="temporary-model-error" role="alert">{error}</p>}
        <div className="button-group">
          <button type="button" className="button secondary" onClick={() => setAction(null)}>取消</button>
          <button type="button" className={`button ${action === "end" ? "danger" : "primary"}`} onClick={() => void submit()}>
            {busy ? "正在保存…" : action === "end" ? "确认结束" : action === "extend" ? "确认延长" : "保存并生效"}
          </button>
        </div>
      </fieldset>
    </dialog>}
  </>;
}
