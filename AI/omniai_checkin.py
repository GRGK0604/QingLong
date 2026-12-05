#!/usr/bin/env python3
"""
cron: 0 9 * * *
new Env('OmniAi 签到');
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
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from http.client import HTTPException
from pathlib import Path
from typing import Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

API_BASE = "https://sub.omniai.cc"
REQUEST_TIMEOUT = 25

BEIJING = timezone(timedelta(hours=8))
MAX_RESPONSE_BYTES = 1024 * 1024
DECIMAL_PRECISION = 512
SCHEMA_ERROR = "API 字段缺失/类型不符；未能安全核实"
DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
AMOUNT_PATTERN = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class CheckinError(Exception):
    """可展示给用户的错误，不包含密码、令牌或原始响应。"""


@dataclass(frozen=True)
class Config:
    email: str
    password: str = field(repr=False)
    telegram_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    api_base: str = API_BASE
    timeout: int = REQUEST_TIMEOUT
    proxy: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> Config:
        try:
            timeout = int(os.environ.get("REQUEST_TIMEOUT", str(REQUEST_TIMEOUT)))
        except ValueError:
            raise CheckinError("REQUEST_TIMEOUT 必须是正整数（秒）。") from None
        config = cls(
            email=os.environ.get("SUB2API_ACCOUNTS", "").strip(),
            password=os.environ.get("SUB2API_PASSWORD", ""),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            api_base=os.environ.get("API_BASE", API_BASE).rstrip("/"),
            timeout=timeout,
            proxy=os.environ.get("PROXY", "").strip(),
        )
        config.validate()
        return config

    def validate(self) -> None:
        if not self.email or not self.password:
            raise CheckinError("请在青龙面板「环境变量」中添加并启用 SUB2API_ACCOUNTS（邮箱）和 SUB2API_PASSWORD（密码）。")
        if has_control(self.email):
            raise CheckinError("SUB2API_ACCOUNTS 不能包含控制字符；OmniAi 脚本请直接填写登录邮箱。")
        if bool(self.telegram_token) != bool(self.telegram_chat_id):
            raise CheckinError("Telegram 通知需要同时填写 TELEGRAM_BOT_TOKEN 和 TELEGRAM_CHAT_ID。")
        if self.telegram_token and not re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", self.telegram_token):
            raise CheckinError("TELEGRAM_BOT_TOKEN 格式错误，请填写 BotFather 提供的完整 Token。")
        try:
            url = urlsplit(self.api_base)
            valid_url = (url.scheme == "https" and url.hostname and not url.username
                         and not url.password and not url.query and not url.fragment)
            url.port  # 同时验证端口格式。
        except ValueError:
            valid_url = False
        if not valid_url or has_control(self.api_base):
            raise CheckinError("API_BASE 必须是有效的 HTTPS 地址，且不含凭据、查询参数或片段。")
        if self.timeout <= 0:
            raise CheckinError("REQUEST_TIMEOUT 必须是正整数（秒）。")
        if self.proxy:
            try:
                proxy = urlsplit(self.proxy)
                valid_proxy = (proxy.scheme in {"http", "https", "socks5", "socks5h"}
                               and proxy.hostname and proxy.port != 0
                               and proxy.path in {"", "/"} and not proxy.query
                               and not proxy.fragment
                               and not any(char.isspace() for char in self.proxy)
                               and not has_control(self.proxy))
            except ValueError:
                valid_proxy = False
            if not valid_proxy:
                raise CheckinError("PROXY 格式错误，请使用 http://主机:端口 或 socks5h://主机:端口，可包含用户名和密码。")


def has_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def bj_date() -> str:
    return datetime.now(BEIJING).date().isoformat()


def amount(value: object, nonnegative: bool = False) -> Decimal:
    """校验 API 数字/数字字符串，限制长度及指数，避免不受控的精度开销。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise CheckinError(SCHEMA_ERROR)
    text = str(value)
    if len(text) > 160 or not AMOUNT_PATTERN.fullmatch(text):
        raise CheckinError(SCHEMA_ERROR)
    parts = re.split(r"[eE]", text.lstrip("-"))
    exponent = 0
    if len(parts) == 2:
        if len(parts[1]) > 4 or abs(int(parts[1])) > 100:
            raise CheckinError(SCHEMA_ERROR)
        exponent = int(parts[1])
    mantissa = parts[0]
    fraction = len(mantissa.split(".")[1]) if "." in mantissa else 0
    scale = fraction - exponent
    if len(mantissa.replace(".", "")) + max(0, -scale) > 200 or scale > 100:
        raise CheckinError(SCHEMA_ERROR)
    result = Decimal(text)
    if nonnegative and result < 0:
        raise CheckinError(SCHEMA_ERROR)
    return result


def money(value: Decimal | None) -> str:
    if value is None:
        return "未知"
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)
    return f"${rounded:.2f}"


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON number")


def load_json(raw: bytes) -> object:
    """严格读取 JSON；金额直接解析为 Decimal，避免经过 float。"""
    try:
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        data = json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_int=Decimal,
                          parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        nodes = 0

        def inspect(value: object, depth: int = 0) -> None:
            nonlocal nodes
            nodes += 1
            if depth > 64 or nodes > 50000:
                raise ValueError("JSON too complex")
            if isinstance(value, str):
                value.encode("utf-8")  # 拒绝孤立的 Unicode 代理项。
            elif isinstance(value, dict):
                for key, child in value.items():
                    key.encode("utf-8")
                    inspect(child, depth + 1)
            elif isinstance(value, list):
                for child in value:
                    inspect(child, depth + 1)

        inspect(data)
        return data
    except (ValueError, UnicodeError, RecursionError, InvalidOperation):
        raise CheckinError("响应不是有效 JSON（可能为 HTML/网关错误）") from None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpClient:
    """校验 TLS；支持显式 HTTP/SOCKS5 代理，不跟随重定向、不自动重试。

    timeout 是连接/读写超时，不是整个请求的总时限。
    """

    def __init__(self, timeout: int, proxy: str = ""):
        self.timeout = timeout
        self.proxy = proxy
        self.opener = None if proxy else build_opener(NoRedirect())
        self.requests = None
        if proxy:
            try:
                import requests
                if urlsplit(proxy).scheme in {"socks5", "socks5h"}:
                    import socks
            except ImportError:
                raise CheckinError("代理依赖缺失，请在青龙 Python3 依赖中安装 requests 和 PySocks。") from None
            self.requests = requests

    def _proxy_request(self, method: str, url: str, body: bytes | None,
                       headers: dict[str, str] | None) -> bytes:
        requests = self.requests
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.request(
                    method, url, data=body, headers=headers or {},
                    proxies={"http": self.proxy, "https": self.proxy},
                    timeout=self.timeout, allow_redirects=False, stream=True, verify=True,
                ) as response:
                    if response.status_code != 200:
                        raise CheckinError(f"HTTP {response.status_code}（非 200）")
                    raw = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise CheckinError("响应超过 1 MiB，无法安全解析。")
                    return bytes(raw)
        except requests.exceptions.Timeout:
            raise CheckinError("代理请求超时/中断") from None
        except (requests.exceptions.RequestException, OSError, ValueError):
            raise CheckinError("代理网络/TLS/HTTP 请求失败，请检查 PROXY 和代理连通性。") from None

    def request(self, method: str, url: str, body: bytes | None = None,
                headers: dict[str, str] | None = None) -> bytes:
        if urlsplit(url).scheme != "https":
            raise CheckinError("仅允许 HTTPS 请求。")
        if self.proxy:
            return self._proxy_request(method, url, body, headers)
        try:
            request = Request(url, data=body, headers=headers or {}, method=method)
            with self.opener.open(request, timeout=self.timeout) as response:
                if response.status != 200:
                    raise CheckinError(f"HTTP {response.status}（非 200）")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise CheckinError("响应超过 1 MiB，无法安全解析。")
                return raw
        except HTTPError as exc:
            exc.close()
            raise CheckinError(f"HTTP {exc.code}（非 200）") from None
        except TimeoutError:
            raise CheckinError("请求超时/中断") from None
        except URLError as exc:
            message = "请求超时/中断" if isinstance(exc.reason, TimeoutError) else "网络/TLS/HTTP 请求失败"
            raise CheckinError(message) from None
        except (OSError, HTTPException, ValueError):
            raise CheckinError("网络/TLS/HTTP 请求失败") from None


@dataclass(frozen=True)
class CheckinStatus:
    period: str
    enabled: bool
    checked: bool
    can_check: bool
    history_amount: Decimal | None
    monthly: Decimal | None


def parse_status(data: dict, wanted: str) -> CheckinStatus:
    period = data.get("period_key")
    if not isinstance(period, str) or not DATE_PATTERN.fullmatch(period):
        raise CheckinError(SCHEMA_ERROR)
    for key in ("enabled", "checked_in", "can_checkin"):
        if type(data.get(key)) is not bool:
            raise CheckinError(SCHEMA_ERROR)
    amount(data.get("balance"))
    history = data.get("history")
    if not isinstance(history, list):
        raise CheckinError(SCHEMA_ERROR)
    seen_days: set[str] = set()
    today_amount = None
    total = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        for item in history:
            if not isinstance(item, dict):
                raise CheckinError(SCHEMA_ERROR)
            day = item.get("date")
            if not isinstance(day, str) or not DATE_PATTERN.fullmatch(day):
                raise CheckinError(SCHEMA_ERROR)
            reward = amount(item.get("amount"), nonnegative=True)
            if day == wanted:
                today_amount = reward
            if day[:7] == wanted[:7]:
                if day in seen_days:
                    raise CheckinError(SCHEMA_ERROR)
                seen_days.add(day)
                total = amount(total + reward, nonnegative=True)
    monthly = total if period == wanted and (not data["checked_in"] or today_amount is not None) else None
    return CheckinStatus(period, data["enabled"], data["checked_in"], data["can_checkin"],
                         today_amount, monthly)


class OmniaiClient:
    def __init__(self, config: Config, http: HttpClient):
        self.config = config
        self.http = http
        self.access_token = ""

    def call(self, method: str, path: str, body: bytes | None = None) -> dict:
        headers = {"Accept": "application/json", "X-User-UI-Request": "1"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if method == "POST":
            headers["Content-Type"] = "application/json"
        result = load_json(self.http.request(method, self.config.api_base + path, body, headers))
        if not isinstance(result, dict) or not isinstance(result.get("code"), Decimal):
            raise CheckinError(SCHEMA_ERROR)
        code = result["code"]
        if amount(code) != 0:
            raise CheckinError(f"API code={code}（非 0）")
        data = result.get("data")
        if not isinstance(data, dict):
            raise CheckinError(SCHEMA_ERROR)
        return data

    def login(self) -> None:
        body = json.dumps({"email": self.config.email, "password": self.config.password}).encode("utf-8")
        data = self.call("POST", "/api/v1/auth/login", body)
        access = data.get("access_token")
        if not isinstance(access, str) or not access:
            raise CheckinError("登录未返回访问令牌，可能需要二次验证；未签到")
        if not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", access):
            raise CheckinError(SCHEMA_ERROR)
        self.access_token = access

    def get_me(self) -> Decimal:
        data = self.call("GET", "/api/v1/auth/me")
        email = data.get("email")
        if not isinstance(email, str) or has_control(email):
            raise CheckinError(SCHEMA_ERROR)
        balance = amount(data.get("balance"))
        if email != self.config.email:
            raise CheckinError("身份错配（/auth/me 邮箱不符）；禁止签到")
        return balance

    def get_status(self, wanted: str) -> CheckinStatus:
        return parse_status(self.call("GET", "/api/checkin/status"), wanted)

    def checkin(self) -> Decimal:
        return amount(self.call("POST", "/api/checkin", b"").get("amount"), nonnegative=True)


@dataclass
class Report:
    email: str
    date: str
    status: str = "失败"
    today: Decimal | None = None
    monthly: Decimal | None = None
    balance: Decimal | None = None
    reasons: list[str] = field(default_factory=list)
    ok: bool = False

    def render(self, end_date: str) -> tuple[str, int]:
        status, monthly, ok = self.status, self.monthly, self.ok
        reasons = self.reasons.copy()
        if self.date != end_date:
            ok = False
            status += "（跨日待重跑）"
            reasons.append(f"数据属于 {self.date}，请重跑核对新日状态")
            if self.date[:7] != end_date[:7]:
                monthly = None
        lines = ["", f"{'✅' if ok else '⚠️'} {status}", f"账号：{self.email}", "",
                 f"当日已领：{money(self.today)}", f"本月已领：{money(monthly)}",
                 f"账户余额：{money(self.balance)}"]
        if reasons:
            reason = "；".join(reasons).translate(str.maketrans({"\r": " ", "\n": " ", "\t": " "}))
            lines.extend(["", f"说明：{reason}"])
        return "\n".join(lines) + "\n", 0 if ok else 1


def current_status(client: OmniaiClient, report: Report, today: Callable[[], str]) -> CheckinStatus:
    for _ in range(2):
        report.date = today()
        report.monthly = None
        status = client.get_status(report.date)
        report.monthly = status.monthly
        if report.date == today() and status.period == report.date:
            return status
    raise CheckinError("北京时间日期与服务器 period_key 不一致/正在跨零点；本次不发签到 POST")


def submit_and_verify(client: OmniaiClient, report: Report, today: Callable[[], str]) -> None:
    post_amount = None
    post_error = ""
    try:
        post_amount = client.checkin()
    except CheckinError as exc:
        post_error = str(exc)

    # POST 即使超时也不重发：只回读状态，最多两次。
    status = None
    status_error = ""
    for _ in range(2):
        report.monthly = None
        try:
            status = client.get_status(report.date)
            report.monthly = status.monthly
            break
        except CheckinError as exc:
            status_error = str(exc)

    if status is None:
        report.status = "签到结果待确认"
        report.reasons.append(f"签到后无法回读：{status_error}；本次不重发 POST")
        if post_amount is None:
            report.reasons.append(f"原 POST：{post_error}")
    elif status.period != report.date or today() != report.date:
        report.status = "跨日待确认"
        report.today = status.history_amount
        report.reasons.append("签到过程中跨北京时间零点；保留原日期，不对新日再次 POST")
        if post_amount is None:
            report.reasons.append(f"原 POST：{post_error}")
    elif status.checked:
        report.today = status.history_amount if status.history_amount is not None else post_amount
        if post_amount is not None:
            report.status = "签到成功"
            report.ok = True
            if post_amount != report.today:
                report.ok = False
                report.reasons.append("POST 金额与当日历史金额不一致")
        else:
            report.status = "回读已签（归因待定）"
            report.reasons.append(f"POST 未确认：{post_error}；回读显示已签")
        if report.today is None:
            report.reasons.append("已签但无法取得实际奖励金额")
    else:
        report.status = "未签到"
        report.today = Decimal(0)
        if post_amount is not None:
            report.monthly = None
            report.reasons.append("POST 报成功但回读仍未签；本次不重复 POST")
        else:
            report.reasons.append(f"POST 未确认/失败：{post_error}；回读仍未签，本次不重复 POST")


def process_account(client: OmniaiClient, today: Callable[[], str] = bj_date) -> Report:
    report = Report(client.config.email, today())
    try:
        client.login()
    except CheckinError as exc:
        report.reasons.append(f"登录失败：{exc}")
        return report
    try:
        report.balance = client.get_me()
    except CheckinError as exc:
        report.reasons.append(f"登录身份核验失败：{exc}")
        return report
    try:
        status = current_status(client, report, today)
    except CheckinError as exc:
        report.reasons.append(f"查状态失败：{exc}")
        return report

    if status.checked:
        report.status = "已签到"
        if status.history_amount is not None:
            report.today = status.history_amount
            report.ok = True
        else:
            report.reasons.append("状态显示已签，但历史中没有对应日期金额；不以配置金额冒充奖励")
    elif status.history_amount is not None:
        report.status = "状态矛盾"
        report.today = status.history_amount
        report.reasons.append("checked_in=false 但今日历史存在，保守停止，不发签到 POST")
    elif not status.enabled:
        report.status = "签到未启用"
        report.today = Decimal(0)
        report.reasons.append("enabled=false；未发签到 POST")
    elif not status.can_check:
        report.status = "暂不可签到"
        report.today = Decimal(0)
        report.reasons.append("can_checkin=false；未发签到 POST")
    else:
        if today() != report.date:
            report.reasons.append("发签到前跨北京时间零点；本次未 POST，请重跑")
            return report
        submit_and_verify(client, report, today)

    try:
        report.balance = client.get_me()
    except CheckinError as exc:
        report.ok = False
        report.balance = None
        report.reasons.append(f"最终身份/余额核验失败：{exc}")
    return report


def send_telegram(config: Config, http: HttpClient, report_text: str) -> bool:
    message = report_text.strip("\n")
    encoded = message.encode("utf-8")
    if len(encoded) > 3500:
        message = encoded[:3500].decode("utf-8", errors="ignore") + "\n（内容过长，已截断）"
    body = urlencode({"chat_id": config.telegram_chat_id,
                      "text": "OmniAi 签到通知\n\n" + message}).encode("utf-8")
    try:
        result = load_json(http.request(
            "POST", f"https://api.telegram.org/bot{config.telegram_token}/sendMessage", body,
            {"Content-Type": "application/x-www-form-urlencoded"},
        ))
        return isinstance(result, dict) and result.get("ok") is True
    except CheckinError:
        return False


@contextmanager
def execution_lock(directory: Path) -> Iterator[None]:
    # 防止定时任务和手动运行同时签到。
    try:
        directory.mkdir(mode=0o700)
    except OSError:
        raise CheckinError(f"无法取得执行锁：{directory}\n另一实例可能正在执行；也可能目录不可写。不要并发运行。") from None
    try:
        (directory / "pid").write_text(f"{os.getpid()}\n", encoding="ascii")
        yield
    finally:
        try:
            (directory / "pid").unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            print(f"清理执行锁失败，请确认无运行中的实例后检查：{directory}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv:
        print('无需参数，直接运行：python omniai_checkin.py', file=sys.stderr)
        return 2
    try:
        config = Config.from_env()
        lock_dir = Path(__file__).resolve().parent / ".omniai_checkin.lock"
        with execution_lock(lock_dir):
            print(f"OmniAi 签到；连接/读写超时 {config.timeout} 秒。")
            http = HttpClient(config.timeout, config.proxy)
            client = OmniaiClient(config, http)
            try:
                report = process_account(client)
            finally:
                client.access_token = ""
            text, exit_code = report.render(bj_date())
            print(text, end="")
            if config.telegram_token:
                if send_telegram(config, http, text):
                    print("Telegram 通知已发送。")
                else:
                    print("Telegram 通知发送失败或未确认，请检查网络、Bot Token、Chat ID 和机器人权限；签到结果不受影响。", file=sys.stderr)
            return exit_code
    except CheckinError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("本地文件或输出操作失败，请检查脚本目录权限和输出设备。", file=sys.stderr)
        return 2


def _handle_signal(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    os.umask(0o077)
    for _name in ("SIGHUP", "SIGINT", "SIGTERM"):
        if hasattr(signal, _name):
            signal.signal(getattr(signal, _name), _handle_signal)
    sys.exit(main())
