import { useLayoutEffect, useRef, useState } from "react";
import { inspectSkillDirectory, uploadSkillDirectory } from "./api";
import { Field } from "./Field";
import { newSkillDocument, saveSkillFile, SkillDirectoryPicker, SkillDocumentFields } from "./SkillAuthoring";
import { uniqueSkillId } from "./skillPolicy";
import type { ConfigDocument } from "./types";

const modes = [
  ["create", "新建 Skill", "创建并添加"],
  ["import", "从电脑导入文件夹", "导入并添加"],
  ["reference", "引用已有目录", "添加到草稿"],
] as const;

// 使用独立原生对话框，打开期间保留底层向导的表单、焦点位置和滚动位置。
export function SetupSkillDialog(props: {
  skills: ConfigDocument["skills"];
  onAdd: (id: string, path: string) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [mode, setMode] = useState<typeof modes[number]>(modes[0]);
  const [draft, setDraft] = useState(() => newSkillDocument(props.skills));
  const [files, setFiles] = useState<File[]>([]);
  const [path, setPath] = useState("");
  const [ids, setIds] = useState({ import: "", reference: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [source, , action] = mode;

  useLayoutEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  async function add() {
    if (busy) return;
    setError("");
    setBusy(true);
    try {
      if (source === "create") {
        const created = await saveSkillFile(draft, props.skills);
        props.onAdd(draft.configId.trim(), created.path);
        return;
      }
      // 先检查手填 ID，再写文件。未手填时从 SKILL.md 读取名称并生成唯一 ID。
      const id = ids[source].trim();
      if (id && Object.hasOwn(props.skills, id)) throw new Error(`配置 ID 已存在：${id}`);
      const skill = source === "import" ? await uploadSkillDirectory(files) : await inspectSkillDirectory(path.trim());
      if (!skill.valid) throw new Error(skill.error || "请检查目录中的 SKILL.md");
      props.onAdd(id || uniqueSkillId(props.skills, skill.name), skill.path);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "添加 Skill 失败");
    } finally {
      setBusy(false);
    }
  }

  return <dialog ref={dialog} className="quick-setup setup-add-skill" aria-labelledby="setup-add-skill-title"
    onCancel={(event) => {
      event.preventDefault();
      event.stopPropagation();
      if (!busy) props.onClose();
    }}>
    <header className="quick-setup-header">
      <h2 id="setup-add-skill-title">添加 Skill</h2>
      <button className="button secondary" type="button" onClick={props.onClose} disabled={busy}>取消</button>
    </header>
    <div className="quick-setup-body">
      <fieldset className="config-editor-surface" disabled={busy}>
        <div className="setup-skill-modes" role="group" aria-label="添加方式">
          {modes.map((option) => <button type="button" key={option[0]} aria-pressed={source === option[0]}
            onClick={() => { setMode(option); setError(""); }}>{option[1]}</button>)}
        </div>
        {source === "create" ? (
          <div className="skill-document-form">
            <SkillDocumentFields state={draft} onChange={setDraft} compact
              idHelp="仓库和 Agent 策略使用这个 ID 引用 Skill。" />
          </div>
        ) : (
          <div className="page-stack">
            {source === "import" ? (
              <div className="setup-skill-folder">
                <SkillDirectoryPicker label={files.length ? "重新选择文件夹" : "选择文件夹"} onSelect={setFiles} />
                <small>{files.length
                  ? `${files[0].webkitRelativePath.split("/")[0]} · ${files.length} 个文件`
                  : "请选择根目录包含 SKILL.md 的文件夹，脚本和资源会一起导入。"}</small>
              </div>
            ) : (
              <Field label="包含 SKILL.md 的服务端目录" value={path} onChange={setPath}
                placeholder="./skills/my-skill" help="可填写服务端绝对路径，或相对于 config.yaml 的路径。" />
            )}
            <Field label="配置 ID（可选）" value={ids[source]}
              onChange={(value) => setIds({ ...ids, [source]: value })} placeholder="留空时按 Skill 名称自动生成" />
          </div>
        )}
      </fieldset>
    </div>
    {error && <div className="alert error" role="alert">{error}</div>}
    <footer className="quick-setup-footer">
      <span>{source === "reference"
        ? "仅引用已有目录，完成配置时注册。"
        : "文件将立即保存在服务端。取消向导后，可在 SKILL 页的“已导入但未配置”中找回。"}</span>
      <button className="button primary" type="button" onClick={() => void add()}
        disabled={busy || (source === "import" && !files.length) || (source === "reference" && !path.trim())}>
        {busy ? "正在添加…" : action}
      </button>
    </footer>
  </dialog>;
}
