import { useId } from "react";

// 多选卡片和单选卡片共用已有表单样式，禁用状态继承外层字段集。
export function ChoiceCards(props: {
  title: string;
  description: string;
  values: string[];
  options: Array<{ value: string; label: string; description: string }>;
  emptyText?: string;
  onChange: (values: string[]) => void;
}) {
  return (
    <div className="choice-section">
      <div className="choice-title"><strong>{props.title}</strong><p>{props.description}</p></div>
      {props.options.length === 0 ? (
        <div className="choice-empty">{props.emptyText ?? "暂无可选项"}</div>
      ) : (
        <div className="choice-list">
          {props.options.map((option) => {
            const checked = props.values.includes(option.value);
            return (
              <label className={`choice-card ${checked ? "selected" : ""}`} key={option.value}>
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={() => props.onChange(
                    checked
                      ? props.values.filter((value) => value !== option.value)
                      : [...props.values, option.value],
                  )}
                />
                <span><strong>{option.label}</strong><small>{option.description}</small></span>
              </label>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function SingleChoiceCards(props: {
  title: string;
  description: string;
  value: string;
  options: Array<{ value: string; label: string; description: string; disabled?: boolean }>;
  onChange: (value: string) => void;
}) {
  const name = useId();
  return (
    <div className="choice-section">
      <div className="choice-title"><strong>{props.title}</strong><p>{props.description}</p></div>
      <div className="choice-list">
        {props.options.map((option) => {
          const checked = props.value === option.value;
          return (
            <label
              className={`choice-card ${checked ? "selected" : ""} ${option.disabled ? "disabled" : ""}`.trim()}
              key={option.value}
            >
              <input
                type="radio"
                name={name}
                value={option.value}
                checked={checked}
                disabled={option.disabled}
                onChange={() => props.onChange(option.value)}
              />
              <span><strong>{option.label}</strong><small>{option.description}</small></span>
            </label>
          );
        })}
      </div>
    </div>
  );
}
