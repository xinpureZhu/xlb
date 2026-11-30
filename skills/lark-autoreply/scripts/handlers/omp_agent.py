#!/usr/bin/env python3
"""Handler that answers with an omp agent turn (non-interactive `omp -p`).

Tools are OFF by default: an autoreply driven by untrusted chat input must not
reach the filesystem or the network on its own. Pass --allow-tools only for
chats you trust, and remember every reply is sent from the user's own account.
"""

import argparse
import json
import os
import re
import subprocess
import sys

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

SYSTEM_PROMPT = (
    "你正在以飞书账号本人身份自动回复消息。要求：中文；不超过 80 字；"
    "只输出回复正文，不要加引号、不要解释过程、不要用 Markdown 表格；"
    "信息不足时直接问一个最关键的问题。"
)


def build_prompt(payload):
    lines = [
        "会话：%s（%s）" % (payload.get("chat_name") or "", payload.get("chat_id") or ""),
        "发送人：%s" % (payload.get("sender_name") or payload.get("sender_open_id") or ""),
        "消息类型：%s" % (payload.get("msg_type") or ""),
    ]
    if payload.get("mentions"):
        lines.append("消息中 @ 了：%s" % ", ".join(
            m.get("name") or m.get("open_id") or "" for m in payload["mentions"]))
    for key in ("image_key", "file_key", "file_name"):
        if payload.get(key):
            lines.append("%s：%s" % (key, payload[key]))
    lines.append("消息内容：")
    lines.append(payload.get("text") or "")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=os.environ.get("AUTOREPLY_MODEL", ""))
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--allow-tools", action="store_true")
    parser.add_argument("--cwd", default=os.environ.get("AUTOREPLY_OMP_CWD") or os.getcwd())
    args = parser.parse_args()

    payload = json.load(sys.stdin)
    command = [os.environ.get("OMP_CLI", "omp"), "-p", "--no-session", "--mode", "text",
               "--system-prompt", SYSTEM_PROMPT, "--cwd", args.cwd]
    if args.model:
        command += ["--model", args.model]
    if not args.allow_tools:
        command.append("--no-tools")
    command.append(build_prompt(payload))

    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=args.timeout)
    except FileNotFoundError:
        sys.stderr.write("omp CLI not found\n")
        return 3
    except subprocess.TimeoutExpired:
        sys.stderr.write("omp timed out after %ss\n" % args.timeout)
        return 4
    if proc.returncode != 0:
        sys.stderr.write((proc.stderr or "omp failed")[:500] + "\n")
        return proc.returncode

    reply = ANSI_RE.sub("", proc.stdout or "").strip()
    if reply:
        print(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())