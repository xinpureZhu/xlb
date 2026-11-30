#!/usr/bin/env python3
"""以本人飞书身份 @Sentinel 提问，并等待其话题内的结论卡片。

链路（2026-11-25 实测）：
  1. 用 user_access_token POST /open-apis/im/v1/messages 发一条带 <at> 的文本消息；
  2. 响应里拿 message_id + thread_id；
  3. 轮询 im +threads-messages-list 直到 Sentinel 回交互卡片（或超时）；
  4. 打印结论原文。

用法：
  python3 ask_sentinel.py --question "AI 分支怎么归档？"
  python3 ask_sentinel.py --question "..." --dry-run          # 只打印将执行的请求
  python3 ask_sentinel.py --thread omt_xxx --read-only        # 只读取已有话题的结论
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any, Callable, Iterable

DEFAULT_CHAT_ID = "oc_347e3b9811d978d5cd82f9db3ea691c0"
DEFAULT_AGENT_NAME = "Sentinel"
DEFAULT_AGENT_OPEN_ID = "ou_4b3a46ad9a3a30f919cda6dddf0352fc"
MESSAGES_PATH = "/open-apis/im/v1/messages"
FINAL_MARKERS = ("结论有用吗", "<card", '"tag":"interactive"')

Runner = Callable[[list[str]], str]


class LarkCliError(RuntimeError):
    pass


def cli_runner(args: list[str]) -> str:
    proc = subprocess.run(["lark-cli", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise LarkCliError(f"lark-cli {' '.join(args[:3])} failed: {detail}")
    return proc.stdout


def _loads(raw: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:  # pragma: no cover - 依赖外部输出
        raise LarkCliError(f"lark-cli returned non-JSON: {raw[:200]}") from exc
    if isinstance(obj, dict) and obj.get("ok") is False:
        raise LarkCliError(json.dumps(obj.get("error", obj), ensure_ascii=False))
    return obj


def build_question_text(question: str, agent_open_id: str, agent_name: str = DEFAULT_AGENT_NAME) -> str:
    text = (question or "").strip()
    if not text:
        raise ValueError("question is empty")
    return f'<at user_id="{agent_open_id}">{agent_name}</at> {text}'


def resolve_agent_open_id(messages: Iterable[dict[str, Any]], name: str = DEFAULT_AGENT_NAME) -> str | None:
    target = name.strip().lower()
    for message in messages:
        for mention in message.get("mentions") or []:
            if str(mention.get("name", "")).strip().lower() == target and mention.get("id"):
                return str(mention["id"])
    return None


def _thread_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return list(data.get("messages") or [])


def thread_answers(payload: dict[str, Any], self_id: str) -> list[dict[str, Any]]:
    answers = [m for m in _thread_messages(payload) if (m.get("sender") or {}).get("id") != self_id]
    return sorted(answers, key=lambda m: str(m.get("create_time", "")))


def is_final(message: dict[str, Any]) -> bool:
    if message.get("msg_type") == "interactive":
        return True
    content = str(message.get("content") or "")
    return any(marker in content for marker in FINAL_MARKERS)


def pick_final(answers: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    final = None
    for message in answers:
        if is_final(message):
            final = message
    return final


def send_question(runner: Runner, chat_id: str, text: str) -> dict[str, Any]:
    body = {
        "receive_id": chat_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }
    raw = runner([
        "api", "POST", MESSAGES_PATH,
        "--as", "user",
        "--params", json.dumps({"receive_id_type": "chat_id"}, separators=(",", ":")),
        "--data", json.dumps(body, ensure_ascii=False),
    ])
    payload = _loads(raw)
    data = payload.get("data") or {}
    if not data.get("message_id"):
        raise LarkCliError(f"unexpected send response: {raw[:300]}")
    return data


def fetch_thread(runner: Runner, thread_id: str) -> dict[str, Any]:
    raw = runner([
        "im", "+threads-messages-list",
        "--thread", thread_id,
        "--as", "user",
        "--sort", "asc",
        "--page-size", "50",
    ])
    return _loads(raw)


def ask(
    runner: Runner,
    *,
    chat_id: str,
    question: str,
    agent_open_id: str,
    agent_name: str = DEFAULT_AGENT_NAME,
    wait_sec: int = 300,
    interval: int = 10,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    sent = send_question(runner, chat_id, build_question_text(question, agent_open_id, agent_name))
    thread_id = sent.get("thread_id") or ""
    self_id = str((sent.get("sender") or {}).get("id") or "")
    result: dict[str, Any] = {"message_id": sent["message_id"], "thread_id": thread_id, "answer": None, "answers": [], "timed_out": False}
    if wait_sec <= 0 or not thread_id:
        return result

    interval = max(1, interval)
    max_polls = max(1, wait_sec // interval)
    for poll in range(max_polls):
        payload = fetch_thread(runner, thread_id)
        answers = thread_answers(payload, self_id)
        result["answers"] = answers
        final = pick_final(answers)
        if final:
            result["answer"] = final
            return result
        if poll < max_polls - 1:
            sleep(interval)
    result["timed_out"] = True
    return result


def read_thread(runner: Runner, *, thread_id: str, self_id: str) -> dict[str, Any]:
    payload = fetch_thread(runner, thread_id)
    answers = thread_answers(payload, self_id)
    return {"thread_id": thread_id, "answer": pick_final(answers), "answers": answers}


def current_user_open_id(runner: Runner) -> str:
    try:
        payload = _loads(runner(["auth", "status"]))
    except LarkCliError:
        return ""
    return str(payload.get("userOpenId") or "")


def render(result: dict[str, Any], *, as_json: bool) -> str:
    if as_json:
        return json.dumps(result, ensure_ascii=False, indent=2)
    lines = [f"message_id: {result.get('message_id', '-')}", f"thread_id: {result.get('thread_id', '-')}"]
    answer = result.get("answer")
    if answer:
        lines += ["--- Sentinel 结论 ---", str(answer.get("content", ""))]
    elif result.get("timed_out"):
        partial = result.get("answers") or []
        lines.append("--- 超时：仅收到部分回复 ---")
        if partial:
            lines.append(str(partial[-1].get("content", "")))
    else:
        lines.append("--- 尚未收到结论 ---")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="@Sentinel 提问并取结论（个人身份）")
    parser.add_argument("--question", help="要问 Sentinel 的问题")
    parser.add_argument("--thread", help="已有话题 id（omt_xxx），直接读取/等待结论")
    parser.add_argument("--chat-id", default=DEFAULT_CHAT_ID)
    parser.add_argument("--agent-name", default=DEFAULT_AGENT_NAME)
    parser.add_argument("--agent-open-id", default=DEFAULT_AGENT_OPEN_ID)
    parser.add_argument("--wait-sec", type=int, default=300)
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--read-only", action="store_true", help="只读：不发送消息")
    parser.add_argument("--dry-run", action="store_true", help="打印将执行的请求，不发送")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    if not args.question and not args.thread:
        parser.error("需要 --question 或 --thread")
    if args.read_only and not args.thread:
        parser.error("--read-only 需要配合 --thread")

    try:
        if args.dry_run:
            text = build_question_text(args.question or "", args.agent_open_id, args.agent_name)
            body = {"receive_id": args.chat_id, "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False)}
            print(json.dumps({
                "argv": ["lark-cli", "api", "POST", MESSAGES_PATH, "--as", "user",
                         "--params", json.dumps({"receive_id_type": "chat_id"}, separators=(",", ":")),
                         "--data", json.dumps(body, ensure_ascii=False)],
                "text": text,
            }, ensure_ascii=False, indent=2))
            return 0

        if args.read_only:
            self_id = current_user_open_id(cli_runner)
            result = read_thread(cli_runner, thread_id=args.thread, self_id=self_id)
        elif args.thread:
            self_id = current_user_open_id(cli_runner)
            result = {"thread_id": args.thread, "answer": None, "answers": [], "timed_out": False}
            for poll in range(max(1, args.wait_sec // max(1, args.interval))):
                result = read_thread(cli_runner, thread_id=args.thread, self_id=self_id)
                if result["answer"]:
                    break
                time.sleep(max(1, args.interval))
        else:
            result = ask(cli_runner, chat_id=args.chat_id, question=args.question,
                         agent_open_id=args.agent_open_id, agent_name=args.agent_name,
                         wait_sec=args.wait_sec, interval=args.interval)
        print(render(result, as_json=args.json))
        return 0
    except (LarkCliError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())