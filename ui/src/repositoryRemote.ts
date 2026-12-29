import type { ConfigDocument, Repository } from "./types";

// 与后端一致，忽略协议和 .git 后缀，使用连接所属实例及项目路径区分历史。
function projectPath(address: string): string {
  return address.trim().replace(/^[a-z]+:\/\/[^/]+\//i, "")
    .replace(/^[^/@:]+@[^/:]+:/, "").replace(/^\/+|\/+$/g, "").replace(/\.git$/, "");
}

export function remoteChange(before: Repository, after: Repository, providers: ConfigDocument["providers"]) {
  const from = before.clone_url || before.project;
  const to = after.clone_url || after.project;
  if (before.provider === after.provider && before.project === after.project && from === to) return null;
  const oldProvider = providers[before.provider];
  const newProvider = providers[after.provider];
  const crossInstance = !oldProvider || !newProvider || oldProvider.kind !== newProvider.kind
    || String(oldProvider.base_url).replace(/\/+$/, "") !== String(newProvider.base_url).replace(/\/+$/, "");
  return { from, to, isolate: crossInstance || projectPath(from) !== projectPath(to),
    tokenName: crossInstance ? String(newProvider?.token_env || "平台 Token") : "" };
}
