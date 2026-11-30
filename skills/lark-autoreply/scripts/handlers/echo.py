#!/usr/bin/env python3
"""Handler contract example: read the message payload on stdin, print a reply.

Contract: JSON object on stdin, plain reply text on stdout. Empty stdout = stay
silent (the daemon records `empty_reply` and sends nothing). Non-zero exit =
handler failure, logged, no reply sent.
"""

import json
import sys


def main():
    payload = json.load(sys.stdin)
    text = (payload.get("text") or "").strip()
    kind = payload.get("msg_type") or "unknown"
    sender = payload.get("sender_name") or payload.get("sender_open_id") or "?"
    if not text:
        return 0
    print("已收到 %s 消息（来自 %s）：%s" % (kind, sender, text))
    return 0


if __name__ == "__main__":
    sys.exit(main())