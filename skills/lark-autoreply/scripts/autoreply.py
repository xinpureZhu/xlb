#!/usr/bin/env python3
"""Personal-account Feishu autoreply daemon.

Runs as the *user* identity (user_access_token via lark-cli) so replies appear
to come from the real person, not from a bot. Feishu only pushes
`im.message.receive_v1` to app bots, so user identity must poll
`GET /open-apis/im/v1/messages` and reply through
`POST /open-apis/im/v1/messages/{id}/reply`.

All API access goes through `lark-cli`, which owns token storage/refresh —
this script never touches secrets.

Usage:
    python3 autoreply.py --config config.json --once --dry-run
    python3 autoreply.py --config config.json
"""

import argparse
import collections
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time

LARK_CLI = os.environ.get("LARK_CLI", "lark-cli")
DEFAULT_STATE = "~/.local/state/lark-autoreply/state.json"
MAX_SEEN_PER_CHAT = 500
MAX_PAGE_SIZE = 50
MAX_PAGES = 3
MENTION_KEY_RE = re.compile(r"@_(?:user_\d+|all)")
APP_SENDER_TYPES = {"app", "bot"}
THROTTLE_CODES = {99991400, 230020, 11232}
DLP_CODES = {230022, 230028}
MAX_RETRIES = 3
BACKOFF_BASE_SEC = 2
BACKOFF_CAP_SEC = 300


class LarkError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- lark-cli I/O


class LarkCli:
    """Thin wrapper over `lark-cli api` using the user identity."""

    def __init__(self, cli=LARK_CLI, timeout=90, min_interval_ms=200):
        self.cli = cli
        self.timeout = timeout
        self.min_interval_ms = min_interval_ms
        self._name_cache = {}
        self._last_call = 0.0

    def api(self, method, path, params=None, data=None):
        if self.min_interval_ms:
            wait = self.min_interval_ms / 1000.0 - (time.time() - self._last_call)
            if wait > 0:
                time.sleep(wait)
        self._last_call = time.time()
        args = [self.cli, "api", method, path, "--as", "user"]
        if params:
            args += ["--params", json.dumps(params, ensure_ascii=False)]
        if data:
            args += ["--data", json.dumps(data, ensure_ascii=False)]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout)
        except FileNotFoundError:
            raise LarkError("%s not found on PATH" % self.cli)
        except subprocess.TimeoutExpired:
            raise LarkError("lark-cli timed out after %ss" % self.timeout)
        out = (proc.stdout or "").strip()
        try:
            res = json.loads(out)
        except json.JSONDecodeError:
            raise LarkError("lark-cli returned non-JSON: %s" % ((out or proc.stderr or "")[:300]))
        if res.get("code") != 0:
            raise LarkError(res.get("msg") or "api error", code=res.get("code"))
        return res.get("data") or {}

    def me(self):
        proc = subprocess.run([self.cli, "auth", "status"], capture_output=True, text=True,
                              timeout=60)
        try:
            return json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            raise LarkError("cannot read `lark-cli auth status`: %s" % (proc.stderr or "")[:300])

    def list_messages(self, chat_id, start_time_ms, page_size=MAX_PAGE_SIZE):
        """Messages at or after start_time_ms, oldest first."""
        items, token = [], None
        for _ in range(MAX_PAGES):
            params = {
                "container_id_type": "chat",
                "container_id": chat_id,
                "sort_type": "ByCreateTimeAsc",
                "page_size": page_size,
            }
            if token:
                params["page_token"] = token
            else:
                params["start_time"] = str(max(0, start_time_ms // 1000))
                params["end_time"] = str(int(time.time()) + 60)
            data = self.api("GET", "/open-apis/im/v1/messages", params=params)
            items.extend(data.get("items") or [])
            token = data.get("page_token")
            if not data.get("has_more") or not token:
                break
        items.sort(key=lambda m: int(m.get("create_time") or 0))
        return items

    def reply_message(self, message_id, text, uuid=None):
        payload = {"msg_type": "text",
                   "content": json.dumps({"text": text}, ensure_ascii=False)}
        if uuid:
            payload["uuid"] = uuid
        return self.api("POST", "/open-apis/im/v1/messages/%s/reply" % message_id, data=payload)

    def send_message(self, chat_id, text, uuid=None):
        payload = {"receive_id": chat_id,
                   "msg_type": "text",
                   "content": json.dumps({"text": text}, ensure_ascii=False)}
        if uuid:
            payload["uuid"] = uuid
        return self.api("POST", "/open-apis/im/v1/messages",
                        params={"receive_id_type": "chat_id"}, data=payload)

    def user_name(self, open_id):
        if not open_id:
            return ""
        if open_id in self._name_cache:
            return self._name_cache[open_id]
        name = open_id
        try:
            data = self.api("GET", "/open-apis/contact/v3/users/%s" % open_id,
                            params={"user_id_type": "open_id"})
            user = data.get("user") or {}
            name = user.get("name") or open_id
        except LarkError:
            pass  # external users / missing scope: fall back to open_id
        self._name_cache[open_id] = name
        return name


# ------------------------------------------------------------ message parsing


def _body(msg):
    raw = (msg.get("body") or {}).get("content") or "{}"
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {"text": str(value)}
    except json.JSONDecodeError:
        return {"text": raw}


def _elem_text(elem):
    if not isinstance(elem, dict):
        return ""
    tag = elem.get("tag")
    if tag in ("text", "a", "code"):
        return elem.get("text") or elem.get("href") or ""
    if tag == "at":
        return "@" + (elem.get("user_name") or elem.get("user_id") or "")
    if tag == "img":
        return "[图片]"
    if tag == "media":
        return "[视频]"
    if tag == "emotion":
        return "[表情]"
    if tag == "hr":
        return "\n"
    if tag in ("md",):
        return elem.get("text") or ""
    return elem.get("text") or ""


def _flatten_chunks(rows):
    lines = []
    for row in rows or []:
        if isinstance(row, list):
            line = "".join(_elem_text(e) for e in row)
        else:
            line = _elem_text(row)
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def _flatten_card(body):
    parts = [body.get("title") or ""]
    if body.get("elements"):
        parts.append(_flatten_chunks(body.get("elements")))
    if body.get("content"):
        parts.append(_flatten_chunks(body.get("content")))
    return "\n".join(p for p in parts if p).strip()


def _mention_ids(mention):
    """Mention ids appear both as {"open_id": ...} and as {"id": "ou_...", "id_type": ...}."""
    ident = mention.get("id")
    if isinstance(ident, dict):
        return {v for v in ident.values() if isinstance(v, str) and v}
    if isinstance(ident, str) and ident:
        return {ident}
    return set()


def _mention_open_id(mention):
    ident = mention.get("id")
    if isinstance(ident, dict):
        return ident.get("open_id") or ""
    if isinstance(ident, str) and mention.get("id_type") in (None, "open_id"):
        return ident
    return ""


def _mention_matches(mention, me):
    if not me:
        return False
    mine = {me[f] for f in ("open_id", "union_id", "user_id") if me.get(f)}
    if mine & _mention_ids(mention):
        return True
    return bool(me.get("name")) and mention.get("name") == me.get("name")


def flatten(msg, me=None):
    """Normalize any Feishu message into text plus the few fields a handler needs."""
    msg_type = msg.get("msg_type") or "unknown"
    body = _body(msg)
    text = ""
    if msg_type == "text":
        text = body.get("text") or ""
    elif msg_type == "post":
        title = body.get("title") or ""
        chunks = _flatten_chunks(body.get("content"))
        text = "\n".join(p for p in (title, chunks) if p)
    elif msg_type == "image":
        text = "[图片]"
    elif msg_type == "file":
        text = "[文件] %s" % (body.get("file_name") or "")
    elif msg_type == "audio":
        text = "[语音]"
    elif msg_type == "media":
        text = "[视频] %s" % (body.get("file_name") or "")
    elif msg_type == "sticker":
        text = "[表情]"
    elif msg_type == "interactive":
        text = _flatten_card(body)
    elif msg_type in ("share_chat", "share_user"):
        text = "[分享]"
    elif msg_type == "merge_forward":
        text = "[合并转发]"
    elif msg_type == "system":
        text = body.get("text") or ""
    else:
        text = json.dumps(body, ensure_ascii=False)[:500]

    mentions = msg.get("mentions") or []
    at_me = any(_mention_matches(m, me) for m in mentions) or (
        bool(me and me.get("name")) and ("@" + me["name"]) in (body.get("text") or ""))

    flat = {
        "message_id": msg.get("message_id"),
        "chat_id": msg.get("chat_id"),
        "msg_type": msg_type,
        "create_time": int(msg.get("create_time") or 0),
        "sender_open_id": (msg.get("sender") or {}).get("id") or "",
        "sender_type": (msg.get("sender") or {}).get("sender_type") or "user",
        "at_me": at_me,
        "mentions": [{"open_id": _mention_open_id(m),
                      "name": m.get("name") or ""} for m in mentions],
        "text": MENTION_KEY_RE.sub("", text).strip(),
    }
    for key in ("image_key", "file_key", "file_name", "duration"):
        if body.get(key):
            flat[key] = body[key]
    root = msg.get("root_id") or ""
    flat["thread_root_id"] = root or msg.get("message_id") or ""
    return flat


# ----------------------------------------------------------------- state file


class State:
    def __init__(self, path, data=None):
        self.path = path
        self.data = data or {"version": 1, "chats": {}}

    @classmethod
    def load(cls, path):
        try:
            with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            data = {"version": 1, "chats": {}}
        data.setdefault("version", 1)
        data.setdefault("chats", {})
        return cls(path, data)

    def save(self):
        path = os.path.expanduser(self.path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.replace(tmp, path)

    def _chat(self, chat_id):
        return self.data["chats"].setdefault(
            chat_id, {"cursor": 0, "seen": [], "replies": []})

    def cursor(self, chat_id):
        return int(self._chat(chat_id).get("cursor") or 0)

    def set_cursor(self, chat_id, ts):
        chat = self._chat(chat_id)
        chat["cursor"] = max(int(chat.get("cursor") or 0), int(ts))

    def seen(self, chat_id, message_id):
        return message_id in self._chat(chat_id).get("seen", [])

    def mark_seen(self, chat_id, message_id):
        chat = self._chat(chat_id)
        seen = chat.setdefault("seen", [])
        if message_id in seen:
            return False
        seen.append(message_id)
        del seen[:-MAX_SEEN_PER_CHAT]
        return True

    def failures(self, chat_id):
        return int(self._chat(chat_id).get("failures") or 0)

    def retry_after(self, chat_id):
        return int(self._chat(chat_id).get("retry_after") or 0)

    def record_failure(self, chat_id, now_ms):
        chat = self._chat(chat_id)
        count = int(chat.get("failures") or 0) + 1
        chat["failures"] = count
        delay = min(BACKOFF_CAP_SEC, BACKOFF_BASE_SEC ** count)
        chat["retry_after"] = now_ms + delay * 1000
        return count

    def reset_failures(self, chat_id):
        chat = self._chat(chat_id)
        chat["failures"] = 0
        chat["retry_after"] = 0

    def replies_in_last_hour(self, chat_id, now_ms):
        cutoff = now_ms - 3_600_000
        stamps = [t for t in self._chat(chat_id).get("replies", []) if t > cutoff]
        self._chat(chat_id)["replies"] = stamps
        return len(stamps)

    def record_reply(self, chat_id, now_ms):
        self._chat(chat_id).setdefault("replies", []).append(int(now_ms))


# --------------------------------------------------------------- reply policy


def _hm(value):
    hour, minute = value.strip().split(":")
    return int(hour) * 60 + int(minute)


def in_quiet_hours(ranges, now_ms):
    if not ranges:
        return False
    local = datetime.datetime.fromtimestamp(now_ms / 1000.0)
    current = local.hour * 60 + local.minute
    for item in ranges:
        if "-" not in item:
            continue
        start, end = (_hm(x) for x in item.split("-", 1))
        if start <= end:
            if start <= current < end:
                return True
        elif current >= start or current < end:
            return True
    return False


def matches(rule, text):
    rule = rule or {"type": "any"}
    kind = rule.get("type", "any")
    pattern = rule.get("pattern") or ""
    if kind == "any":
        return True
    if kind == "keyword":
        return pattern.lower() in text.lower()
    if kind == "regex":
        return re.search(pattern, text) is not None
    raise ValueError("unknown match type: %s" % kind)


def should_process(chat_cfg, msg, me, flat, safety):
    """Why a message should (or should not) get a reply. Returns (ok, reason)."""
    if safety.get("skip_app_senders", True) and flat["sender_type"] in APP_SENDER_TYPES:
        return False, "app_sender"
    if me.get("open_id") and flat["sender_open_id"] == me["open_id"]:
        return False, "self"
    if chat_cfg.get("require_mention") and not flat["at_me"]:
        return False, "no_mention"
    if not flat["text"]:
        return False, "empty_text"
    if not matches(chat_cfg.get("match"), flat["text"]):
        return False, "no_match"
    return True, "ok"


def safe_format(template, mapping):
    values = collections.defaultdict(str, {k: ("" if v is None else v)
                                           for k, v in mapping.items()})
    return str(template).format_map(values)


def render_reply(chat_cfg, flat, chat_name, me, client):
    reply_cfg = chat_cfg.get("reply") or {"type": "template", "text": "收到：{text}"}
    kind = reply_cfg.get("type", "template")
    if kind == "template":
        return safe_format(reply_cfg.get("text", "收到：{text}"), {
            "text": flat["text"],
            "msg_type": flat["msg_type"],
            "sender": flat["sender_open_id"],
            "sender_name": (client.user_name(flat["sender_open_id"])
                            if reply_cfg.get("resolve_sender_name") else flat["sender_open_id"]),
            "chat": flat["chat_id"],
            "chat_name": chat_name,
            "message_id": flat["message_id"],
            "time": datetime.datetime.fromtimestamp(flat["create_time"] / 1000.0)
                    .strftime("%Y-%m-%d %H:%M:%S"),
        })
    if kind == "command":
        payload = {
            "message_id": flat["message_id"],
            "chat_id": flat["chat_id"],
            "chat_name": chat_name,
            "sender_open_id": flat["sender_open_id"],
            "sender_name": client.user_name(flat["sender_open_id"]),
            "msg_type": flat["msg_type"],
            "text": flat["text"],
            "create_time": flat["create_time"],
            "thread_root_id": flat["thread_root_id"],
            "at_me": flat["at_me"],
            "mentions": flat["mentions"],
        }
        for key in ("image_key", "file_key", "file_name"):
            if flat.get(key):
                payload[key] = flat[key]
        command = reply_cfg.get("command")
        if not command:
            raise ValueError("reply.type=command needs a command list")
        timeout = reply_cfg.get("timeout_sec", 120)
        try:
            proc = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False),
                                  capture_output=True, text=True, timeout=timeout,
                                  cwd=reply_cfg.get("cwd") or None)
        except subprocess.TimeoutExpired:
            raise LarkError("handler timed out after %ss" % timeout)
        if proc.returncode != 0:
            raise LarkError("handler exit %s: %s" % (proc.returncode, (proc.stderr or "")[:300]))
        return (proc.stdout or "").strip()
    raise ValueError("unknown reply type: %s" % kind)


def call_with_retry(fn, sleep_fn, attempts=MAX_RETRIES):
    """Retry only throttle responses; other API errors are raised immediately."""
    last = None
    for attempt in range(attempts):
        try:
            return fn()
        except LarkError as exc:
            if exc.code not in THROTTLE_CODES:
                raise
            last = exc
            if attempt < attempts - 1:
                sleep_fn(min(BACKOFF_CAP_SEC, BACKOFF_BASE_SEC ** (attempt + 1)))
    raise last


def idempotency_key(chat_id, message_id, reply):
    raw = "%s|%s|%s" % (chat_id, message_id, reply)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:32]


# ------------------------------------------------------------------ main loop


def run_once(cfg, client, me, state, now_ms, dry_run=False, sleep_fn=None):
    """One poll cycle. Returns an action list (one entry per new message handled)."""
    safety = cfg.get("safety") or {}
    sleep_fn = sleep_fn or time.sleep
    if in_quiet_hours(safety.get("quiet_hours"), now_ms):
        return []
    actions = []
    lookback_ms = int(cfg.get("lookback_sec", 120)) * 1000
    cap = int(safety.get("max_replies_per_chat_per_hour", 20))

    for chat_cfg in cfg.get("chats") or []:
        chat_id = chat_cfg["chat_id"]
        chat_name = chat_cfg.get("name") or chat_id
        cursor = state.cursor(chat_id)
        start = cursor or (now_ms - lookback_ms)
        start = max(0, start - 1000)  # second-granularity API: re-read the boundary
        if state.retry_after(chat_id) > now_ms:
            actions.append({"chat_id": chat_id, "reason": "backoff",
                            "retry_after": state.retry_after(chat_id),
                            "failures": state.failures(chat_id)})
            continue
        try:
            messages = call_with_retry(lambda: client.list_messages(chat_id, start), sleep_fn)
            state.reset_failures(chat_id)
        except LarkError as exc:
            failures = state.record_failure(chat_id, now_ms)
            actions.append({"chat_id": chat_id,
                            "reason": "throttle" if exc.code in THROTTLE_CODES else "list_error",
                            "error": str(exc), "failures": failures})
            continue

        for msg in messages:
            message_id = msg.get("message_id")
            if not message_id or state.seen(chat_id, message_id):
                continue
            create_time = int(msg.get("create_time") or 0)
            flat = flatten(msg, me)
            ok, reason = should_process(chat_cfg, msg, me, flat, safety)
            action = {"chat_id": chat_id, "message_id": message_id,
                      "sender": flat["sender_open_id"], "msg_type": flat["msg_type"],
                      "reason": reason, "sent": False}

            if ok and state.replies_in_last_hour(chat_id, now_ms) >= cap:
                action["reason"] = "rate_limited"
                actions.append(action)   # do not mark seen: retry after the cap frees up
                break
            if ok:
                try:
                    reply = render_reply(chat_cfg, flat, chat_name, me, client)
                except (LarkError, ValueError) as exc:
                    action["reason"] = "handler_error"
                    action["error"] = str(exc)
                    state.mark_seen(chat_id, message_id)
                    actions.append(action)
                    continue
                if not reply:
                    action["reason"] = "empty_reply"
                else:
                    action["reply"] = reply
                    if dry_run:
                        action["reason"] = "dry_run"
                    else:
                        key = idempotency_key(chat_id, message_id, reply)
                        try:
                            call_with_retry(
                                lambda: client.reply_message(message_id, reply, uuid=key),
                                sleep_fn)
                            action["sent"] = True
                        except LarkError as thread_exc:
                            if thread_exc.code in DLP_CODES:
                                action["reason"] = "dlp_blocked"
                                action["error"] = str(thread_exc)
                            else:
                                try:
                                    call_with_retry(
                                        lambda: client.send_message(chat_id, reply, uuid=key),
                                        sleep_fn)
                                    action["sent"] = True
                                    action["fallback"] = "send"
                                except LarkError as send_exc:
                                    if send_exc.code in DLP_CODES:
                                        action["reason"] = "dlp_blocked"
                                    else:
                                        action["reason"] = "send_error"
                                    action["error"] = "%s / %s" % (thread_exc, send_exc)
                        if action["sent"]:
                            state.record_reply(chat_id, now_ms)
                            action["reason"] = "sent"

            state.mark_seen(chat_id, message_id)
            state.set_cursor(chat_id, create_time)
            actions.append(action)

    return actions


def log(message):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    sys.stdout.flush()


def resolve_me(client, cfg):
    status = client.me()
    if status.get("identity") not in (None, "user"):
        raise LarkError("lark-cli identity is %r, expected user" % status.get("identity"))
    me = {"open_id": status.get("userOpenId") or "",
          "name": cfg.get("me_name") or status.get("userName") or ""}
    if not me["open_id"]:
        raise LarkError("no user identity; run `lark-cli auth login --domain im`")
    return me, status


def load_config(path):
    with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    cfg.setdefault("poll_interval_sec", 5)
    cfg.setdefault("lookback_sec", 120)
    cfg.setdefault("safety", {})
    cfg["safety"].setdefault("skip_app_senders", True)
    cfg["safety"].setdefault("max_replies_per_chat_per_hour", 20)
    cfg["safety"].setdefault("quiet_hours", [])
    if not cfg.get("chats"):
        raise ValueError("config has no chats; refusing to watch everything")
    for chat in cfg["chats"]:
        if not chat.get("chat_id", "").startswith("oc_"):
            raise ValueError("chat_id must be an oc_... id, got %r" % chat.get("chat_id"))
        match_type = (chat.get("match") or {}).get("type", "any")
        if match_type not in ("any", "keyword", "regex"):
            raise ValueError("unknown match type %r in %s" % (match_type, chat["chat_id"]))
        reply = chat.get("reply") or {"type": "template", "text": "收到：{text}"}
        if reply.get("type", "template") == "command" and not reply.get("command"):
            raise ValueError("reply.type=command needs a command list in %s" % chat["chat_id"])
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(description="Personal-account Feishu autoreply daemon")
    parser.add_argument("--config", required=True)
    parser.add_argument("--state", default=None, help="state file (default from config)")
    parser.add_argument("--once", action="store_true", help="single poll cycle")
    parser.add_argument("--dry-run", action="store_true", help="log replies, send nothing")
    parser.add_argument("--chat", action="append", help="only watch these chat_ids")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.chat:
        cfg["chats"] = [c for c in cfg["chats"] if c["chat_id"] in args.chat]
        if not cfg["chats"]:
            parser.error("--chat matched no configured chat")
    if args.dry_run:
        args.once = True

    client = LarkCli(min_interval_ms=int(cfg["safety"].get("min_call_interval_ms", 200)))
    me, status = resolve_me(client, cfg)
    if args.dry_run:
        cfg["safety"]["quiet_hours"] = []   # dry-run must be observable
    state_path = args.state or cfg.get("state_file") or DEFAULT_STATE
    state = State.load(state_path)
    log("identity: %s (%s)  app=%s  token_expires=%s" %
        (me["name"], me["open_id"], status.get("appId"), status.get("expiresAt")))
    if status.get("tokenStatus") not in (None, "valid"):
        log("WARN token status=%s; run `lark-cli auth login --domain im` if requests fail"
            % status.get("tokenStatus"))
    log("watching %d chat(s), state=%s, dry_run=%s" %
        (len(cfg["chats"]), state_path, args.dry_run))

    try:
        while True:
            now_ms = int(time.time() * 1000)
            for action in run_once(cfg, client, me, state, now_ms, dry_run=args.dry_run):
                log(json.dumps(action, ensure_ascii=False))
            state.save()
            if args.once:
                return 0
            time.sleep(max(1, int(cfg["poll_interval_sec"])))
    except KeyboardInterrupt:
        state.save()
        log("stopped")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except LarkError as exc:
        log("ERROR %s" % exc)
        sys.exit(2)