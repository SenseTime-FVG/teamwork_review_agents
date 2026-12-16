// 配置页和独立弹窗共用带标签、帮助信息的输入框。
export function Field(props: {
  label: string;
  value: string | number;
  onChange: (value: string) => void;
  type?: string;
  min?: number;
  max?: number;
  placeholder?: string;
  help?: string;
  disabled?: boolean;
  className?: string;
}) {
  return (
    <label className={`field ${props.className ?? ""}`}>
      <span>{props.label}</span>
      <input
        type={props.type ?? "text"}
        min={props.min}
        max={props.max}
        value={props.value}
        placeholder={props.placeholder}
        disabled={props.disabled}
        onChange={(event) => props.onChange(event.target.value)}
      />
      {props.help && <small>{props.help}</small>}
    </label>
  );
}
