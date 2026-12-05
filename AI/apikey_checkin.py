#!/usr/bin/env python3
"""
cron: 0 9 * * *
new Env('福利站 签到');
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

API_BASE = "https://apikey.casa"
REQUEST_TIMEOUT = 25
MAX_RESPONSE_BYTES = 1024 * 1024
BEIJING = timezone(timedelta(hours=8))
CHECKIN_PATH = "/api/v1/redeem/checkin"
STATUS_PATH = CHECKIN_PATH + "?timezone=Asia%2FShanghai"


class CheckinError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    email: str
    password: str = field(repr=False)
    proxy: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    telegram_token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> Config:
        config = cls(
            email=os.environ.get("SUB2API_ACCOUNTS", "").strip(),
            password=os.environ.get("SUB2API_PASSWORD", ""),
            proxy=os.environ.get("PROXY", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        )
        if not config.email or not config.password:
            raise CheckinError("请配置 SUB2API_ACCOUNTS（邮箱）和 SUB2API_PASSWORD（密码）。")
        if (len(config.email) > 254 or config.email.startswith(("[", "{"))
                or any(ord(c) < 32 or ord(c) == 127 for c in config.email)
                or not re.fullmatch(r"[^@\s]+@[^@\s]+", config.email)):
            raise CheckinError("SUB2API_ACCOUNTS 请直接填写单个登录邮箱。")
        if config.proxy:
            try:
                proxy = urlsplit(config.proxy)
                valid = (proxy.scheme in {"http", "https", "socks5", "socks5h"}
                         and proxy.hostname and proxy.port != 0 and proxy.path in {"", "/"}
                         and not proxy.query and not proxy.fragment
                         and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in config.proxy))
            except ValueError:
                valid = False
            if not valid:
                raise CheckinError("PROXY 格式错误，请填写 http://主机:端口 或 socks5h://主机:端口。")
        if bool(config.telegram_chat_id) != bool(config.telegram_token):
            raise CheckinError("Telegram 需要同时配置 TELEGRAM_CHAT_ID 和 TELEGRAM_BOT_TOKEN，或均留空。")
        if config.telegram_token and not re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", config.telegram_token):
            raise CheckinError("TELEGRAM_BOT_TOKEN 格式错误。")
        return config


def bj_date() -> str:
    return datetime.now(BEIJING).date().isoformat()


def load_json(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"), parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError, RecursionError):
        raise CheckinError("响应不是有效的 JSON 对象，可能需要网页验证。") from None


class HttpClient:
    def __init__(self, proxy: str):
        try:
            import requests
            if urlsplit(proxy).scheme in {"socks5", "socks5h"}:
                __import__("socks")  # 提前检查 SOCKS5 可选依赖。
        except ImportError:
            raise CheckinError("请在青龙 Python3 依赖中安装 requests；SOCKS5 还需 PySocks。") from None
        self.requests = requests
        self.session = requests.Session()
        self.session.trust_env = False
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def request(self, method: str, url: str, body: bytes | None = None,
                headers: dict[str, str] | None = None) -> bytes:
        if urlsplit(url).scheme != "https":
            raise CheckinError("接口请求仅允许 HTTPS。")
        try:
            with self.session.request(method, url, data=body, headers=headers or {},
                                      timeout=REQUEST_TIMEOUT, allow_redirects=False, stream=True, verify=True) as response:
                if response.status_code != 200:
                    raise CheckinError(f"HTTP {response.status_code}；请检查登录、权限或网页验证。")
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise CheckinError("接口响应超过 1 MiB。")
                return bytes(raw)
        except self.requests.exceptions.Timeout:
            raise CheckinError("请求超时；如已发送签到，不会重复提交。") from None
        except (self.requests.exceptions.RequestException, OSError, ValueError):
            raise CheckinError("网络、代理或 TLS 请求失败，请检查 PROXY 和连通性。") from None

    def close(self) -> None:
        self.session.close()


@dataclass(frozen=True)
class CheckinStatus:
    enabled: bool
    checked: bool
    date: str


def parse_status(data: dict, date: str) -> CheckinStatus:
    reward = data.get("reward")
    if (type(data.get("checked_in")) is not bool or isinstance(reward, bool)
            or not isinstance(reward, (int, Decimal))):
        raise CheckinError("福利站签到状态字段不匹配。")
    reward = Decimal(reward)
    if not reward.is_finite() or reward < 0:
        raise CheckinError("福利站配置奖励无效。")
    # reward 是配置金额，不是本次签到的到账凭据。
    return CheckinStatus(reward > 0, data["checked_in"], date)


class ApiKeyClient:
    def __init__(self, config: Config, http: HttpClient):
        self.config, self.http = config, http
        self.access_token = ""

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        headers = {"Accept": "application/json", "Cache-Control": "no-cache", "X-User-UI-Request": "1"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        result = load_json(self.http.request(method, API_BASE + path, body, headers))
        code = result.get("code")
        if isinstance(code, bool) or not isinstance(code, (int, Decimal)) or code != 0:
            raise CheckinError("接口返回业务错误，请在网页检查登录或签到状态。")
        data = result.get("data")
        if not isinstance(data, dict):
            raise CheckinError("接口 data 字段格式不匹配。")
        return data

    def login(self) -> None:
        data = self.call("POST", "/api/v1/auth/login",
                         {"email": self.config.email, "password": self.config.password})
        if data.get("requires_2fa") is True:
            raise CheckinError("账号需要二次验证，本次未签到。")
        access = data.get("access_token")
        if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", access):
            raise CheckinError("登录未返回有效访问令牌，可能需要网页验证；本次未签到。")
        self.access_token = access

    def verify_identity(self) -> None:
        if self.call("GET", "/api/v1/auth/me").get("email") != self.config.email:
            raise CheckinError("登录身份与配置邮箱不符，停止签到。")

    def get_status(self) -> CheckinStatus:
        date = bj_date()
        status = parse_status(self.call("GET", STATUS_PATH), date)
        if bj_date() != date:
            raise CheckinError("查询状态时跨北京时间零点，请重跑核对。")
        return status

    def checkin(self) -> None:
        if not parse_status(self.call("POST", CHECKIN_PATH), bj_date()).checked:
            raise CheckinError("签到响应仍显示未签到，需回读确认。")


@dataclass
class Report:
    email: str
    date: str
    status: str = "失败"
    detail: str = ""
    ok: bool = False

    def render(self, end_date: str) -> tuple[str, int]:
        ok = self.ok and self.date == end_date
        status = self.status if self.date == end_date else self.status + "（跨日待重跑）"
        lines = [f"{'✅' if ok else '⚠️'} {status}", f"账号：{self.email}"]
        if self.detail:
            lines.append(f"说明：{self.detail}")
        return "\n".join(lines), 0 if ok else 1


def process_account(client: ApiKeyClient) -> Report:
    report = Report(client.config.email, bj_date())
    try:
        client.login()
        client.verify_identity()
        before = client.get_status()
        report.date = before.date
        if before.date != bj_date():
            raise CheckinError("签到前跨北京时间零点，请重跑核对；未提交签到。")
        if before.checked:
            report.status, report.ok = "已签到", True
            return report
        if not before.enabled:
            report.status, report.detail = "签到未启用", "站点配置奖励为零，未提交签到。"
            return report
        report.status = "签到结果待确认"
        post_error = ""
        try:
            client.checkin()
        except CheckinError as exc:
            post_error = str(exc)
        # 提交后只回读，响应丢失时不重复 POST。
        try:
            after = client.get_status()
        except CheckinError as exc:
            report.detail = f"签到后回读失败：{exc}；本次不重发 POST。"
            if post_error:
                report.detail += f"原 POST：{post_error}"
            return report
        if after.date != report.date or bj_date() != report.date:
            report.status, report.detail = "跨日待确认", "签到期间跨北京时间零点，请重跑核对。"
        elif not after.checked:
            report.status = "未签到"
            report.detail = post_error or "签到响应成功但回读仍未签；本次不重复 POST。"
        elif post_error:
            report.status, report.detail = "回读已签（POST 结果待确认）", post_error
        else:
            report.status, report.ok = "签到成功", True
    except CheckinError as exc:
        report.detail = str(exc)
    finally:
        client.access_token = ""
    return report


def send_telegram(config: Config, http: HttpClient, text: str) -> bool:
    body = json.dumps({"chat_id": config.telegram_chat_id,
                       "text": "福利站 签到通知\n\n" + text}, ensure_ascii=False).encode("utf-8")
    try:
        result = load_json(http.request(
            "POST", f"https://api.telegram.org/bot{config.telegram_token}/sendMessage", body,
            {"Content-Type": "application/json"},
        ))
        return result.get("ok") is True
    except CheckinError:
        return False


@contextmanager
def execution_lock(directory: Path):
    try:
        directory.mkdir(mode=0o700)
    except OSError:
        raise CheckinError(f"无法取得执行锁：{directory}；请检查目录权限或是否有其他实例。") from None
    try:
        yield
    finally:
        try:
            directory.rmdir()
        except OSError:
            print(f"清理执行锁失败，请确认无运行中的实例后检查：{directory}", file=sys.stderr)


def main() -> int:
    try:
        config = Config.from_env()
        with execution_lock(Path(__file__).resolve().parent / ".apikey_checkin.lock"):
            http = HttpClient(config.proxy)
            try:
                report = process_account(ApiKeyClient(config, http))
                text, exit_code = report.render(bj_date())
                print(text, flush=True)
                if config.telegram_token and not send_telegram(config, http, text):
                    print("Telegram 通知发送失败或未确认；签到结果不受影响。", file=sys.stderr)
                return exit_code
            finally:
                http.close()
    except CheckinError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("本地文件或输出操作失败，请检查脚本目录权限。", file=sys.stderr)
        return 2


def handle_signal(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    os.umask(0o077)
    for name in ("SIGHUP", "SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle_signal)
    sys.exit(main())
