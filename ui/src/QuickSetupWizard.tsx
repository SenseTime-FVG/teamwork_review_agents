import { useEffect, useRef, useState } from "react";
import type { ComponentType, ReactNode } from "react";
import { useUpdateGuard } from "./browserUpdates";
import { api } from "./api";
import type { AgentSkillPolicies, ConfigDocument, RepositoryPreflight, SkillPolicy } from "./types";
import { RepositorySkillEditor } from "./SkillPolicyEditor";
import { editSkillList, editSkillOverrides, policyLabel } from "./skillPolicy";
import { initialSetupRules, setupAgentEntries, setupAgents, setupPreflight, setupProvider, setupRuleDescription, setupRules, setupVariables } from "./quickSetup";
import type { RepositoryEnvironmentProps, RepositoryVariables } from "./repositoryEnvironment";
import { preflightError, type RepositoryPreflightProps } from "./repositoryPreflight";
import { SetupIntentInput } from "./SetupIntentInput";
import { SetupExitConfirmation } from "./SetupExitConfirmation";
import { SetupSkillDialog } from "./SetupSkillDialog";
import "./quickSetup.css";

type Summary = {
  repository_id: string; workspace: string; provider: string; project: string; token_env: string;
  rules: Array<{ name: string; kind: string; enabled: boolean; repositories: string[]; applies: boolean }>;
  allowed_skills: SkillPolicy;
  agent_skills: AgentSkillPolicies;
  preflight: { enabled: boolean; step_count: number; timeout_seconds: number; rules: string[] };
  environment_names: string[];
  agent_environment_names: Record<string, string[]>;
};
type Check = { name: string; ok: boolean; detail: string };
type Props = {
  updateNotice?: ReactNode;
  document: ConfigDocument; revision: string;
  EnvironmentEditor: ComponentType<RepositoryEnvironmentProps>;
  PreflightEditor: ComponentType<RepositoryPreflightProps>;
  onClose: () => void;
  onSaved: (document: ConfigDocument, revision: string) => void;
};
const steps = ["选择平台", "仓库与凭证", "选择规则", "配置 Skill", "配置环境变量", "本地 CI 门禁", "检查与完成"];

// 配置草稿只在内存中，取消时保留已创建或导入的文件，不保存 Token 或改写共享 Agent。
export function QuickSetupWizard(props: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [step, setStep] = useState(0);
  const [platform, setPlatform] = useState("github");
  const [kind, setKind] = useState("github");
  const [baseUrl, setBaseUrl] = useState("https://api.github.com");
  const [remote, setRemote] = useState("");
  const [existing, setExisting] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [tokenSource, setTokenSource] = useState("value");
  const [token, setToken] = useState("");
  const [systemVariable, setSystemVariable] = useState("GITHUB_TOKEN");
  const [showToken, setShowToken] = useState(false);
  const [connectionVersion, setConnectionVersion] = useState(0);
  const [confirmExit, setConfirmExit] = useState(false);
  const rules = setupRules(props.document);
  const [selected, setSelected] = useState(() => initialSetupRules(rules));
  const [policy, setPolicy] = useState<SkillPolicy>(null);
  const [assignments, setAssignments] = useState<AgentSkillPolicies>({});
  const [newSkills, setNewSkills] = useState<Record<string, string>>({});
  const [addingSkill, setAddingSkill] = useState(false);
  const [variables, setVariables] = useState<RepositoryVariables>({});
  // 没有编辑时直接回填已有仓库的门禁，前后翻页只保留当前目标的草稿。
  const [preflight, setPreflight] = useState<Required<RepositoryPreflight>>();
  const [summary, setSummary] = useState<Summary | null>(null);
  const [checks, setChecks] = useState<Check[] | null>(null);
  const [acceptFailedCheck, setAcceptFailedCheck] = useState(false);
  const [busy, setBusy] = useState(false);
  useUpdateGuard(true, busy);
  const [error, setError] = useState("");
  const agents = setupAgents(props.document, selected);
  const selectedAgents = setupAgentEntries(props.document.agents, agents);
  const repository = props.document.repositories.find(item => item.id === existing);
  const { id: provider, tokenName } = setupProvider(props.document, repository, kind, baseUrl);
  const environment = setupVariables(repository, variables, agents, tokenName);
  const ci = setupPreflight(props.document, selected, preflight);
  const skills = {
    ...props.document.skills,
    ...Object.fromEntries(Object.entries(newSkills).map(([id, path]) => [id, { path }])),
  };
  const pendingSkills = Object.entries(newSkills);

  useEffect(() => {
    dialog.current?.showModal();
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = previous; };
  }, []);

  // 离开检查页后清除旧结果，防止把其他地址或 Token 的成功结果用于新草稿。
  function changeStep(next: number) {
    setStep(next); setError(""); setSummary(null); setChecks(null); setAcceptFailedCheck(false);
    dialog.current?.querySelector(".quick-setup-body")?.scrollTo({ top: 0 });
  }

  function choosePlatform(value: string) {
    if (value === platform) return;
    setVariables({});
    setPreflight(undefined);
    setConnectionVersion((version) => version + 1); setShowToken(false);
    setPlatform(value); setExisting(""); setToken(""); setTokenSource("value");
    setRemote(""); setDisplayName(""); setSelected(initialSetupRules(rules)); setPolicy(null); setAssignments({}); setNewSkills({});
    setKind(value === "gitlab" ? "gitlab" : "github");
    setBaseUrl(value === "custom" ? "" : value === "gitlab" ? "https://gitlab.com/api/v4" : "https://api.github.com");
    setSystemVariable(value === "gitlab" ? "GITLAB_TOKEN" : "GITHUB_TOKEN");
  }

  function chooseRepository(id: string) {
    setVariables({});
    setPreflight(undefined);
    setConnectionVersion((version) => version + 1); setShowToken(false);
    setExisting(id); setSelected(initialSetupRules(rules, id || undefined)); setToken("");
    const repository = props.document.repositories.find((item) => item.id === id);
    if (!repository) {
      setRemote(""); setDisplayName(""); setTokenSource("value"); setPolicy(null); setAssignments({}); setNewSkills({});
      setSystemVariable(kind === "github" ? "GITHUB_TOKEN" : "GITLAB_TOKEN");
      return;
    }
    const provider = props.document.providers[repository.provider];
    const providerKind = String(provider.kind);
    setKind(providerKind); setBaseUrl(String(provider.base_url));
    setPlatform(provider.base_url === "https://api.github.com" ? "github" : provider.base_url === "https://gitlab.com/api/v4" ? "gitlab" : "custom");
    const host = new URL(String(provider.base_url)).hostname.replace(/^api\.github\.com$/, "github.com");
    setRemote(repository.clone_url || (/^[\w.-]+@|:\/\//.test(repository.project) ? repository.project : `https://${host}/${repository.project}.git`));
    setDisplayName(repository.display_name || repository.id); setTokenSource("existing");
    setSystemVariable(String(provider.token_env));
    // 保留原策略，不能把“全部”固化成当前列表，也不能将交集写为独立项。
    setPolicy(repository.allowed_skills ?? null);
    setAssignments(repository.agent_skills ?? {});
    setNewSkills({});
  }

  function requestBody() {
    return {
      revision: props.revision, kind, base_url: baseUrl, remote, display_name: displayName,
      existing_repository_id: existing || null, token_source: tokenSource,
      token: tokenSource === "value" ? token : "", token_system_variable: systemVariable,
      event_rules: rules.filter(({ key, kind }) => selected.includes(key) && kind === "event").map(({ rule }) => rule.name),
      scheduled_rules: rules.filter(({ key, kind }) => selected.includes(key) && kind === "scheduled").map(({ rule }) => rule.name),
      // 明确添加到草稿的目录统一注册，不借助“全部”改变授权范围。
      allowed_skills: policy, new_skills: newSkills, register_new_skills: pendingSkills.length > 0,
      agent_skills: setupAgentEntries(assignments, agents),
      ...environment.request,
      preflight: ci.request,
    };
  }

  async function preview() {
    // 长表单底部点击检查时也要看见错误提示。
    dialog.current?.querySelector(".quick-setup-body")?.scrollTo({ top: 0 });
    const invalid = preflightError(preflight);
    if (invalid) { setError(invalid); return; }
    setBusy(true); setError(""); setChecks(null); setAcceptFailedCheck(false);
    try {
      const result = await api<Summary>("/api/setup/preview", { method: "POST", body: JSON.stringify(requestBody()) });
      // 静态页面可能先于服务端更新，避免旧服务忽略新字段后显示已保存。
      if (!result.environment_names || !result.agent_environment_names) {
        throw new Error("当前服务尚未支持向导环境变量，请在服务更新后重新检查配置。");
      }
      if (!result.preflight) {
        throw new Error("当前服务尚未支持向导本地 CI 门禁，请在服务更新后重新检查配置。");
      }
      changeStep(6); setSummary(result);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "配置检查失败"); }
    finally { setBusy(false); }
  }

  async function checkConnection() {
    setBusy(true); setError(""); setAcceptFailedCheck(false);
    try {
      const result = await api<{ checks: Check[] }>("/api/setup/check", { method: "POST", body: JSON.stringify(requestBody()) });
      setChecks(result.checks);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "连接检查失败"); }
    finally { setBusy(false); }
  }

  async function complete() {
    setBusy(true); setError("");
    try {
      const result = await api<{ document: ConfigDocument; revision: string }>("/api/setup/complete", { method: "POST", body: JSON.stringify(requestBody()) });
      setToken(""); props.onSaved(result.document, result.revision);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "保存失败"); }
    finally { setBusy(false); }
  }

  function close() {
    if (!busy) setConfirmExit(true);
  }
  const connectionReady = Boolean(baseUrl.trim() && remote.trim() && (
    tokenSource === "existing" ? existing : tokenSource === "value" ? token.trim() : systemVariable.trim()
  ));
  const hasFailedCheck = checks?.some((check) => !check.ok);

  return <><dialog className="quick-setup" ref={dialog} aria-labelledby="quick-setup-title" onCancel={(event) => { event.preventDefault(); close(); }}>
    <header className="quick-setup-header"><div><span className="eyebrow">QUICK SETUP</span><h2 id="quick-setup-title">一键配置</h2><p>连接仓库，选择需要的规则，其余沿用现有配置。</p></div><button type="button" className="button secondary" disabled={busy} onClick={close}>取消</button></header>
    {props.updateNotice}
    <ol className="quick-setup-steps" aria-label="配置步骤">{steps.map((title, index) => <li key={title} aria-current={step === index ? "step" : undefined} className={step === index ? "active" : ""}><span>{index + 1}</span>{title}</li>)}</ol>
    <div className="quick-setup-body">
      {error && <div className="alert error" role="alert">{error}</div>}
      <fieldset disabled={busy} className="config-editor-surface">
        {step === 0 && <section className="page-stack"><h3>仓库托管在哪里？</h3><div className="quick-setup-platforms">{[["github", "GitHub", "github.com 上的仓库"], ["gitlab", "GitLab", "gitlab.com 上的仓库"], ["custom", "自定义", "自建 GitLab / GitHub Enterprise"]].map(([value, title, note]) => <button type="button" key={value} aria-pressed={platform === value} className={`quick-setup-choice ${platform === value ? "selected" : ""}`} onClick={() => choosePlatform(value)}><strong>{title}</strong><small>{note}</small></button>)}</div>
          {platform === "custom" && <div className="form-grid two"><label className="field"><span>平台类型</span><select value={kind} onChange={(event) => { setKind(event.target.value); setSystemVariable(event.target.value === "github" ? "GITHUB_TOKEN" : "GITLAB_TOKEN"); }}><option value="github">GitHub Enterprise</option><option value="gitlab">自建 GitLab</option></select></label><label className="field"><span>平台 API 地址</span><input value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} placeholder={kind === "github" ? "https://git.example.com/api/v3" : "https://git.example.com/api/v4"} /></label></div>}
          <p className="quick-setup-note">自定义仍需使用 GitHub 或 GitLab API，并非任意 Git 服务。不会修改全局模型或 Agent 的模型设置。</p>
        </section>}
        {step === 1 && <section className="page-stack"><h3>连接仓库</h3>
          <form className="page-stack" autoComplete="off" onSubmit={(event) => event.preventDefault()} aria-label="仓库信息">
          <label className="field"><span>配置目标</span><select value={existing} onChange={(event) => chooseRepository(event.target.value)}><option value="">添加新仓库</option>{props.document.repositories.map((repository) => <option key={repository.id} value={repository.id}>更新：{repository.display_name || repository.id}</option>)}</select></label>
          <div className="form-grid two"><label className="field"><span>仓库 HTTPS / SSH 地址</span><input name="repository-remote" value={remote} onChange={(event) => setRemote(event.target.value)} placeholder={kind === "github" ? "https://github.com/owner/repo.git" : "git@gitlab.com:group/project.git"} /></label><label className="field"><span>显示名称（可选）</span><SetupIntentInput key={`name-${connectionVersion}`} name="repository-display-name" autoComplete="off" value={displayName} onValueChange={setDisplayName} placeholder="留空使用项目名称" /></label></div>
          </form>
          <p className="quick-setup-note">API：{baseUrl}。{existing ? "更新会保留原仓库 ID、本地目录、启停状态和其他设置。" : "仓库 ID 和本地工作目录会自动生成，最后一步可查看。"}</p>
          <label className="field"><span>{tokenName} 凭证来源</span><select value={tokenSource} onChange={(event) => { setTokenSource(event.target.value); setToken(""); setShowToken(false); }}><option value="value">直接填写 Token</option><option value="system">引用宿主机环境变量</option>{existing && <option value="existing">保留当前仓库凭证</option>}</select></label>
          {tokenSource === "value" && <form autoComplete="on" onSubmit={(event) => event.preventDefault()} aria-label="平台凭据">
            {/* 独立账号字段承接密码管理器的用户名，不能把仓库显示名称当成账号。 */}
            <input type="text" name="platform-token-account" autoComplete="username" value={tokenName} readOnly hidden />
            <label className="field"><span>{tokenName}</span><div className="quick-setup-secret"><SetupIntentInput key={`token-${connectionVersion}`} name="platform-access-token" autoComplete="current-password" type={showToken ? "text" : "password"} value={token} onValueChange={setToken} placeholder="点击或开始输入 Token" /><button type="button" className="button secondary" aria-label={showToken ? "隐藏 Token" : "查看 Token 明文"} aria-pressed={showToken} onClick={() => setShowToken(!showToken)}><svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/>{showToken && <path d="m3 3 18 18"/>}</svg></button></div><small>固定值会写入本地 config.yaml，请保护配置文件；API 展示、日志与配置历史保持脱敏。避免明文落盘可选择宿主机环境变量。</small></label>
          </form>}
          {tokenSource === "system" && <label className="field"><span>宿主机变量名</span><input value={systemVariable} onChange={(event) => setSystemVariable(event.target.value)} /><small>变量必须存在于启动 Teamwork 服务的环境中，不是当前浏览器所在电脑的环境。</small></label>}
          <p className="quick-setup-note">新填凭证仅用于此仓库：Secret 开启、进程开启、Prompt 关闭。HTTPS Git 使用 Token；SSH 拉取仍需服务账号的 SSH 密钥和已确认的主机。gh / glab 仍需安装在服务端。</p>
        </section>}
        {step === 2 && <section className="page-stack"><h3>这个仓库启用哪些规则？</h3><p className="quick-setup-note">动态列出当前全部事件规则和定时规则。只改变当前仓库的适用关系，保留其他仓库原有行为。</p>
          {!rules.length && <div className="empty-state">当前没有配置规则。可以先接入仓库，之后在“触发规则”页添加。</div>}
          {rules.map((item) => <label className={`quick-setup-rule ${selected.includes(item.key) ? "selected" : ""}`} key={item.key}><input type="checkbox" checked={selected.includes(item.key)} onChange={(event) => setSelected(event.target.checked ? [...selected, item.key] : selected.filter((key) => key !== item.key))} /><div><strong>{item.rule.name}</strong><small>{item.kind === "event" ? "MR / PR 事件" : "定时"} · {setupRuleDescription(item)}</small><small>Agent：{item.rule.agents.join("、") || "未配置"}</small><small>原配置：{item.rule.enabled === false ? "已关闭" : "已启用"} · {item.rule.repositories?.length ? `指定仓库：${item.rule.repositories.join("、")}` : "全部仓库（包含未来新仓库）"}</small></div></label>)}
          <p className="quick-setup-note">原“全部仓库”规则取消勾选后，会改为只包含旧仓库的白名单。原关闭规则勾选后，只为当前仓库开启。没有适用仓库时关闭规则，避免空列表误变成全部。</p>
        </section>}
        {step === 3 && <section className="page-stack">
          <div className="setup-skill-heading">
            <h3>仓库 Skill 策略</h3>
            <button type="button" className="button secondary" aria-haspopup="dialog"
              onClick={() => setAddingSkill(true)}>+ 添加 Skill</button>
          </div>
          <p className="quick-setup-note">可单独配置所选规则的 Agent 和子 Agent。未参与这些规则的独立配置保持不变。</p>
          {!!pendingSkills.length && <div className="quick-setup-agent page-stack">
            <div>
              <strong>待注册 Skill（{pendingSkills.length}）</strong>
              <p className="quick-setup-note">完成配置时统一注册。使用“全部”的策略会自动包含新 Skill，其他仓库也适用。移除只影响本次草稿。</p>
            </div>
            {pendingSkills.map(([id, path]) => <div className="setup-pending-skill" key={id}>
              <label className="field"><span>{id}</span>
                <input value={path} onChange={(event) => setNewSkills({ ...newSkills, [id]: event.target.value })} />
              </label>
              <button type="button" className="button danger" aria-label={`移除待注册 Skill ${id}`} onClick={() => {
                // 同步清理仓库和独立策略中的引用，保留“全部”及“禁止所有”。
                const remaining = { ...newSkills };
                delete remaining[id];
                setNewSkills(remaining);
                setAssignments(editSkillOverrides(assignments, id));
                setPolicy(editSkillList(policy, id));
              }}>移除</button>
            </div>)}
          </div>}
          {!agents.length && <div className="empty-state">返回上一步选择规则后，可为 Agent 单独配置 Skill。</div>}
          {!Object.keys(skills).length && <div className="empty-state">尚无可选 Skill，点击“添加 Skill”即可新建、导入或引用已有目录。</div>}
          <RepositorySkillEditor
            agents={selectedAgents}
            skills={skills} policy={policy} overrides={assignments}
            onPolicyChange={setPolicy} onOverridesChange={setAssignments}
          />
        </section>}
        {step === 4 && <section className="setup-environment">
          <h3>仓库环境变量 <span>可选</span></h3>
          <p className="quick-setup-note">{agents.length
            ? "可为所选规则的 Agent 和子 Agent 单独配置变量，其他 Agent 的独立配置保持不变。"
            : "当前未选择关联 Agent 的规则，仍可配置仓库公共变量。"}无需修改时，直接点击“下一步”。</p>
          <props.EnvironmentEditor
            document={{ ...props.document, agents: selectedAgents, providers: provider ? props.document.providers
              : { ...props.document.providers, [provider]: { kind, token_env: tokenName } } }}
            repository={{ provider, ...environment.visible }}
            saved={repository?.agent_environment}
            managedCredential={{ name: tokenName, source: tokenSource === "existing" ? "保留当前凭证"
              : tokenSource === "system" ? "引用宿主机环境变量" : "固定值" }}
            onChange={patch => setVariables(environment.update(patch))}
          />
        </section>}
        {step === 5 && <section className="setup-preflight">
          <props.PreflightEditor
            platform={kind === "gitlab" ? "GitLab" : "GitHub"} agents={props.document.agents}
            value={preflight ?? repository?.preflight} onChange={value => { setPreflight(value); setError(""); }}
            ruleHint={<div className={`setup-preflight-rules${ci.rules.length ? "" : " warning"}`} role="status">
              <span>{ci.rules.length
                ? `已选择执行仓库 CI 的事件规则（${ci.rules.length}） · ${ci.rules.join("、")}`
                : "所选规则均未开启「执行仓库 CI」，保存后不会自动运行门禁。可返回第 3 步选择其他事件规则，或稍后在「触发规则」中设置。"}</span>
              <button type="button" className="button secondary compact" onClick={() => changeStep(2)}>返回选择规则</button>
            </div>}
          />
          <p className="quick-setup-note">此步可选。检查配置和连接时均不会执行 CI 命令。</p>
        </section>}
        {step === 6 && summary && <section className="page-stack"><h3>确认配置</h3><dl className="quick-setup-summary"><dt>仓库</dt><dd>{summary.project}</dd><dt>仓库 ID</dt><dd>{summary.repository_id}</dd><dt>本地目录</dt><dd>{summary.workspace}</dd><dt>平台连接</dt><dd>{summary.provider}</dd><dt>凭证变量</dt><dd>{summary.token_env} · {tokenSource === "existing" ? "保留原配置" : "Secret 开 / 进程开 / Prompt 关"}</dd>
            <dt>公共变量</dt><dd>{summary.environment_names.join("、") || "无其他公共变量"}</dd>
            <dt>Agent 独立变量</dt><dd>{Object.entries(summary.agent_environment_names).map(([name, names]) =>
              <div key={name}>{name} · {names.join("、")}</div>
            )}{!Object.keys(summary.agent_environment_names).length && "无"}</dd>
            <dt>本地 CI 门禁</dt><dd>{summary.preflight.enabled ? <>
              已启用 · {summary.preflight.step_count} 个步骤 · 总超时 {summary.preflight.timeout_seconds} 秒
              <small>{summary.preflight.rules.length ? `执行仓库 CI 的事件规则 · ${summary.preflight.rules.join("、")}`
                : "所选规则均未开启「执行仓库 CI」，不会自动运行门禁。"}</small>
            </> : "未启用"}</dd>
            <dt>模型</dt><dd>沿用 Agent 当前配置，未指定时继承全局默认。</dd><dt>仓库 Skill</dt><dd>{policyLabel(summary.allowed_skills)}</dd>
            {!!pendingSkills.length && <><dt>将注册的 Skill</dt><dd>{pendingSkills.map(([id]) => id).join("、")}</dd></>}
            <dt>Agent 独立 Skill</dt><dd>{Object.entries(summary.agent_skills).map(([name, value]) =>
              <div key={name}>{name} · {policyLabel(value)}</div>
            )}{!Object.keys(summary.agent_skills).length && "无"}</dd></dl>
          <h4>保存后的规则范围</h4>{summary.rules.map((rule) => <div className="quick-setup-rule" key={`${rule.kind}:${rule.name}`}><div><strong>{rule.name} · {rule.applies ? "本仓库启用" : "本仓库不启用"}</strong><small>{!rule.enabled ? "规则关闭，无适用仓库" : rule.repositories.length ? `白名单：${rule.repositories.map((id) => props.document.repositories.find((repo) => repo.id === id)?.display_name || id).join("、")}` : "全部仓库（包括未来新增仓库）"}</small></div></div>)}
          <button type="button" className="button secondary" onClick={() => void checkConnection()}>检查平台与 Git 连接</button>
          {!checks && <p className="quick-setup-note">连接尚未检测。检测只读取仓库和远端引用，不克隆、不发评论；不会测试推送或合并权限，也不启动模型。</p>}
          {checks?.map((check) => <div key={check.name} className={`alert ${check.ok ? "success" : "error"}`}>{check.name}：{check.detail}</div>)}
          {hasFailedCheck && <label className="quick-setup-rule"><input type="checkbox" checked={acceptFailedCheck} onChange={(event) => setAcceptFailedCheck(event.target.checked)} /><span>我了解连接检查未全部通过，仍按所选规则保存，稍后修复运行环境。</span></label>}
          <p className="quick-setup-note">完成后按上面的勾选结果生效，后台可能在下一次扫描或定时周期启动任务。本次保存不会额外启动 CI 或 Agent。首次扫描沿用已有设置。</p>
        </section>}
      </fieldset>
    </div>
    <footer className="quick-setup-footer">
      <span>{step + 1} / {steps.length}{busy ? " · 处理中…" : " · 尚未保存"}</span>
      <div className="button-group">
        <button type="button" className="button secondary" disabled={busy || step === 0} onClick={() => changeStep(step - 1)}>上一步</button>
        {step < 5 ? <button type="button" className="button primary" disabled={busy || (step === 0 && !baseUrl.trim()) || (step === 1 && !connectionReady)} onClick={() => changeStep(step + 1)}>下一步</button>
          : step === 5 ? <button type="button" className="button primary" disabled={busy} onClick={() => void preview()}>检查配置</button>
          : <button type="button" className="button primary" disabled={busy || !summary || Boolean(hasFailedCheck && !acceptFailedCheck)} onClick={() => void complete()}>完成配置</button>}
      </div>
    </footer>
  </dialog>
  {addingSkill && <SetupSkillDialog skills={skills} onClose={() => setAddingSkill(false)}
    onAdd={(id, path) => {
      setNewSkills((current) => ({ ...current, [id]: path }));
      setError("");
      setAddingSkill(false);
    }} />}
  {confirmExit && <SetupExitConfirmation onContinue={() => setConfirmExit(false)} onDiscard={() => {
    setToken(""); props.onClose();
  }} />}</>;
}
