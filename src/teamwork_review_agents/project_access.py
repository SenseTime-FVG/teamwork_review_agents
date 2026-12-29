"""仓库接入和远端切换共用的只读项目校验。"""

from urllib.parse import quote

import httpx

from .config import ProviderConfig


def project_path_key(kind: str, project: str) -> str:
    """GitHub 的所有者和仓库名忽略大小写，其他平台仍按完整路径比较。"""

    return project.lower() if kind == "github" else project


def project_request(provider: ProviderConfig, project: str, token: str) -> tuple[str, dict[str, str]]:
    """按平台编码项目路径，凭据只放在请求头中。"""

    if provider.kind == "github":
        path = "repos/" + quote(project, safe="/")
        headers = {"Authorization": f"Bearer {token}"}
    else:
        path = "projects/" + quote(project, safe="")
        headers = {"PRIVATE-TOKEN": token}
    return f"{provider.base_url.rstrip('/')}/{path}", headers


def project_read_error(provider: ProviderConfig, result: httpx.Response | Exception) -> str | None:
    """只展示平台、状态码和固定提示，绝不拼接请求地址、响应正文或异常原文。"""

    platform = "GitHub" if provider.kind == "github" else "GitLab"
    if isinstance(result, Exception):
        if isinstance(result, httpx.TimeoutException):
            reason = "请求超时，请检查网络和代理后重试"
        elif isinstance(result, httpx.ConnectError):
            reason = "连接失败，请检查 API 地址、网络、代理和 TLS 证书"
        elif isinstance(result, httpx.ProxyError):
            reason = "代理连接失败，请检查代理配置"
        elif isinstance(result, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
            reason = "API 地址无效，请检查平台连接配置"
        else:
            reason = "请求失败，请检查 API 地址、网络和 Token 格式"
        return f"无法读取目标平台项目（{platform}），{reason}"

    status = result.status_code
    if status == 200:
        try:
            payload = result.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("id"):
            return None
        reason = "未返回有效项目信息，请检查 API 地址及登录代理"
    elif status == 401:
        reason = "认证失败，Token 可能无效或已过期，请核对目标实例的凭据"
    elif status == 403:
        reason = "访问被拒绝，请检查 Token 权限和账号的项目访问权限"
    elif status == 404:
        # 私有项目对无权访问的调用方也可能返回 404。
        reason = "项目不存在或当前账号无权查看，请核对项目路径和 Token 权限"
    elif status in (408, 504):
        reason = "请求超时，请稍后重试"
    elif status == 429:
        reason = "请求过于频繁，请稍后重试"
    elif 300 <= status < 400:
        reason = "API 返回重定向，请核对目标实例的 API 地址和项目路径"
    elif 500 <= status < 600:
        reason = "平台服务异常，请稍后重试"
    else:
        reason = "请检查 API 地址和项目路径"
    return f"无法读取目标平台项目（{platform} HTTP {status}），{reason}"
