import { useRef } from "react";
import { createManagedSkill, updateManagedSkill } from "./api";
import { Field } from "./Field";
import { uniqueSkillId } from "./skillPolicy";
import type { ConfigDocument } from "./types";

type Skills = ConfigDocument["skills"];

export type SkillDocumentEditorState = {
  mode: "create" | "edit";
  configId: string;
  directory?: string;
  name: string;
  description: string;
  body: string;
};

// 向导传入已注册和本次待注册的合集，连续新建时自动避开占用的 ID。
export function newSkillDocument(skills: Skills): SkillDocumentEditorState {
  return { mode: "create", configId: uniqueSkillId(skills), name: "", description: "", body: "" };
}

// 文件写入与配置注册分开，调用方只把返回的路径加入自己的配置草稿。
export async function saveSkillFile(state: SkillDocumentEditorState, skills: Skills) {
  const id = state.configId.trim();
  if (state.mode === "create") {
    if (!id) throw new Error("配置 ID 不能为空");
    if (Object.hasOwn(skills, id)) throw new Error(`配置 ID 已存在：${id}`);
  }
  const input = { name: state.name.trim(), description: state.description.trim(), body: state.body.trim() };
  if (!input.name || !input.description || !input.body) {
    throw new Error("Skill 名称、描述和操作说明都不能为空");
  }
  return state.mode === "create" ? createManagedSkill(input) : updateManagedSkill(state.directory!, input);
}

// 抽屉和向导共用同一套文档字段，弹窗只缩短文本框的初始高度。
export function SkillDocumentFields(props: {
  state: SkillDocumentEditorState;
  onChange: (state: SkillDocumentEditorState) => void;
  idHelp?: string;
  compact?: boolean;
}) {
  const editing = props.state.mode === "edit";
  return <>
    {!editing && (
      <Field
        label="配置 ID"
        value={props.state.configId}
        onChange={(configId) => props.onChange({ ...props.state, configId })}
        placeholder="例如 dependency-review"
        help={props.idHelp ?? "Teamwork 配置和 Agent 引用使用的稳定标识，创建后仍需保存页面配置。"}
      />
    )}
    {editing && props.state.configId && (
      <div className="skill-editor-context">
        <span>配置 ID</span>
        <code>{props.state.configId}</code>
        <small>这里直接保存 SKILL.md 内容，不会修改配置 ID，也不会被页面右上角“取消”回滚。</small>
      </div>
    )}
    <Field
      label="Skill 名称"
      value={props.state.name}
      onChange={(name) => props.onChange({ ...props.state, name })}
      placeholder="例如 dependency-review"
      help="写入 frontmatter 的 name，供 Codex 识别技能。"
    />
    <label className="field">
      <span>描述</span>
      <textarea
        rows={props.compact ? 2 : 4}
        value={props.state.description}
        placeholder="简要说明何时应使用这个 Skill，以及它能完成什么。"
        onChange={(event) => props.onChange({ ...props.state, description: event.target.value })}
      />
      <small>Codex 会根据描述发现和匹配 Skill。</small>
    </label>
    <label className="field skill-body-field">
      <span>操作说明（Markdown 正文）</span>
      <textarea
        className="mono"
        rows={props.compact ? 8 : 22}
        value={props.state.body}
        placeholder={"# 技能说明\n\n写清执行步骤、输入输出和边界。"}
        onChange={(event) => props.onChange({ ...props.state, body: event.target.value })}
      />
      <small>保存时会保留已有的其他 frontmatter 字段，以及 scripts、references、assets 等目录资源。</small>
    </label>
  </>;
}

// 保留浏览器提供的目录相对路径，重置选择器以便修正后重选同一文件夹。
export function SkillDirectoryPicker(props: {
  label: string;
  disabled?: boolean;
  onSelect: (files: File[]) => void;
}) {
  const picker = useRef<HTMLInputElement>(null);
  return <>
    <button type="button" className="button secondary" disabled={props.disabled}
      onClick={() => picker.current?.click()}>{props.label}</button>
    <input type="file" multiple hidden disabled={props.disabled}
      ref={(input) => {
        picker.current = input;
        input?.setAttribute("webkitdirectory", "");
        input?.setAttribute("directory", "");
      }}
      onChange={(event) => {
        const files = Array.from(event.target.files ?? []);
        if (files.length) props.onSelect(files);
        event.target.value = "";
      }} />
  </>;
}
