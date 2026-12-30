"""Authenticated HTTP access to the reviewed upstream endpoints.

Only reviewed status, download and synchronization actions are permitted.
Credentials are read from a local mode-0600 file and are never included in errors.
"""

from dataclasses import dataclass
from email.message import Message
import json
from pathlib import Path
import re
import stat
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..runtime import ROOT
from .datasets import SPECS

DEFAULT_AUTH = ROOT / ".local/ses-auth.json"
_DOWNLOADS = frozenset("/prod-api" + spec.endpoint for spec in SPECS)


class UpstreamError(RuntimeError):
    """Upstream could not be read or did not return the reviewed contract."""


class UpstreamNoData(UpstreamError):
    """Authenticated endpoint succeeded but currently reports no new dataset."""


@dataclass(frozen=True)
class Target:
    base_url: str
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Downloaded:
    content: bytes
    filename: str
    content_type: str


def load_target(path=DEFAULT_AUTH):
    path = Path(path)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as error:
        raise UpstreamError("上游认证文件不存在或不可读") from error
    if mode & 0o077:
        raise UpstreamError("上游认证文件权限过宽，请设为 0600")
    try:
        return parse_target(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise UpstreamError("上游认证文件不存在或不可读") from error


def parse_target(text):
    """Validate the same limited HTTPS target for file and service credentials."""
    try:
        config = json.loads(text)
        target = config["target"]
        base_url = str(target["base_url"]).rstrip("/")
        raw_headers = target["headers"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise UpstreamError("上游认证文件格式无效，请核对 target.base_url 与 target.headers") from error
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise UpstreamError("上游 base_url 必须是无凭据的 HTTPS 地址")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise UpstreamError("上游 base_url 不能包含路径、查询或片段")
    if not isinstance(raw_headers, dict) or not raw_headers:
        raise UpstreamError("上游认证文件缺少请求头")
    headers = []
    for name, value in raw_headers.items():
        if (name.lower() not in {"authorization", "cookie"}
                or not isinstance(value, str) or not value.strip()
                or "\r" in value or "\n" in value):
            raise UpstreamError("上游认证请求头无效")
        headers.append((name, value.strip()))
    return Target(base_url, tuple(headers))


def _safe_name(value):
    name = Path(str(value or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:180] or "download.xlsx"


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Only send credentials to the explicitly reviewed URL.
        return None


_STATUS = "/prod-api/sys/data-syn/syn-status"
_LEDGER_LIST = "/prod-api/custom/load-book/list"
LEDGER_EXPORT = "/prod-api/custom/load-book/export-all"
_ACTIONS = {name: "/prod-api/sys/data-syn/" + name for name in ("hour-data", "syn-eap", "retail-contract")}


class UpstreamClient:
    """Callers control the pace of individual upstream requests."""

    def __init__(self, target: Target, *, timeout=30, max_file=64 * 1024 * 1024):
        self.target = target
        self.timeout = timeout
        self._opener = build_opener(_NoRedirects())
        self.max_file = max_file

    def _request(self, path, *, accept, limit, params=None):
        if not isinstance(path, str) or path not in (*_DOWNLOADS, _STATUS, *_ACTIONS.values(), _LEDGER_LIST, LEDGER_EXPORT):
            raise UpstreamError("不受支持的上游接口路径")
        parsed = urlsplit(self.target.base_url + path)
        if parsed.scheme != "https" or not parsed.hostname:
            raise UpstreamError("上游接口地址无效")
        headers = {**dict(self.target.headers), "Accept": accept,
                   "User-Agent": "GridlineUpstream/1.0"}
        url = self.target.base_url + path
        body = None
        if path == LEDGER_EXPORT:
            body = urlencode(params).encode()
        elif params:
            url += "?" + urlencode(params)
        request = Request(url, headers=headers, data=body, method="POST" if body else "GET")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                content = response.read(limit + 1)
                if len(content) > limit:
                    raise UpstreamError("上游响应超过允许的大小")
                return content, response.headers, getattr(response, "status", 200)
        except HTTPError as error:
            error.close()
            raise UpstreamError(f"上游请求失败（HTTP {error.code}）") from error
        except (URLError, TimeoutError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise UpstreamError(f"上游连接失败：{str(reason)[:180]}") from error

    @staticmethod
    def _json(content):
        try:
            payload = json.loads(content.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as error:
            raise UpstreamError("上游返回的不是有效 JSON") from error
        if not isinstance(payload, dict):
            raise UpstreamError("上游 JSON 顶层必须为对象")
        return payload

    def _platform_request(self, path):
        content, _, _ = self._request(path, accept="application/json", limit=256 * 1024)
        response = self._json(content)
        if response.get("code") == 401:
            raise UpstreamError("团队平台认证失效（401），请更新服务器 auth 凭据")
        if response.get("code") != 200:
            raise UpstreamError("平台未确认同步请求，请核对权限与任务状态")
        return response.get("data")

    def job_status(self):
        return self._platform_request(_STATUS)

    def ledger_page(self, month, page):
        content, _, _ = self._request(_LEDGER_LIST, accept="application/json", limit=2 * 1024 * 1024,
                                      params=dict(pageNum=page, pageSize=100, month=month))
        response = self._json(content)
        if response.get("code") != 200 or not isinstance(response.get("data"), dict):
            raise UpstreamError("无法读取客户负荷台账名单")
        return response["data"]

    def ledger_export(self, month, ids):
        if not 1 <= len(ids) <= 50 or any(not re.fullmatch(r"[0-9]+", item) for item in ids):
            raise UpstreamError("请指定一至五十个台账客户")
        params = {f"idList[{index}]": value for index, value in enumerate(ids)}
        content, _, _ = self._request(LEDGER_EXPORT, accept="application/octet-stream", limit=32 * 1024 * 1024,
                                      params={**params, "month": month})
        return content

    def trigger(self, action):
        if action not in _ACTIONS:
            raise UpstreamError("未登记的团队平台同步任务")
        self._platform_request(_ACTIONS[action])

    def download(self, path):
        if path not in _DOWNLOADS:
            raise UpstreamError("不受支持的下载路径")
        content, headers, _ = self._request(
            path, accept="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
                          "application/octet-stream,application/json;q=0.5", limit=self.max_file)
        content_type = headers.get_content_type() if hasattr(headers, "get_content_type") else str(headers.get("Content-Type", ""))
        if content.lstrip().startswith((b"{", b"[")):
            payload = self._json(content)
            # A gateway may echo request details. Do not copy its body to logs or the UI.
            code = payload.get("code")
            message = str(payload.get("msg") or payload.get("message") or "")[:180]
            if code in (401, 403):
                raise UpstreamError("上游认证失效或无访问权限")
            if payload.get("data") is None and (
                (code == 200 and "data" in payload) or re.fullmatch(r"没有.+数据", message)
            ):
                raise UpstreamNoData("上游当前没有该数据集")
            if code != 200:
                raise UpstreamError("上游未返回文件，请核对认证和服务状态")
            raise UpstreamError("上游下载接口返回了 JSON 数据而非工作簿")
        filename = None
        disposition = headers.get("Content-Disposition")
        if disposition:
            message = Message()
            message["Content-Disposition"] = disposition
            filename = message.get_filename()
        if not filename:
            filename = Path(urlsplit(path).path).name or "download.xlsx"
        return Downloaded(content, _safe_name(filename), content_type)
