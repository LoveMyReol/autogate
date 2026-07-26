#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
终端交互输出/输入体系（交互范式模仿 fscarmen/warp 脚本）：
  - hint()  黄色提示 / ok() 绿色成功 / warn() 黄色警告 / error() 红色错误
  - step()  流程进度行（如 "检查环境中……"）
  - reading() 彩色输入提示（对应 warp 脚本里的 reading 函数）
  - line()  分隔线，用于状态面板

只在 stdout 是交互终端且未设置 NO_COLOR 时上色；进了 systemd journal、
管道或日志文件的输出自动退回纯文本，不会混入 ANSI 转义码。
"""

import os
import sys

GREEN, YELLOW, RED, CYAN, BOLD, RESET = "32", "33", "31", "36", "1", "0"


def _tty():
    try:
        return sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    except Exception:
        return False


def paint(text, code):
    return "\033[{}m{}\033[0m".format(code, text) if _tty() else str(text)


def green(t):  return paint(t, GREEN)
def yellow(t): return paint(t, YELLOW)
def red(t):    return paint(t, RED)
def cyan(t):   return paint(t, CYAN)
def bold(t):   return paint(t, BOLD)


def hint(text):
    """黄色提示（对应 warp 脚本的 hint）。"""
    print(yellow(text))


def ok(text):
    """绿色成功信息。"""
    print(green(text))


def warn(text):
    """黄色警告，走 stderr。"""
    print(yellow(text), file=sys.stderr)


def error(text):
    """红色错误，走 stderr。"""
    print(red(text), file=sys.stderr)


def step(text):
    """流程进度行，如 "检查环境中……"。"""
    print(cyan(text))


def line(width=52):
    print("-" * width)


def reading(prompt):
    """彩色输入提示（对应 warp 脚本的 reading 函数）。
    Ctrl+D 当空输入处理；Ctrl+C 交给上层统一收尾。"""
    try:
        return input(yellow(" " + prompt)).strip()
    except EOFError:
        return ""


def clear():
    if _tty():
        os.system("clear")
