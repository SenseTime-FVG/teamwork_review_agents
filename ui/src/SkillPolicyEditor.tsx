import { useState } from "react";
import { ChoiceCards, SingleChoiceCards } from "./ChoiceCards";
import { effectiveSkills } from "./skillPolicy";
import type { Agent, AgentSkillPolicies, Skill, SkillPolicy } from "./types";
import "./skillPolicy.css";

type SkillOptions = Record<string, Skill>;

// 三处策略使用同一组控件。切到“仅允许所选”时不擅自勾选任何 Skill。
export function SkillPolicyPicker(props: {
  title: string;
  description: string;
  policy: SkillPolicy;
  skills: SkillOptions;
  onChange: (policy: SkillPolicy) => void;
}) {
  const [selecting, setSelecting] = useState(false);
  const ids = Array.isArray(props.policy) ? props.policy : [];
  const mode = props.policy === "all" ? "all" : ids.length || selecting ? "selected" : "disabled";
  const options = Object.entries(props.skills).map(([value, skill]) => ({
    value, label: value, description: skill.path,
  }));
  return (
    <div className="skill-policy-picker">
      <SingleChoiceCards
        title={props.title}
        description={props.description}
        value={mode}
        options={[
          { value: "all", label: "全部", description: "允许已注册的全部 Skill，包含以后新增的 Skill。" },
          { value: "selected", label: "仅允许所选", description: "仅允许下方勾选的 Skill。", disabled: !options.length },
          { value: "disabled", label: "禁止所有", description: "此策略不允许任何 Skill。" },
        ]}
        onChange={(next) => {
          setSelecting(next === "selected");
          props.onChange(next === "all" ? "all" : next === "selected" ? ids : null);
        }}
      />
      {mode === "selected" && (
        <ChoiceCards
          title="允许的 Skill"
          description={ids.length ? "已选择 " + ids.length + " 项" : "尚未勾选，保存时按禁止所有处理。"}
          values={ids}
          options={options}
          onChange={(values) => { setSelecting(true); props.onChange(values); }}
        />
      )}
    </div>
  );
}

// 仓库详情和快速配置共用同一份独立配置及最终效果预览。
export function RepositorySkillEditor(props: {
  agents: Record<string, Agent>;
  skills: SkillOptions;
  policy: SkillPolicy;
  overrides: AgentSkillPolicies;
  onPolicyChange: (policy: SkillPolicy) => void;
  onOverridesChange: (overrides: AgentSkillPolicies) => void;
}) {
  const [adding, setAdding] = useState(false);
  const names = Object.keys(props.agents);
  const registered = Object.keys(props.skills);
  const remaining = names.filter((name) => !Object.hasOwn(props.overrides, name));
  const assigned = names.filter((name) => Object.hasOwn(props.overrides, name));

  function remove(name: string) {
    const next = { ...props.overrides };
    delete next[name];
    props.onOverridesChange(next);
  }

  return (
    <div className="repository-skills">
      <SkillPolicyPicker
        title="当前策略"
        description="适用于没有独立配置的 Agent，与其全局策略取交集。"
        policy={props.policy} skills={props.skills} onChange={props.onPolicyChange}
      />
      <div className="skill-overrides">
        <div className="skill-override-head">
          <div className="choice-title">
            <strong>Agent 独立 Skill 配置</strong>
            <p>独立策略直接生效，优先于仓库和 Agent 全局策略。删除后恢复交集。</p>
          </div>
          <button type="button" className="button secondary" disabled={!remaining.length}
            onClick={() => setAdding(!adding)}>{adding ? "取消" : "+ 添加 Agent"}</button>
        </div>
        {adding && remaining.length > 0 && (
          <select aria-label="选择独立配置的 Agent" autoFocus value="" onChange={(event) => {
            const name = event.target.value;
            if (!remaining.includes(name)) return;
            props.onOverridesChange({ ...props.overrides, [name]: null });
            setAdding(false);
          }}>
            <option value="" disabled>选择 Agent…</option>
            {remaining.map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
        )}
        {!assigned.length && !adding && (
          <div className="choice-empty">暂无独立配置，所有 Agent 使用仓库与全局策略的交集。</div>
        )}
        {assigned.map((name) => (
          <div className="skill-override" key={name}>
            <div className="skill-override-head">
              <strong>{name}</strong>
              <button type="button" className="button danger" aria-label={"删除 " + name + " 的独立配置"}
                onClick={() => remove(name)}>删除</button>
            </div>
            <SkillPolicyPicker
              title="独立策略" description="仅影响此 Agent 在本仓库中的运行。"
              policy={props.overrides[name]} skills={props.skills}
              onChange={(policy) => props.onOverridesChange({ ...props.overrides, [name]: policy })}
            />
          </div>
        ))}
      </div>
      {!!names.length && (
        <details className="skill-policy-preview">
          <summary>查看各 Agent 生效的 Skill</summary>
          <dl>
            {names.map((name) => {
              const ids = effectiveSkills(registered, props.policy, props.agents[name].skills ?? null, props.overrides, name);
              return <div key={name}><dt>{name}</dt><dd>{Object.hasOwn(props.overrides, name) ? "独立" : "交集"}</dd>
                <dd>{ids.join("、") || "无"}</dd></div>;
            })}
          </dl>
        </details>
      )}
    </div>
  );
}
