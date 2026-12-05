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
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

TIMEOUT = 25
MAX_RESPONSE = 1024 * 1024
BEIJING = timezone(timedelta(hours=8))
DEFAULT_URL = "https://apikey.casa"
STATUS_PATHS = {"pro": "/api/v1/redeem/checkin/status", "omniai": "/api/checkin/status",
                "chatflows": "/api/checkin/status",
                "casa": "/api/v1/redeem/checkin?timezone=Asia%2FShanghai"}
CHECKIN_PATHS = {"pro": "/api/v1/redeem/checkin", "omniai": "/api/checkin",
                 "chatflows": "/api/checkin", "casa": "/api/v1/redeem/checkin"}


class CheckinError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    url: str
    email: str
    password: str = field(default="", repr=False)
    access_token: str = field(default="", repr=False)
    protocol: str = "auto"


@dataclass(frozen=True)
class Settings:
    accounts: list[Account]
    proxy: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    telegram_token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> Settings:
        raw_accounts = os.environ.get("SUB2API_ACCOUNTS", "").strip()
        password = os.environ.get("PassWord", "")
        try:
            if raw_accounts.startswith("["):
                data = json.loads(raw_accounts)
            else:
                data = [{"url": os.environ.get("SUB2API_URL", "").strip() or DEFAULT_URL,
                         "email": raw_accounts}] if raw_accounts else []
        except (ValueError, RecursionError):
            raise CheckinError("SUB2API_ACCOUNTS 请直接填邮箱，多站点模式请填有效的 JSON 数组。") from None
        if not isinstance(data, list) or not data:
            raise CheckinError("请配置 SUB2API_ACCOUNTS（邮箱）和 PassWord（密码），默认签到站点为 apikey.casa。")
        accounts = []
        for index, item in enumerate(data, 1):
            if not isinstance(item, dict) or any(not isinstance(v, str) for v in item.values()):
                raise CheckinError(f"第 {index} 个账号必须是字段值均为字符串的 JSON 对象。")
            if item.keys() - {"url", "email", "password", "access_token", "protocol"}:
                raise CheckinError(f"第 {index} 个账号含未知字段，请检查配置拼写。")
            account = Account(item.get("url", "").strip().rstrip("/"),
                              item.get("email", "").strip(), item.get("password", password),
                              item.get("access_token", "").strip(), item.get("protocol", "auto"))
            if not valid_url(account.url, {"https"}, credentials=False):
                raise CheckinError(f"第 {index} 个账号的站点地址无效，请在 SUB2API_URL 或 JSON 的 url 中填写 HTTPS 根地址。")
            if (not account.email or has_control(account.email)
                    or not (account.password or account.access_token)):
                raise CheckinError(f"第 {index} 个账号缺少邮箱或凭据，请填写 SUB2API_ACCOUNTS 和 PassWord，或在 JSON 中配置 access_token。")
            if account.access_token and not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", account.access_token):
                raise CheckinError(f"第 {index} 个账号的 access_token 格式错误，仅填写令牌本身。")
            if account.protocol not in {"auto", *STATUS_PATHS}:
                raise CheckinError(f"第 {index} 个账号的 protocol 只能是 auto、casa、pro、omniai、chatflows。")
            if any((a.url, a.email) == (account.url, account.email) for a in accounts):
                raise CheckinError(f"第 {index} 个账号重复，请合并同一站点的相同邮箱。")
            accounts.append(account)
        proxy = os.environ.get("PROXY", "").strip()
        if proxy and not valid_url(proxy, {"http", "https", "socks5", "socks5h"}, credentials=True):
            raise CheckinError("PROXY 格式错误，请填写 http://主机:端口 或 socks5h://主机:端口。")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if bool(chat_id) != bool(token):
            raise CheckinError("Telegram 需要同时配置 TELEGRAM_CHAT_ID 和 TELEGRAM_BOT_TOKEN，或均留空。")
        if token and not re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", token):
            raise CheckinError("TELEGRAM_BOT_TOKEN 格式错误。")
        return cls(accounts, proxy, chat_id, token)


def has_control(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def valid_url(value: str, schemes: set[str], credentials: bool) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.scheme in schemes and url.hostname and url.port != 0
                    and not url.query and not url.fragment
                    and (url.path in {"", "/"} if credentials else not (url.username or url.password))
                    and not has_control(value) and not any(c.isspace() for c in value))
    except ValueError:
        return False


def number(value: object, nonnegative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise CheckinError("接口金额字段无效。")
    try:
        if len(str(value)) > 100:
            raise ValueError
        result = Decimal(value)
        if not result.is_finite() or abs(result.as_tuple().exponent) > 100 or (nonnegative and result < 0):
            raise ValueError
        return result
    except (InvalidOperation, ValueError):
        raise CheckinError("接口金额字段无效。") from None


def timestamp(value: object) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed
    except ValueError:
        raise CheckinError("接口时间字段缺失或未包含时区。") from None


def now() -> datetime:
    return datetime.now(timezone.utc)


def period(protocol: str, at: datetime) -> str:
    local = at.astimezone(BEIJING)
    if protocol == "chatflows":
        local -= timedelta(hours=12)
    return local.date().isoformat()


@dataclass(frozen=True)
class Response:
    status: int
    body: dict

    def data(self) -> dict:
        code = self.body.get("code")
        if self.status == 401 or code == 401:
            raise CheckinError("认证失败或登录已过期；请检查密码或更新 access_token。")
        if self.status != 200:
            raise CheckinError(f"HTTP {self.status}；接口不可用、权限不足或需要网页验证。")
        if isinstance(code, bool) or not isinstance(code, (int, Decimal)) or code != 0:
            raise CheckinError("接口返回业务错误；请在网页确认登录和签到功能。")
        data = self.body.get("data")
        if not isinstance(data, dict):
            raise CheckinError("接口 data 字段格式不匹配。")
        return data


class HttpClient:
    def __init__(self, proxy: str):
        try:
            import requests
            if proxy.startswith(("socks5://", "socks5h://")):
                import socks  # 提前检查 SOCKS5 可选依赖。
        except ImportError:
            raise CheckinError("请在青龙 Python3 依赖中安装 requests；SOCKS5 还需 PySocks。") from None
        self.requests = requests
        self.session = requests.Session()
        self.session.trust_env = False
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def request(self, method: str, url: str, *, token: str = "", payload: dict | None = None) -> Response:
        if urlsplit(url).scheme != "https":
            raise CheckinError("接口请求仅允许 HTTPS。")
        headers = {"Accept": "application/json", "Cache-Control": "no-cache", "X-User-UI-Request": "1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with self.session.request(method, url, headers=headers, json=payload,
                                      timeout=TIMEOUT, allow_redirects=False, stream=True, verify=True) as response:
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        raise CheckinError("接口响应超过 1 MiB。")
                try:
                    body = json.loads(raw.decode("utf-8"), parse_float=Decimal)
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, UnicodeError, RecursionError):
                    raise CheckinError(f"HTTP {response.status_code}；响应不是 JSON 对象，可能需要网页验证。") from None
                return Response(response.status_code, body)
        except self.requests.exceptions.Timeout:
            raise CheckinError("请求超时；如已发送签到，不会重复提交。") from None
        except (self.requests.exceptions.RequestException, OSError, ValueError):
            raise CheckinError("网络、代理或 TLS 请求失败，请检查 PROXY 和连通性。") from None

    def close(self) -> None:
        self.session.close()


@dataclass(frozen=True)
class Status:
    protocol: str
    enabled: bool
    checked: bool
    can_check: bool = True
    period_key: str = ""
    reward: Decimal | None = None
    balance: Decimal | None = None
    checked_at: datetime | None = None

    def require_current(self) -> None:
        if self.period_key and self.period_key != period(self.protocol, now()):
            raise CheckinError("签到周期已变化或服务器状态过期；请稍后重跑。")


def parse_status(protocol: str, data: dict) -> Status:
    if protocol == "casa":
        configured_reward = data.get("reward")
        if (type(data.get("checked_in")) is not bool or isinstance(configured_reward, bool)
                or not isinstance(configured_reward, (int, Decimal))):
            raise CheckinError("福利站签到状态字段不匹配。")
        enabled = number(configured_reward, True) > 0
        # reward 是站点配置金额，不作为本次实际到账奖励。
        return Status(protocol, enabled, data["checked_in"], period_key=period(protocol, now()))
    if protocol == "pro":
        if type(data.get("enabled")) is not bool or type(data.get("checked_in_today")) is not bool:
            raise CheckinError("Sub2API Pro 状态字段不匹配。")
        minimum, maximum = number(data.get("reward_min"), True), number(data.get("reward_max"), True)
        if maximum < minimum:
            raise CheckinError("Sub2API Pro 奖励范围无效。")
        return Status(protocol, data["enabled"], data["checked_in_today"])
    if type(data.get("can_checkin")) is not bool:
        raise CheckinError("签到状态缺少 can_checkin。")
    key = data.get("period_key")
    if not isinstance(key, str) or key != period(protocol, now()):
        raise CheckinError("签到周期不匹配或状态已过期。")
    if protocol == "chatflows":
        reset = timestamp(data.get("next_reset_at"))
        expected = datetime.fromisoformat(key).replace(hour=12, tzinfo=BEIJING) + timedelta(days=1)
        if reset != expected:
            raise CheckinError("Chatflows 重置时间不匹配。")
        checked_at = timestamp(data["checked_in_at"]) if data.get("checked_in_at") else None
        balance = number(data["balance"]) if "balance" in data else None
        return Status(protocol, True, not data["can_checkin"], data["can_checkin"], key,
                      balance=balance, checked_at=checked_at)
    if type(data.get("enabled")) is not bool or type(data.get("checked_in")) is not bool:
        raise CheckinError("OmniAi 状态字段不匹配。")
    history = data.get("history")
    if not isinstance(history, list):
        raise CheckinError("OmniAi 状态缺少签到历史。")
    reward = None
    for item in history:
        if not isinstance(item, dict):
            raise CheckinError("签到历史格式错误。")
        if item.get("date") == key:
            if reward is not None:
                raise CheckinError("今日签到历史重复。")
            reward = number(item.get("amount"), True)
    return Status(protocol, data["enabled"], data["checked_in"], data["can_checkin"], key,
                  reward, number(data.get("balance")))


class Sub2ApiClient:
    def __init__(self, account: Account, http: HttpClient):
        self.account, self.http = account, http
        self.token = account.access_token

    def call(self, method: str, path: str, payload: dict | None = None) -> Response:
        return self.http.request(method, self.account.url + path, token=self.token, payload=payload)

    def authenticate(self) -> None:
        if not self.token:
            data = self.call("POST", "/api/v1/auth/login",
                             {"email": self.account.email, "password": self.account.password}).data()
            if data.get("requires_2fa") is True:
                raise CheckinError("账号需要二次验证，请在网页登录后改用 access_token。")
            access = data.get("access_token")
            if not isinstance(access, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", access):
                raise CheckinError("登录未返回访问令牌，可能需要验证码或二次验证；可改用 access_token。")
            self.token = access
        me = self.call("GET", "/api/v1/auth/me").data()
        if me.get("email") != self.account.email:
            raise CheckinError("登录身份与配置邮箱不符，停止签到。")

    def status(self, protocol: str) -> Status:
        requested_period = period(protocol, now())
        status = parse_status(protocol, self.call("GET", STATUS_PATHS[protocol]).data())
        if protocol == "casa" and status.period_key != requested_period:
            raise CheckinError("查询福利站状态时跨北京时间零点，请重跑核对；未重复提交签到。")
        return status

    def detect(self) -> Status:
        if self.account.protocol != "auto":
            return self.status(self.account.protocol)
        if urlsplit(self.account.url).hostname == "apikey.casa":
            return self.status("casa")
        matches, errors = [], []
        for path, protocols in ((STATUS_PATHS["pro"], ("pro",)),
                                (STATUS_PATHS["omniai"], ("omniai", "chatflows"))):
            try:
                data = self.call("GET", path).data()
            except CheckinError as exc:
                errors.append(f"{path}：{exc}")
                continue
            for protocol in protocols:
                try:
                    matches.append(parse_status(protocol, data))
                except CheckinError as exc:
                    errors.append(f"{protocol}：{exc}")
        if len(matches) != 1:
            detail = "匹配多个协议，请在账号配置中指定 protocol。" if matches else "未匹配已支持的签到协议。"
            raise CheckinError(detail + " ".join(errors))
        return matches[0]


@dataclass
class Result:
    account: Account
    status: str = "失败"
    protocol: str = ""
    reward: Decimal | None = None
    balance: Decimal | None = None
    detail: str = ""
    ok: bool = False

    def render(self) -> str:
        unit = "credits" if self.protocol == "chatflows" else "USD"
        lines = [f"{'✅' if self.ok else '⚠️'} {self.status}", self.account.url,
                 f"账号：{self.account.email}"]
        if self.protocol:
            lines.append(f"协议：{self.protocol}")
        if self.reward is not None:
            lines.append(f"实际奖励：{self.reward:f} {unit}")
        if self.balance is not None:
            lines.append(f"账户余额：{self.balance:f} {unit}")
        if self.detail:
            lines.append(f"说明：{self.detail}")
        return "\n".join(lines)


def process_account(account: Account, http: HttpClient) -> Result:
    result = Result(account)
    client = Sub2ApiClient(account, http)
    try:
        http.session.cookies.clear()
        client.authenticate()
        before = client.detect()
        result.protocol, result.balance = before.protocol, before.balance
        before.require_current()
        if before.checked:
            result.status, result.ok, result.reward = "已签到", True, before.reward
            return result
        if not before.enabled or not before.can_check or before.reward is not None:
            raise CheckinError("签到未启用、暂不可签或历史与状态矛盾；未发送签到。")
        post_error, applied, duplicate, reward = "", False, False, None
        try:
            response = client.call("POST", CHECKIN_PATHS[before.protocol])
            code = response.body.get("code")
            if before.protocol == "chatflows":
                duplicate = (response.status != 401 and code != 401
                             and (response.status == 409 or code == 409))
            else:
                duplicate = (before.protocol in {"pro", "omniai"} and response.status == 409 and code == 409
                             and (before.protocol != "pro"
                                  or response.body.get("reason") == "DAILY_CHECKIN_ALREADY_DONE"))
            if not duplicate:
                data = response.data()
                if before.protocol == "casa":
                    if not parse_status("casa", data).checked:
                        raise CheckinError("福利站签到响应仍显示未签到，需回读确认。")
                else:
                    reward = number(data.get("reward_amount" if before.protocol == "pro" else "amount"), True)
                if before.protocol == "pro":
                    timestamp(data.get("checked_in_at"))
                    number(data.get("new_balance"))
                applied = True
        except CheckinError as exc:
            post_error = str(exc)
        # POST 结果不明时只回读，不刷新认证、不重发签到。
        try:
            after = client.status(before.protocol)
            after.require_current()
        except CheckinError as exc:
            raise CheckinError(f"签到结果待确认；回读失败：{exc}；本次不重发 POST。{post_error}") from None
        result.balance = after.balance
        if before.period_key != after.period_key or not after.checked:
            raise CheckinError(f"签到结果待确认：周期已变化或回读仍未签到；本次不重发 POST。{post_error}")
        if before.protocol == "chatflows" and applied:
            if (after.checked_at is None or after.checked_at > now()
                    or period("chatflows", after.checked_at) != after.period_key):
                raise CheckinError("签到结果待确认：回读的领取时间不属于当前周期。")
        if applied and after.reward is not None and reward != after.reward:
            raise CheckinError("签到结果待确认：返回奖励与今日历史金额不一致。")
        result.reward = reward if applied else after.reward
        result.ok = applied or duplicate
        result.status = "签到成功" if applied else "已签到" if duplicate else "回读已签（POST 结果待确认）"
        result.detail = post_error
        if applied and before.protocol == "pro":
            result.balance = number(data["new_balance"])
    except CheckinError as exc:
        result.detail = str(exc)
    finally:
        client.token = ""
        http.session.cookies.clear()
    return result


def send_telegram(settings: Settings, http: HttpClient, text: str) -> bool:
    encoded = ("福利站 签到通知\n\n" + text).encode("utf-8")
    try:
        while encoded:
            part = encoded[:3500].decode("utf-8", errors="ignore")
            encoded = encoded[len(part.encode("utf-8")):]
            response = http.request("POST", f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
                                    payload={"chat_id": settings.telegram_chat_id, "text": part})
            if response.status != 200 or response.body.get("ok") is not True:
                return False
        return True
    except CheckinError:
        return False


@contextmanager
def execution_lock():
    directory = Path(__file__).resolve().parent / ".sub2api_checkin.lock"
    try:
        directory.mkdir(mode=0o700)
    except OSError:
        raise CheckinError("无法取得执行锁，请检查脚本目录权限或是否有其他实例；异常终止后请确认无实例再清理 .sub2api_checkin.lock。") from None
    try:
        yield
    finally:
        directory.rmdir()


def main() -> int:
    try:
        settings = Settings.from_env()
        with execution_lock():
            http = HttpClient(settings.proxy)
            try:
                results = []
                for account in settings.accounts:
                    result = process_account(account, http)
                    results.append(result)
                    print(result.render(), flush=True)
                    print()
                if settings.telegram_token:
                    text = "\n\n".join(r.render() for r in results)
                    if not send_telegram(settings, http, text):
                        print("Telegram 通知发送失败或未确认；请查看青龙日志，签到结果不受影响。", file=sys.stderr)
                return 0 if all(r.ok for r in results) else 1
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
