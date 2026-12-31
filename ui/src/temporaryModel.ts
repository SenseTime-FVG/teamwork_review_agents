import type { ModelSelection } from "./types.ts";

export type ValidityMode = "hours" | "days" | "deadline";

// 修改模型默认保留原截止时间，避免保存时重新起算。输入控件使用浏览器本地时区。
export function localDeadline(value: string): string {
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

// 时长由服务器从保存时起算，绝对截止时间按当前机器时区转换。不存在的夏令时时刻不能被隐式顺延。
export function validityPayload(mode: ValidityMode, amount: string, deadline: string, original?: string, now = Date.now()) {
  if (mode === "deadline") {
    const date = new Date(deadline);
    if (!Number.isFinite(date.getTime()) || localDeadline(date.toISOString()) !== deadline) {
      throw new Error("请选择有效的本地截止时间");
    }
    const value = original && localDeadline(original) === deadline ? original : date.toISOString();
    if (Date.parse(value) <= now) throw new Error("截止时间必须晚于当前时间");
    return { expires_at: value };
  }
  const hours = Number(amount) * (mode === "days" ? 24 : 1);
  if (!Number.isSafeInteger(Number(amount)) || !Number.isSafeInteger(hours) || hours <= 0) {
    throw new Error("请输入大于零的整数时长");
  }
  return { duration_hours: hours };
}

// 只复制模型字段，不把旧有效期或回退节点的对象引用带进草稿。
export function copySelection(item: ModelSelection): ModelSelection {
  const { provider, model, reasoning_effort, context_window_tokens } = item;
  return { provider, model, reasoning_effort, context_window_tokens };
}

export function remainingTime(milliseconds: number): string {
  if (milliseconds <= 0) return "已到期";
  if (milliseconds < 60000) return `剩余 ${Math.ceil(milliseconds / 1000)} 秒`;
  const minutes = Math.ceil(milliseconds / 60000);
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  return "剩余 " + [days && `${days} 天`, hours && `${hours} 小时`, minutes % 60 && `${minutes % 60} 分钟`].filter(Boolean).join(" ");
}
