#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百度贴吧批量自动签到（零依赖，只需要 Python 3.8+）

流程：校验登录 → 拉取关注的吧 → 一键签到 → 复查并对漏签的吧逐个补签 → 汇总

BDUSS 获取方法：浏览器登录 tieba.baidu.com，按 F12 打开开发者工具，
在「应用程序 → Cookie → https://tieba.baidu.com」里找到 BDUSS，复制它的值（一般是 192 个字符）。

首次使用：
    python tieba_sign.py --save-bduss <BDUSS>   保存 BDUSS 到 config.json，并立即签到一次

以后每次只需运行：
    python tieba_sign.py

其它用法：
    python tieba_sign.py --bduss <BDUSS>        临时使用，不保存
    python tieba_sign.py --list                 只查看关注的吧和今日签到状态
    python tieba_sign.py --no-msign             跳过一键签到，逐个签到
    python tieba_sign.py --install-task 08:00   注册每天 08:00 自动运行的计划任务（仅 Windows）
    python tieba_sign.py --remove-task          删除上面的计划任务

BDUSS 读取顺序：--bduss 参数 → 环境变量 TIEBA_BDUSS / BDUSS → 配置文件里的 bduss 字段

退出码：0 全部已签到；1 有吧没签上；2 BDUSS 缺失或已失效
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# 接口与签名常量，与贴吧客户端 22.15.1.0 保持一致
APP_HOST = "https://tiebac.baidu.com"  # 手机客户端接口
WEB_HOST = "https://tieba.baidu.com"  # App 内嵌网页（hybrid）接口
CLIENT_VERSION = "22.15.1.0"
APP_SALT = b"tiebaclient!!!"
PC_SALT = b"36770b1f34c9bbf2e7d1a99d2b82fa9e"
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP1A.240505.004) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

BDUSS_LENGTH = 192  # BDUSS 的常见长度，只用来提醒是否复制完整
TASK_NAME = "TiebaSign"
DEFAULT_TASK_TIME = "08:00"
MAX_CONSECUTIVE_FAILURES = 5  # 逐个签到时连续失败这么多就停手，避免触发风控
ALREADY_SIGNED_CODES = {160002}  # 服务端表示"已经签过"的 error_code
ALREADY_SIGNED_HINTS = ("已经签到", "已签到", "签到过了")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "config.json"
DEFAULT_LOG = SCRIPT_DIR / "tieba_sign.log"

EXIT_OK, EXIT_SIGN_FAILED, EXIT_AUTH_FAILED = 0, 1, 2

log = logging.getLogger("tieba")


class TiebaError(Exception):
    """接口报错，或返回了意料之外的内容"""


class AuthError(TiebaError):
    """BDUSS 缺失或已失效"""


class TaskError(Exception):
    """计划任务操作失败"""


def sign_params(params: Sequence[Tuple[str, object]], salt: bytes) -> List[Tuple[str, object]]:
    """按客户端规则给参数追加签名：按键名排序拼成 k=v，末尾接上盐值后取 MD5"""
    md5 = hashlib.md5()
    for key, value in sorted(params):
        md5.update(f"{key}={value}".encode("utf-8"))
    md5.update(salt)
    return [*params, ("sign", md5.hexdigest())]


def _to_int(value: object, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _is_true(value: object) -> bool:
    """接口里的布尔字段有时是 0/1，有时是字符串，统一判断"""
    return str(value).strip().lower() not in ("", "0", "false", "none", "null")


@dataclass
class Forum:
    name: str  # 吧名，不带"吧"字，直接用作 kw 参数
    fid: int
    level: int
    is_signed: bool  # 今天是否已签到


class TiebaClient:
    """封装本程序用到的四个接口"""

    def __init__(self, bduss: str, timeout: float = 15.0) -> None:
        self._bduss = bduss
        self._timeout = timeout

    def _post(
        self,
        url: str,
        params: Sequence[Tuple[str, object]],
        headers: Optional[Dict[str, str]] = None,
        with_cookie: bool = False,
        retries: int = 3,
    ) -> Dict[str, object]:
        """POST 表单并解析 JSON。网络不通时重试，接口报错不重试"""
        body = urllib.parse.urlencode(params).encode("utf-8")
        req_headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}
        if with_cookie:
            req_headers["Cookie"] = "BDUSS=" + self._bduss
        req_headers.update(headers or {})

        last_error: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            request = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
            http_status = 200
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    raw = response.read()
            except urllib.error.HTTPError as e:
                http_status = e.code
                raw = e.read()
            except OSError as e:  # 断网、超时、连接被重置等
                last_error = e
                if attempt < retries:
                    time.sleep(1.5 * attempt)
                continue

            try:
                result = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                snippet = raw[:200].decode("utf-8", "replace")
                raise TiebaError(
                    f"接口返回了无法解析的内容（HTTP {http_status}，可能是验证码或风控页面）：{snippet}"
                ) from None
            if not isinstance(result, dict):
                raise TiebaError(f"接口返回了意料之外的格式（HTTP {http_status}）：{str(result)[:200]}")
            return result

        raise TiebaError(f"请求 {url} 失败（已重试 {retries} 次）：{last_error}")

    def login(self) -> Dict[str, object]:
        """用 BDUSS 换取当前账号信息，同时校验 BDUSS 是否有效"""
        params = sign_params(
            [("_client_version", CLIENT_VERSION), ("bdusstoken", self._bduss)], APP_SALT
        )
        result = self._post(f"{APP_HOST}/c/s/login", params)
        code = _to_int(result.get("error_code"), -1)
        if code != 0:
            raise AuthError(
                f"登录失败，BDUSS 可能已失效，请重新获取（error_code={code} {result.get('error_msg', '')}）"
            )
        user = result.get("user")
        return user if isinstance(user, dict) else {}

    def get_follow_forums(self) -> Tuple[List[Forum], bool]:
        """返回关注的吧列表（带今日是否已签到），以及列表是否被截断"""
        result = self._post(
            f"{WEB_HOST}/c/f/forum/forumGuide",
            [("sort_type", 3), ("call_from", 3)],
            headers={"Subapp-Type": "hybrid"},
            with_cookie=True,
        )
        code = _to_int(result.get("error_code"), -1)
        if code != 0:
            raise TiebaError(f"获取关注的吧失败（error_code={code} {result.get('error_msg', '')}）")
        if not _is_true(result.get("is_login")):
            raise AuthError("登录已失效，请重新获取 BDUSS")

        forums = []
        for item in result.get("like_forum") or []:
            if not isinstance(item, dict) or not item.get("forum_name"):
                continue
            forums.append(
                Forum(
                    name=str(item["forum_name"]),
                    fid=_to_int(item.get("forum_id")),
                    level=_to_int(item.get("level_id")),
                    is_signed=_is_true(item.get("is_sign")),
                )
            )
        return forums, _is_true(result.get("like_forum_has_more"))

    def msign(self) -> None:
        """一键签到（App 首页「一键签到」按钮背后的接口）"""
        result = self._post(
            f"{WEB_HOST}/c/c/forum/msign",
            [("_client_version", CLIENT_VERSION), ("subapp_type", "hybrid")],
            headers={"Subapp-Type": "hybrid"},
            with_cookie=True,
        )
        code = _to_int(result.get("error_code"), -1)
        nested = result.get("error") if isinstance(result.get("error"), dict) else {}
        nested_code = _to_int(nested.get("errno"))
        if code != 0 or nested_code != 0:
            message = result.get("error_msg") or nested.get("errmsg") or ""
            raise TiebaError(f"一键签到返回 error_code={code}：{message}")

    def sign_forum(self, fname: str) -> Tuple[bool, int, str]:
        """给单个吧签到，返回（是否成功, error_code, 说明）"""
        params = sign_params(
            [("_client_version", CLIENT_VERSION), ("kw", fname), ("_client_type", 20)], PC_SALT
        )
        result = self._post(f"{APP_HOST}/c/c/forum/sign", params, with_cookie=True)
        code = _to_int(result.get("error_code"), -1)
        if code == 0:
            info = result.get("user_info") if isinstance(result.get("user_info"), dict) else {}
            bonus = _to_int(info.get("sign_bonus_point"))
            return True, 0, f"经验 +{bonus}" if bonus > 0 else ""
        return False, code, str(result.get("error_msg", ""))


def sign_one_by_one(client: TiebaClient, todo: List[Forum], delay: float) -> None:
    """逐个签到。每个吧之间隔一小段时间，连续失败多次就停手"""
    total = len(todo)
    streak = 0
    for index, forum in enumerate(todo, 1):
        try:
            success, code, note = client.sign_forum(forum.name)
        except TiebaError as e:
            success, code, note = False, -1, str(e)

        if success:
            streak = 0
            log.info("[%d/%d] %s吧：成功%s", index, total, forum.name, f"（{note}）" if note else "",
                     extra={"detail": True})
        elif code in ALREADY_SIGNED_CODES or any(hint in note for hint in ALREADY_SIGNED_HINTS):
            streak = 0
            log.info("[%d/%d] %s吧：服务端提示已签过（%s）", index, total, forum.name, note or code,
                     extra={"detail": True})
        else:
            streak += 1
            log.warning("[%d/%d] %s吧：签到失败（error_code=%s）%s", index, total, forum.name, code, note)
            if streak >= MAX_CONSECUTIVE_FAILURES:
                log.error("连续 %d 个吧签到失败，可能触发了验证码或风控，已停止逐个签到", streak)
                return

        if index < total and delay > 0:
            time.sleep(delay * random.uniform(1.0, 1.3))


def print_forum_list(forums: List[Forum]) -> None:
    for forum in forums:
        status = "已签" if forum.is_signed else "未签"
        print(f"  [{status}] Lv.{forum.level:<3d} {forum.name}吧")


def run(args: argparse.Namespace, bduss: str) -> int:
    started = time.time()
    client = TiebaClient(bduss, timeout=args.timeout)

    user = client.login()
    log.info("登录成功：%s（uid %s）", user.get("name") or "未知昵称", user.get("id") or "?")

    forums, has_more = client.get_follow_forums()
    if not forums:
        log.info("当前账号没有关注任何吧，无需签到")
        return EXIT_OK

    signed_before = sum(1 for f in forums if f.is_signed)
    log.info("共关注 %d 个吧，今日已签 %d 个，待签 %d 个",
             len(forums), signed_before, len(forums) - signed_before)
    if has_more:
        log.warning("关注的吧超过了接口单次返回的上限（200 个），多出的吧不会处理")

    if args.list:
        print_forum_list(forums)
        return EXIT_OK
    if args.no_msign and args.only_msign:
        log.error("--no-msign 和 --only-msign 不能同时使用")
        return EXIT_SIGN_FAILED

    todo = [f for f in forums if not f.is_signed]
    if todo and not args.no_msign:
        try:
            client.msign()
            log.info("一键签到：成功")
        except TiebaError as e:
            log.warning("%s，改为逐个签到", e)
        # 以服务端的最新状态为准，找出还没签上的
        forums, _ = client.get_follow_forums()
        todo = [f for f in forums if not f.is_signed]

    if todo and not args.only_msign:
        log.info("逐个签到：%d 个", len(todo))
        sign_one_by_one(client, todo, args.delay)
        forums, _ = client.get_follow_forums()

    failed = [f"{f.name}吧" for f in forums if not f.is_signed]
    signed_now = len(forums) - len(failed)
    log.info("签到结束：已签 %d/%d（本次新签 %d，之前已签 %d，失败 %d），用时 %.1f 秒",
             signed_now, len(forums), signed_now - signed_before, signed_before, len(failed),
             time.time() - started)
    if failed:
        shown = "、".join(failed[:30]) + ("…" if len(failed) > 30 else "")
        log.error("没签上的吧（%d 个）：%s", len(failed), shown)
        return EXIT_SIGN_FAILED
    return EXIT_OK


def normalize_bduss(text: str) -> str:
    """去掉粘贴时带上的空白和引号"""
    return text.strip().strip("\"'").strip()


def read_config(path: Path) -> Dict[str, object]:
    if not path.is_file():
        return {}
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("配置文件 %s 读不出来，按空配置处理", path)
        return {}
    return config if isinstance(config, dict) else {}


def resolve_bduss(args: argparse.Namespace) -> str:
    """按 --bduss 参数 → 环境变量 → 配置文件的顺序查找 BDUSS"""
    if args.bduss or args.save_bduss:
        return normalize_bduss(args.bduss or args.save_bduss)
    for key in ("TIEBA_BDUSS", "BDUSS"):
        if os.environ.get(key, "").strip():
            return normalize_bduss(os.environ[key])
    config = read_config(args.config)
    return normalize_bduss(str(config.get("bduss") or ""))


def save_config(path: Path, bduss: str) -> None:
    config = read_config(path)
    config["bduss"] = bduss
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("BDUSS 已保存到 %s（这个文件等于账号凭证，不要发给别人）", path)


class ConsoleFormatter(logging.Formatter):
    """控制台输出：普通信息不带级别名，警告和错误带上"""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return f"[{record.levelname}] {text}" if record.levelno >= logging.WARNING else text


class DetailFilter(logging.Filter):
    """过滤掉逐个签到的明细行，加 -v 时才显示"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(record, "detail", False)


def running_without_console() -> bool:
    """是否以 pythonw（无窗口）方式运行"""
    return sys.stdout is None or sys.stderr is None or Path(sys.executable).stem.lower() == "pythonw"


def setup_logging(log_file: Optional[Path], verbose: bool) -> None:
    log.setLevel(logging.DEBUG)

    if not running_without_console():
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        console.setFormatter(ConsoleFormatter("%(asctime)s %(message)s", "%H:%M:%S"))
        if not verbose:
            console.addFilter(DetailFilter())
        log.addHandler(console)

    if log_file is None:
        return
    try:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
    except OSError as e:  # 目录只读等情况
        log.warning("写不了日志文件 %s：%s", log_file, e)
        return
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(file_handler)


def _python_for_task() -> Tuple[Path, bool]:
    """计划任务优先用 pythonw.exe，到点运行时不弹黑窗口。返回（解释器路径, 是否静默）"""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if pythonw.is_file():
        return pythonw, True
    return Path(sys.executable), False


def _ps_literal(text: str) -> str:
    """转成 PowerShell 单引号字符串（内部的单引号写成两个）"""
    return "'" + text.replace("'", "''") + "'"


def _normalize_time(text: str) -> str:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text.strip())
    if not match:
        raise TaskError(f"时间格式不对：{text!r}，请写成 HH:MM，例如 08:30")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def install_task(name: str, at: str) -> None:
    """注册每天定时运行的计划任务。当前用户登录状态下运行，错过的那次会在开机后尽快补跑"""
    if os.name != "nt":
        raise TaskError("计划任务功能仅支持 Windows，其它系统请用 cron")
    at = _normalize_time(at)

    python, silent = _python_for_task()
    script = Path(__file__).resolve()
    quote = '"'
    script_arg = f"{quote}{script}{quote}"

    # 用 PowerShell 注册可以顺便放开"电池供电时不运行"，并用上"错过的尽快补跑"
    commands = [
        "$ErrorActionPreference = 'Stop'",
        f"$action = New-ScheduledTaskAction -Execute {_ps_literal(str(python))} -Argument {_ps_literal(script_arg)}",
        f"$trigger = New-ScheduledTaskTrigger -Daily -At {_ps_literal(at)}",
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable",
        f"Register-ScheduledTask -TaskName {_ps_literal(name)} -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null",
    ]
    encoded = base64.b64encode("; ".join(commands).encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL, capture_output=True,
    )
    if result.returncode != 0:
        # PowerShell 不可用时退回 schtasks（功能少一些：电池供电时不运行）
        fallback = subprocess.run(
            ["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", at, "/TN", name,
             "/TR", f"{quote}{python}{quote} {script_arg}"],
            stdin=subprocess.DEVNULL, capture_output=True,
        )
        if fallback.returncode != 0:
            detail = (result.stderr or fallback.stderr or b"").decode("mbcs", "replace").strip()
            raise TaskError(f"创建计划任务失败：{detail or '未知错误'}")

    print(f"已创建计划任务「{name}」：每天 {at} 自动签到"
          + ("（后台静默运行，结果写入日志文件）" if silent else ""))
    print(f"想换个时间：python {script.name} --install-task 20:30；想取消：python {script.name} --remove-task")


def remove_task(name: str) -> None:
    result = subprocess.run(
        ["schtasks", "/Delete", "/F", "/TN", name], stdin=subprocess.DEVNULL, capture_output=True
    )
    if result.returncode != 0:
        raise TaskError(f"删除计划任务「{name}」失败，可能它并不存在")
    print(f"已删除计划任务「{name}」")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="百度贴吧批量自动签到",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="获取 BDUSS：浏览器登录 tieba.baidu.com → F12 → 应用程序 → Cookie → 复制 BDUSS 的值",
    )
    parser.add_argument("--bduss", metavar="BDUSS", help="本次运行使用的 BDUSS（不保存）")
    parser.add_argument("--save-bduss", metavar="BDUSS", help="把 BDUSS 保存到配置文件，以后运行无需再填")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="配置文件路径（默认：脚本同目录的 config.json）")
    parser.add_argument("--list", action="store_true", help="只列出关注的吧和今日签到状态，不签到")
    parser.add_argument("--no-msign", action="store_true", help="跳过一键签到，直接逐个签到")
    parser.add_argument("--only-msign", action="store_true", help="只做一键签到，不逐个补签")
    parser.add_argument("--delay", type=float, default=1.0, metavar="秒",
                        help="逐个签到时每个吧之间的间隔（默认：1 秒）")
    parser.add_argument("--timeout", type=float, default=15.0, metavar="秒",
                        help="单个请求的超时时间（默认：15 秒）")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, metavar="文件",
                        help="日志文件路径（默认：脚本同目录的 tieba_sign.log）")
    parser.add_argument("--no-log", action="store_true", help="不写日志文件")
    parser.add_argument("-v", "--verbose", action="store_true", help="在屏幕上也显示每个吧的签到明细")
    parser.add_argument("--install-task", nargs="?", const=DEFAULT_TASK_TIME, default=None, metavar="HH:MM",
                        help=f"注册每天定时运行的计划任务（默认 {DEFAULT_TASK_TIME}），注册后不执行签到")
    parser.add_argument("--remove-task", action="store_true", help="删除计划任务")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    if running_without_console():  # pythonw 下没有控制台，print 会报错，换成空设备
        devnull = open(os.devnull, "w")
        sys.stdout = sys.stdout or devnull
        sys.stderr = sys.stderr or devnull
    else:
        try:
            sys.stdout.reconfigure(errors="replace")  # 控制台显示不了的字符用 ? 代替，避免报错
        except AttributeError:
            pass

    if args.remove_task:
        try:
            remove_task(TASK_NAME)
        except TaskError as e:
            print(f"[错误] {e}")
            return EXIT_SIGN_FAILED
        return EXIT_OK
    if args.install_task is not None:
        try:
            install_task(TASK_NAME, args.install_task)
        except TaskError as e:
            print(f"[错误] {e}")
            return EXIT_SIGN_FAILED
        return EXIT_OK

    setup_logging(None if args.no_log else args.log, args.verbose)

    try:
        if args.save_bduss:
            save_config(args.config, normalize_bduss(args.save_bduss))
        bduss = resolve_bduss(args)
        if not bduss:
            log.error("没有找到 BDUSS。获取方法：浏览器登录 tieba.baidu.com → F12 → 应用程序 → Cookie → 复制 BDUSS 的值，"
                      "然后运行：python tieba_sign.py --save-bduss <BDUSS>")
            return EXIT_AUTH_FAILED
        if len(bduss) != BDUSS_LENGTH:
            log.warning("BDUSS 长度是 %d（一般是 %d），请确认是否复制完整", len(bduss), BDUSS_LENGTH)
        return run(args, bduss)
    except AuthError as e:
        log.error("%s", e)
        return EXIT_AUTH_FAILED
    except TiebaError as e:
        log.error("%s", e)
        return EXIT_SIGN_FAILED
    except OSError as e:  # 配置文件、日志文件读写失败等
        log.error("读写文件失败：%s", e)
        return EXIT_SIGN_FAILED
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
