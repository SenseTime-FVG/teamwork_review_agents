import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";

// 变量名和来源共用对称的箭头，避免使用字符时箭头随字体基线偏移。
export function EnvironmentChevron() {
  return <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16"
    fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
    <path d="M4 6l4 4 4-4" />
  </svg>;
}

// 新增行只在选择或提交合法名称后写入草稿，手输时不限制为候选列表中的名称。
export function EnvironmentNameInput(props: {
  name: string;
  candidates: string[];
  onCommit: (name: string, focusValue: boolean) => boolean;
}) {
  const listId = useId();
  const input = useRef<HTMLInputElement>(null);
  const [value, setValue] = useState(props.name);
  const [open, setOpen] = useState(!props.name);
  const [active, setActive] = useState(-1);
  const [error, setError] = useState("");
  const query = value === props.name ? "" : value.trim().toLowerCase();
  const options = props.candidates.filter((item) => item.toLowerCase().includes(query));
  const current = options[active];

  // 向导只有正文可以滚动。展开或候选加载完成时露出菜单，同时保留输入框。
  useLayoutEffect(() => {
    const field = input.current;
    const body = field?.closest(".quick-setup-body");
    const menu = open && document.getElementById(listId);
    if (!field || !body || !menu) return;
    const bounds = body.getBoundingClientRect();
    const overflow = menu.getBoundingClientRect().bottom - bounds.bottom + 6;
    const room = field.getBoundingClientRect().top - bounds.top - 6;
    if (overflow > 0 && room > 0) body.scrollTop += Math.min(overflow, room);
  }, [open, listId, options.length]);

  useEffect(() => {
    if (open && current) document.getElementById(listId + "-" + current)?.scrollIntoView({ block: "nearest" });
  }, [open, current, listId]);

  function commit(next: string, focusValue = true) {
    setOpen(false);
    setActive(-1);
    next = next.trim();
    if (next === props.name) {
      setValue(props.name);
      setError("");
    } else {
      const valid = /^[A-Za-z][A-Za-z0-9_]*$/.test(next);
      if (valid && props.onCommit(next, focusValue)) return;
      // 已有行失焦时恢复实际名称，避免把未提交的名称误看成已修改。
      if (!focusValue && props.name) setValue(props.name);
      setError(valid ? "此变量已配置" : "变量名须以字母开头，只能包含字母、数字和下划线");
    }
  }

  return <div className="environment-name-input">
    <div className={`model-combobox ${open ? "open" : ""}`}>
      <input ref={input} className="mono" value={value} autoFocus={!props.name}
        role="combobox" aria-label={props.name ? `${props.name} 的变量名` : "新变量名"}
        aria-controls={listId} aria-expanded={open} aria-autocomplete="list"
        aria-activedescendant={open && current ? listId + "-" + current : undefined}
        aria-invalid={!!error} autoComplete="off" placeholder="输入或选择变量名"
        onFocus={() => { setOpen(true); setError(""); }} onClick={() => setOpen(true)}
        onChange={(event) => {
          setValue(event.target.value);
          setError("");
          setActive(-1);
          setOpen(true);
        }}
        onBlur={() => commit(value, false)}
        onKeyDown={(event) => {
          if (event.nativeEvent.isComposing) return;
          if (event.key === "Escape") {
            event.stopPropagation();
            setValue(props.name);
            setError("");
            setOpen(false);
            setActive(-1);
          } else if (event.key === "Enter") {
            event.preventDefault();
            commit((open && current) || value);
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            setOpen(true);
            if (options.length) setActive(event.key === "ArrowDown"
              ? (active + 1) % options.length : active <= 0 ? options.length - 1 : active - 1);
          }
        }} />
      <button type="button" className="environment-name-toggle" tabIndex={-1}
        aria-label={open ? "收起变量名候选" : "展开变量名候选"} aria-expanded={open} aria-controls={open ? listId : undefined}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => { input.current?.focus(); setOpen(!open); setActive(-1); }}>
        <EnvironmentChevron />
      </button>
      {open && <div className="model-combobox-options" id={listId} role="listbox" aria-label="可选变量名"
        onMouseDown={(event) => event.preventDefault()}>
        {options.map((item, index) => <button type="button" role="option" key={item} id={listId + "-" + item}
          className={`model-combobox-option ${index === active ? "active" : ""}`}
          aria-selected={index === active} tabIndex={-1} onClick={() => commit(item)}>
          <span className="mono">{item}</span>
        </button>)}
        {!options.length && <div className="model-combobox-empty">没有匹配的候选，可直接输入变量名</div>}
      </div>}
    </div>
    {error && <small role="alert" className="error-text">{error}</small>}
  </div>;
}
