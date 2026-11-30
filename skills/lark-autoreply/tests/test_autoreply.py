"""Behavioural tests for the personal-account Feishu autoreply daemon.

Run: python3 -m unittest discover -s skills/lark-autoreply/tests -v
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "autoreply.py"

spec = importlib.util.spec_from_file_location("autoreply", SCRIPT)
ar = importlib.util.module_from_spec(spec)
sys.modules["autoreply"] = ar
spec.loader.exec_module(ar)

ME = {"open_id": "ou_me", "name": "朱鑫贵"}
CHAT = "oc_chat1"


def text_msg(mid, text, ts, sender="ou_peer", sender_type="user", mentions=None):
    msg = {
        "message_id": mid,
        "chat_id": CHAT,
        "msg_type": "text",
        "create_time": str(ts),
        "sender": {"id": sender, "id_type": "open_id", "sender_type": sender_type},
        "body": {"content": json.dumps({"text": text}, ensure_ascii=False)},
    }
    if mentions:
        msg["mentions"] = mentions
    return msg


class FakeClient:
    """Stands in for lark-cli; records every outbound call."""

    def __init__(self, messages=None, reply_fails=False):
        self.messages = messages or []
        self.reply_fails = reply_fails
        self.replies = []
        self.sends = []

    def list_messages(self, chat_id, start_time_ms, page_size=20):
        return [m for m in self.messages
                if m["chat_id"] == chat_id and int(m["create_time"]) >= start_time_ms]

    def reply_message(self, message_id, text, uuid=None):
        self.replies.append((message_id, text, uuid))
        if self.reply_fails:
            raise ar.LarkError("reply denied", code=230027)
        return {"message_id": "om_reply"}

    def user_name(self, open_id):
        return {"ou_peer": "对方", "ou_me": "我"}.get(open_id, open_id)

    def send_message(self, chat_id, text, uuid=None):
        self.sends.append((chat_id, text, uuid))
        return {"message_id": "om_sent"}


def base_cfg(**over):
    cfg = {
        "poll_interval_sec": 5,
        "lookback_sec": 120,
        "chats": [{
            "chat_id": CHAT,
            "name": "测试群",
            "require_mention": False,
            "match": {"type": "any"},
            "reply": {"type": "template", "text": "收到：{text}"},
        }],
        "safety": {
            "skip_app_senders": True,
            "max_replies_per_chat_per_hour": 20,
            "quiet_hours": [],
        },
    }
    cfg.update(over)
    return cfg


class Harness:
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_path = os.path.join(self.tmp, "state.json")

    def run_once(self, cfg, client, now_ms=1_700_000_000_000, dry_run=False):
        state = ar.State.load(self.state_path)
        actions = ar.run_once(cfg, client, ME, state, now_ms, dry_run=dry_run)
        state.save()
        return actions


class FlattenTests(unittest.TestCase):
    def test_post_message_flattens_nested_elements(self):
        raw = {
            "message_id": "om_p", "chat_id": CHAT, "msg_type": "post",
            "create_time": "1", "sender": {"id": "ou_x", "sender_type": "user"},
            "body": {"content": json.dumps({"title": "标题", "content": [
                [{"tag": "text", "text": "第一行 "}, {"tag": "a", "text": "链接", "href": "http://x"}],
                [{"tag": "text", "text": "第二行"}],
            ]}, ensure_ascii=False)},
        }
        flat = ar.flatten(raw, ME)
        self.assertEqual(flat["msg_type"], "post")
        self.assertIn("标题", flat["text"])
        self.assertIn("第一行 链接", flat["text"])
        self.assertIn("第二行", flat["text"])

    def test_image_message_has_placeholder_not_raw_json(self):
        raw = {
            "message_id": "om_i", "chat_id": CHAT, "msg_type": "image",
            "create_time": "1", "sender": {"id": "ou_x", "sender_type": "user"},
            "body": {"content": json.dumps({"image_key": "img_v2_abc"})},
        }
        flat = ar.flatten(raw, ME)
        self.assertEqual(flat["text"], "[图片]")
        self.assertEqual(flat["image_key"], "img_v2_abc")

    def test_mention_keys_are_stripped_from_text(self):
        mentions = [{"key": "@_user_1", "id": {"open_id": "ou_me"}, "name": "朱鑫贵"}]
        flat = ar.flatten(text_msg("om_m", "@_user_1 查下单号 123", 1, mentions=mentions), ME)
        self.assertEqual(flat["text"], "查下单号 123")
        self.assertTrue(flat["at_me"])


class MentionShapeTests(unittest.TestCase):
    def test_flat_id_shape_from_live_api_matches_me(self):
        # GET /open-apis/im/v1/messages returns {"id": "ou_...", "id_type": "open_id"}.
        mentions = [{"id": "ou_me", "id_type": "open_id", "key": "@_user_1", "name": "朱鑫贵"}]
        flat = ar.flatten(text_msg("om_flat", "@_user_1 你好", 1, mentions=mentions), ME)
        self.assertTrue(flat["at_me"])
        self.assertEqual(flat["mentions"][0]["open_id"], "ou_me")

    def test_flat_id_shape_for_someone_else_is_not_me(self):
        mentions = [{"id": "ou_other", "id_type": "open_id", "key": "@_user_1", "name": "别人"}]
        flat = ar.flatten(text_msg("om_flat2", "@_user_1 你好", 1, mentions=mentions), ME)
        self.assertFalse(flat["at_me"])


class DecisionTests(Harness, unittest.TestCase):
    def test_own_message_is_skipped(self):
        cfg = base_cfg()
        state = ar.State.load(os.path.join(tempfile.mkdtemp(), "state.json"))
        client = FakeClient([text_msg("om_self", "我自己说的话", 1_700_000_000_000 - 1000,
                                      sender="ou_me")])
        actions = ar.run_once(cfg, client, ME, state, 1_700_000_000_000)
        self.assertEqual(client.replies, [])
        self.assertEqual(actions[0]["reason"], "self")

    def test_app_sender_is_skipped_by_default(self):
        cfg = base_cfg()
        client = FakeClient([text_msg("om_app", "构建成功", 1_700_000_000_000 - 1000,
                                      sender="cli_abc", sender_type="app")])
        actions = self.run_once(cfg, client)
        self.assertEqual(client.replies, [])
        self.assertEqual(actions[0]["reason"], "app_sender")

    def test_group_mention_requirement_blocks_unmentioned_text(self):
        cfg = base_cfg()
        cfg["chats"][0]["require_mention"] = True
        client = FakeClient([text_msg("om_g1", "大家好", 1_700_000_000_000 - 1000)])
        actions = self.run_once(cfg, client)
        self.assertEqual(client.replies, [])
        self.assertEqual(actions[0]["reason"], "no_mention")

    def test_group_mention_requirement_allows_mentioned_text(self):
        cfg = base_cfg()
        cfg["chats"][0]["require_mention"] = True
        mentions = [{"key": "@_user_1", "id": {"open_id": "ou_me"}, "name": "朱鑫贵"}]
        client = FakeClient([text_msg("om_g2", "@_user_1 在吗", 1_700_000_000_000 - 1000,
                                      mentions=mentions)])
        self.run_once(cfg, client)
        self.assertEqual(len(client.replies), 1)
        self.assertEqual(client.replies[0][1], "收到：在吗")

    def test_regex_filter_blocks_non_matching_text(self):
        cfg = base_cfg()
        cfg["chats"][0]["match"] = {"type": "regex", "pattern": r"^查单\s+(\S+)"}
        client = FakeClient([
            text_msg("om_r1", "闲聊一句", 1_700_000_000_000 - 2000),
            text_msg("om_r2", "查单 12345", 1_700_000_000_000 - 1000),
        ])
        self.run_once(cfg, client)
        self.assertEqual([r[1] for r in client.replies], ["收到：查单 12345"])

    def test_messages_older_than_lookback_are_ignored_on_first_run(self):
        cfg = base_cfg()
        now = 1_700_000_000_000
        client = FakeClient([
            text_msg("om_old", "昨天的消息", now - 3_600_000),
            text_msg("om_new", "刚刚的消息", now - 1000),
        ])
        self.run_once(cfg, client, now_ms=now)
        self.assertEqual([r[0] for r in client.replies], ["om_new"])

    def test_state_persists_dedup_and_cursor_across_restarts(self):
        cfg = base_cfg()
        msg = text_msg("om_once", "只回一次", 1_700_000_000_000 - 1000)
        client = FakeClient([msg])
        self.run_once(cfg, client)
        self.run_once(cfg, client)
        self.assertEqual(len(client.replies), 1)

    def test_quiet_hours_defer_without_moving_cursor(self):
        cfg = base_cfg(safety={"skip_app_senders": True,
                               "max_replies_per_chat_per_hour": 20,
                               "quiet_hours": ["00:00-23:59"]})
        client = FakeClient([text_msg("om_q", "夜里发的", 1_700_000_000_000 - 1000)])
        state = ar.State.load(self.state_path)
        actions = ar.run_once(cfg, client, ME, state, 1_700_000_000_000)
        self.assertEqual(client.replies, [])
        self.assertEqual(state.cursor(CHAT), 0)
        self.assertEqual(actions, [])

    def test_rate_cap_stops_after_configured_count(self):
        cfg = base_cfg()
        cfg["chats"][0]["require_mention"] = False
        cfg["safety"]["max_replies_per_chat_per_hour"] = 2
        client = FakeClient([text_msg("om_c%d" % i, "消息%d" % i,
                                      1_700_000_000_000 - 5000 + i * 1000) for i in range(5)])
        self.run_once(cfg, client)
        self.assertEqual(len(client.replies), 2)

    def test_dry_run_sends_nothing(self):
        cfg = base_cfg()
        client = FakeClient([text_msg("om_d", "dry", 1_700_000_000_000 - 1000)])
        actions = self.run_once(cfg, client, dry_run=True)
        self.assertEqual(client.replies, [])
        self.assertEqual(len(actions), 1)
        self.assertFalse(actions[0]["sent"])
        self.assertEqual(actions[0]["reply"], "收到：dry")

    def test_thread_reply_falls_back_to_chat_send(self):
        cfg = base_cfg()
        client = FakeClient([text_msg("om_f", "fallback", 1_700_000_000_000 - 1000)],
                            reply_fails=True)
        actions = self.run_once(cfg, client)
        self.assertEqual(len(client.sends), 1)
        self.assertEqual(client.sends[0][0], CHAT)
        self.assertTrue(actions[0]["sent"])

    def test_idempotency_key_is_stable_per_message_and_reply(self):
        cfg = base_cfg()
        client = FakeClient([text_msg("om_k", "key", 1_700_000_000_000 - 1000)])
        self.run_once(cfg, client)
        uuid1 = client.replies[0][2]
        self.assertTrue(uuid1)
        self.assertEqual(uuid1, ar.idempotency_key(CHAT, "om_k", "收到：key"))


class ScriptedClient(FakeClient):
    """Fails the first N list calls / reply calls with a chosen API code."""

    def __init__(self, messages=None, list_fails=0, list_code=99991400,
                 reply_fails=0, reply_code=230028):
        super().__init__(messages)
        self.list_fails = list_fails
        self.list_code = list_code
        self.reply_fails = reply_fails
        self.reply_code = reply_code
        self.list_calls = 0

    def list_messages(self, chat_id, start_time_ms, page_size=20):
        self.list_calls += 1
        if self.list_fails > 0:
            self.list_fails -= 1
            raise ar.LarkError("throttled", code=self.list_code)
        return super().list_messages(chat_id, start_time_ms, page_size)

    def reply_message(self, message_id, text, uuid=None):
        if self.reply_fails > 0:
            self.reply_fails -= 1
            raise ar.LarkError("rejected", code=self.reply_code)
        return super().reply_message(message_id, text, uuid)


class ResilienceTests(Harness, unittest.TestCase):
    def test_throttled_list_is_retried_once_then_succeeds(self):
        cfg = base_cfg()
        client = ScriptedClient([text_msg("om_t1", "限流后仍要回", 1_700_000_000_000 - 1000)],
                                list_fails=1, list_code=99991400)
        sleeps = []
        actions = ar.run_once(cfg, client, ME, ar.State.load(self.state_path),
                              1_700_000_000_000, sleep_fn=sleeps.append)
        self.assertEqual(len(client.replies), 1)
        self.assertTrue(sleeps, "must back off before retrying")
        self.assertEqual(actions[0]["reason"], "sent")
        self.assertEqual(client.list_calls, 2)

    def test_persistent_throttle_opens_chat_backoff_then_recovers(self):
        cfg = base_cfg()
        state = ar.State.load(self.state_path)
        now = 1_700_000_000_000
        client = ScriptedClient([], list_fails=100, list_code=230020)
        for _ in range(3):
            ar.run_once(cfg, client, ME, state, now, sleep_fn=lambda _s: None)
        calls_after_trip = client.list_calls
        actions = ar.run_once(cfg, client, ME, state, now, sleep_fn=lambda _s: None)
        self.assertEqual(client.list_calls, calls_after_trip, "chat must be skipped while backed off")
        self.assertEqual(actions[0]["reason"], "backoff")
        # once the backoff elapses the chat is polled again
        actions = ar.run_once(cfg, client, ME, state, now + 3_600_000,
                              sleep_fn=lambda _s: None)
        self.assertGreater(client.list_calls, calls_after_trip)

    def test_non_throttle_list_error_is_not_retried(self):
        cfg = base_cfg()
        client = ScriptedClient([], list_fails=1, list_code=230027)
        ar.run_once(cfg, client, ME, ar.State.load(self.state_path),
                    1_700_000_000_000, sleep_fn=lambda _s: None)
        self.assertEqual(client.list_calls, 1)

    def test_reply_dlp_block_is_not_retried_and_is_logged(self):
        cfg = base_cfg()
        client = ScriptedClient([text_msg("om_dlp", "含手机号 13800138000",
                                          1_700_000_000_000 - 1000)],
                                reply_fails=1, reply_code=230028)
        actions = ar.run_once(cfg, client, ME, ar.State.load(self.state_path),
                              1_700_000_000_000, sleep_fn=lambda _s: None)
        self.assertEqual(client.sends, [], "DLP reject must not fall back to plain send")
        self.assertEqual(actions[0]["reason"], "dlp_blocked")

    def test_throttled_reply_is_retried_before_failing(self):
        cfg = base_cfg()
        client = ScriptedClient([text_msg("om_thr", "回复被限流", 1_700_000_000_000 - 1000)],
                                reply_fails=1, reply_code=99991400)
        sleeps = []
        actions = ar.run_once(cfg, client, ME, ar.State.load(self.state_path),
                              1_700_000_000_000, sleep_fn=sleeps.append)
        self.assertEqual(len(client.replies), 1)
        self.assertEqual(actions[0]["reason"], "sent")
        self.assertTrue(sleeps)

    def test_success_resets_failure_counter(self):
        cfg = base_cfg()
        state = ar.State.load(self.state_path)
        now = 1_700_000_000_000
        failing = ScriptedClient([], list_fails=1, list_code=230027)
        ar.run_once(cfg, failing, ME, state, now, sleep_fn=lambda _s: None)
        self.assertEqual(state.failures(CHAT), 1)
        healthy = ScriptedClient([])
        ar.run_once(cfg, healthy, ME, state, now + 3000, sleep_fn=lambda _s: None)
        self.assertEqual(state.failures(CHAT), 0)


class HandlerTests(Harness, unittest.TestCase):
    def test_command_handler_receives_message_payload(self):
        out = os.path.join(tempfile.mkdtemp(), "payload.json")
        script = ("import json,sys;d=json.load(sys.stdin);"
                  "open(%r,'w').write(json.dumps(d,ensure_ascii=False));"
                  "print('处理完毕')" % out)
        cfg = base_cfg()
        cfg["chats"][0]["reply"] = {"type": "command",
                                    "command": [sys.executable, "-c", script],
                                    "timeout_sec": 20}
        client = FakeClient([text_msg("om_h", "你好 robot", 1_700_000_000_000 - 1000)])
        self.run_once(cfg, client)
        self.assertEqual(client.replies[0][1], "处理完毕")
        with open(out) as fh:
            payload = json.load(fh)
        self.assertEqual(payload["message_id"], "om_h")
        self.assertEqual(payload["chat_id"], CHAT)
        self.assertEqual(payload["text"], "你好 robot")
        self.assertEqual(payload["sender_open_id"], "ou_peer")
        self.assertEqual(payload["sender_name"], "对方")

    def test_empty_handler_output_means_no_reply(self):
        cfg = base_cfg()
        cfg["chats"][0]["reply"] = {"type": "command",
                                    "command": [sys.executable, "-c", "pass"]}
        client = FakeClient([text_msg("om_e", "别理我", 1_700_000_000_000 - 1000)])
        actions = self.run_once(cfg, client)
        self.assertEqual(client.replies, [])
        self.assertEqual(actions[0]["reason"], "empty_reply")


if __name__ == "__main__":
    unittest.main()