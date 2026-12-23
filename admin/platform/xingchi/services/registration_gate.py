"""星驰「自动注册」总闸（2026-12-23 起默认关闭）。

## 为什么关

站点注册已要求**邮箱验证码**：程序化建号拿不到验证码，
批量注册 / 单次随机注册 / 边封边蹬自动补号（xingchi_autofill）全部停用。
留着入口只会让任务一遍遍起浏览器、撞验证码、刷失败日志。

## 不受影响

人工登录抓取（browser-login / login-capture 的 login 模式）、导入凭据、
签到 / 兑奖 / 刷新额度 / 补建 key 一律照旧。

## 以后怎么开

计划是让用户自己填**临时邮箱 API**，由它取验证码再走完注册。
实现好之后显式设 XINGCHI_AUTO_REGISTER=1 打开本闸即可；
default 关闭是刻意的：没有验证码来源时打开只会失败。
"""
from __future__ import annotations

import os

#: 打开总闸的环境变量（默认关闭）。
AUTO_REGISTER_ENV = "XINGCHI_AUTO_REGISTER"

#: 关闭时对外统一的说明（控制台入口消失后的兜底报错、任务 skipped 原因）。
DISABLED_MESSAGE = (
    "星驰自动注册已停用：站点注册现已要求邮箱验证码，程序化建号无法完成。"
    "请改用「浏览器登录」或「导入账号」加号；后续支持自填临时邮箱 API 后再开放。"
)

_TRUE = frozenset({"1", "true", "yes", "on"})


def enabled() -> bool:
    """自动注册是否可用。默认 False；只有显式设 XINGCHI_AUTO_REGISTER 才打开。"""
    return (os.environ.get(AUTO_REGISTER_ENV) or "").strip().lower() in _TRUE


def disabled_message() -> str:
    """关闭时的对外说明（开启时返回空串）。"""
    return "" if enabled() else DISABLED_MESSAGE
