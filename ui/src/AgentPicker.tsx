import { useId, useLayoutEffect, useRef, useState } from "react";
import { DropdownChevron } from "./DropdownChevron";
import "./agentPicker.css";

// 调用方提供当前区域尚未配置的 Agent，搜索文字不会写入配置。
export function AgentPicker(props: {
  label: string;
  names: string[];
  onSelect: (name: string) => void;
  onCancel: () => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const id = useId();
  const [open, setOpen] = useState(true);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(-1);
  const keyword = query.trim().toLowerCase();
  const matches = props.names.filter(name => name.toLowerCase().includes(keyword));
  const current = matches[active];

  // 以向导正文或页面可见区为边界。方向只随空间变化，输入时菜单不会上下跳动。
  useLayoutEffect(() => {
    const field = input.current;
    const list = menu.current;
    if (!open || !field || !list) return;
    const body = field.closest(".quick-setup-body");
    const header = document.querySelector(".topbar");
    const scroller = body ?? window;
    const maxHeight = 250;
    const margin = 16;
    const place = () => {
      const bounds = field.getBoundingClientRect();
      const area = body?.getBoundingClientRect();
      const above = bounds.top - (area?.top ?? header?.getBoundingClientRect().bottom ?? 0);
      const below = (area?.bottom ?? window.innerHeight) - bounds.bottom;
      const upward = below < maxHeight + margin && above > below;
      list.classList.toggle("above", upward);
      list.style.maxHeight = Math.min(maxHeight, Math.max(60, (upward ? above : below) - margin)) + "px";
    };
    place();
    window.addEventListener("resize", place);
    scroller.addEventListener("scroll", place);
    return () => {
      window.removeEventListener("resize", place);
      scroller.removeEventListener("scroll", place);
    };
  }, [open]);

  // 键盘移动时只滚动候选列表，避免外层页面跟着跳动。
  useLayoutEffect(() => {
    const list = menu.current;
    if (!list) return;
    const option = list.children[active] as HTMLElement | undefined;
    if (!option) list.scrollTop = 0;
    else if (option.offsetTop < list.scrollTop) list.scrollTop = option.offsetTop;
    else if (option.offsetTop + option.offsetHeight > list.scrollTop + list.clientHeight) {
      list.scrollTop = option.offsetTop + option.offsetHeight - list.clientHeight;
    }
  }, [active, query, open]);

  return <div className="agent-picker-row">
    <div className="agent-picker">
      <div className="agent-picker-field">
        <svg aria-hidden="true" width="15" height="15" viewBox="0 0 20 20" fill="none"
          stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
          <circle cx="8.5" cy="8.5" r="5.75" /><path d="m13 13 4.5 4.5" />
        </svg>
        <input ref={input} autoFocus role="combobox" aria-label={props.label}
          aria-expanded={open} aria-controls={open ? id : undefined} aria-autocomplete="list"
          aria-activedescendant={open && current ? id + "-" + active : undefined}
          autoComplete="off" spellCheck={false} placeholder="搜索或选择 Agent" value={query}
          onFocus={() => setOpen(true)} onClick={() => setOpen(true)}
          onBlur={() => { setOpen(false); setActive(-1); }}
          onChange={event => { setQuery(event.target.value); setActive(-1); setOpen(true); }}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Escape" && open) {
              // 优先关闭候选，避免同时触发一键配置的退出确认。
              event.preventDefault();
              event.stopPropagation();
              setOpen(false);
              setActive(-1);
            } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              setOpen(true);
              if (!matches.length) return;
              const down = event.key === "ArrowDown";
              setActive(!current ? (down ? 0 : matches.length - 1)
                : (active + (down ? 1 : -1) + matches.length) % matches.length);
            } else if (event.key === "Enter") {
              event.preventDefault();
              if (!open) setOpen(true);
              else {
                // 多个模糊结果时需明确选择，完整名称和唯一命中可直接回车。
                const name = current ?? matches.find(item => item === query.trim())
                  ?? (keyword && matches.length === 1 ? matches[0] : undefined);
                if (name) props.onSelect(name);
              }
            }
          }} />
        <button type="button" tabIndex={-1} aria-label={open ? "收起 Agent 列表" : "展开 Agent 列表"}
          aria-expanded={open} onMouseDown={event => event.preventDefault()}
          onClick={() => { input.current?.focus(); setOpen(!open); setActive(-1); }}>
          <DropdownChevron />
        </button>
      </div>
      {open && <div className="agent-picker-menu" ref={menu} role="listbox" id={id} aria-label="可选 Agent"
        onMouseDown={event => event.preventDefault()}>
        {matches.map((name, index) => <button type="button" tabIndex={-1} key={name}
          role="option" id={id + "-" + index} aria-selected={active === index}
          onMouseMove={() => setActive(index)} onClick={() => props.onSelect(name)}>{name}</button>)}
        {!matches.length && <div role="status">没有匹配的 Agent</div>}
      </div>}
    </div>
    {/* 取消与输入框同排，向上展开也不会遮挡按钮。 */}
    <button type="button" className="button secondary" onClick={props.onCancel}>取消</button>
  </div>;
}
