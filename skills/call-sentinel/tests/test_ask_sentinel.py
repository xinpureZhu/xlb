"""ask_sentinel.py 的单元测试：mention 解析、话题回复判定、超时与发送契约。

运行：python3 -m unittest discover -s skills/call-sentinel/tests -v
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ask_sentinel as sut  # noqa: E402

AGENT_OPEN_ID = "ou_4b3a46ad9a3a30f919cda6dddf0352fc"
AGENT_APP_ID = "cli_aa83968ae4f8dbed"
SELF_ID = "ou_5d3dc8766fa70f73a8c0ace68cbbb565"


def thread_payload(messages):
    return {"ok": True, "identity": "user", "data": {"thread_id": "omt_x", "has_more": False, "messages": messages}}


def msg(message_id, sender_id, sender_type, msg_type, content, create_time="2026-11-25 16:50"):
    return {
        "message_id": message_id,
        "msg_type": msg_type,
        "create_time": create_time,
        "content": content,
        "sender": {"id": sender_id, "id_type": "app_id" if sender_type == "app" else "open_id",
                   "sender_type": sender_type, "is_agent": False},
        "thread_id": "omt_x",
    }


ACK = msg("om_ack", AGENT_APP_ID, "app", "text",
          "已收到「请教下 AI 分支怎么归档？…」，正在排查；完成后在本话题回复结论。", "2026-11-25 16:48")
CARD = msg("om_card", AGENT_APP_ID, "app", "interactive",
           '<card title="AI 分支不在迭代归档范围，需先合码再收口">\n建议处理方式\n1. 合码\n'
           '结论有用吗？在这条回复上点 👍 / 👎 表情\n</card>', "2026-11-25 16:50")
MINE = msg("om_mine", SELF_ID, "user", "text", "@_user_1 请教下 AI 分支怎么归档？", "2026-11-25 16:48")


class BuildQuestionTest(unittest.TestCase):
    def test_mentions_agent_then_question(self):
        text = sut.build_question_text("AI 分支怎么归档？", AGENT_OPEN_ID, "Sentinel")
        self.assertEqual(text, '<at user_id="ou_4b3a46ad9a3a30f919cda6dddf0352fc">Sentinel</at> AI 分支怎么归档？')

    def test_rejects_empty_question(self):
        with self.assertRaises(ValueError):
            sut.build_question_text("   ", AGENT_OPEN_ID, "Sentinel")


class ResolveAgentTest(unittest.TestCase):
    def test_finds_open_id_from_history_mentions(self):
        history = [
            {"message_id": "om_1", "mentions": [{"id": "ou_other", "name": "朱慧君"}]},
            {"message_id": "om_2", "mentions": [{"id": AGENT_OPEN_ID, "name": "Sentinel"}]},
        ]
        self.assertEqual(sut.resolve_agent_open_id(history, "Sentinel"), AGENT_OPEN_ID)

    def test_returns_none_when_unknown(self):
        self.assertIsNone(sut.resolve_agent_open_id([{"mentions": [{"id": "ou_x", "name": "别人"}]}], "Sentinel"))


class ThreadAnswersTest(unittest.TestCase):
    def test_excludes_own_messages(self):
        answers = sut.thread_answers(thread_payload([MINE, ACK]), SELF_ID)
        self.assertEqual([a["message_id"] for a in answers], ["om_ack"])

    def test_sorted_by_create_time(self):
        payload = thread_payload([ACK, CARD])
        answers = sut.thread_answers(payload, SELF_ID)
        self.assertEqual([a["message_id"] for a in answers], ["om_ack", "om_card"])


class PickFinalTest(unittest.TestCase):
    def test_ack_only_is_not_final(self):
        self.assertIsNone(sut.pick_final(sut.thread_answers(thread_payload([ACK]), SELF_ID)))

    def test_card_is_final(self):
        final = sut.pick_final(sut.thread_answers(thread_payload([ACK, CARD]), SELF_ID))
        self.assertEqual(final["message_id"], "om_card")

    def test_later_text_answer_marked_by_footer_is_final(self):
        text_answer = msg("om_text", AGENT_APP_ID, "app", "text", "结论：按步骤 2、3 人工收口。结论有用吗？", "2026-11-25 16:52")
        final = sut.pick_final(sut.thread_answers(thread_payload([ACK, text_answer]), SELF_ID))
        self.assertEqual(final["message_id"], "om_text")


def fake_runner(responses):
    calls = []

    def runner(args):
        calls.append(args)
        key = "api" if args[0] == "api" else "threads"
        if key not in responses:
            raise AssertionError(f"unexpected call: {args}")
        value = responses[key]
        return value.pop(0) if isinstance(value, list) else value

    runner.calls = calls
    return runner


SEND_RESPONSE = json.dumps({
    "code": 0,
    "msg": "success",
    "data": {"message_id": "om_new", "thread_id": "omt_new", "chat_id": "oc_x",
             "sender": {"id": SELF_ID, "id_type": "open_id", "sender_type": "user"}},
})

EMPTY_THREAD = json.dumps(thread_payload([MINE]))
ANSWERED_THREAD = json.dumps(thread_payload([MINE, ACK, CARD]))


class WaitForAnswerTest(unittest.TestCase):
    def test_send_payload_uses_params_not_path_query(self):
        runner = fake_runner({"api": SEND_RESPONSE, "threads": ANSWERED_THREAD})
        sent = sut.ask(runner, chat_id="oc_x", question="怎么归档？", agent_open_id=AGENT_OPEN_ID,
                       wait_sec=0, interval=0, sleep=lambda _s: None)
        api_call = runner.calls[0]
        self.assertEqual(api_call[:3], ["api", "POST", "/open-apis/im/v1/messages"])
        self.assertIn('"receive_id_type":"chat_id"', "".join(api_call))
        self.assertEqual(sent["message_id"], "om_new")
        self.assertEqual(sent["thread_id"], "omt_new")

    def test_polls_until_card_arrives(self):
        runner = fake_runner({"api": SEND_RESPONSE, "threads": [EMPTY_THREAD, EMPTY_THREAD, ANSWERED_THREAD]})
        seen = []
        result = sut.ask(runner, chat_id="oc_x", question="怎么归档？", agent_open_id=AGENT_OPEN_ID,
                         wait_sec=60, interval=5, sleep=seen.append)
        self.assertEqual(result["answer"]["message_id"], "om_card")
        self.assertEqual(result["thread_id"], "omt_new")
        self.assertEqual(seen, [5, 5])

    def test_timeout_returns_last_partial(self):
        runner = fake_runner({"api": SEND_RESPONSE, "threads": EMPTY_THREAD})
        result = sut.ask(runner, chat_id="oc_x", question="怎么归档？", agent_open_id=AGENT_OPEN_ID,
                         wait_sec=10, interval=5, sleep=lambda _s: None)
        self.assertIsNone(result["answer"])
        self.assertTrue(result["timed_out"])


class ReadThreadTest(unittest.TestCase):
    def test_read_only_returns_final_answer(self):
        runner = fake_runner({"threads": ANSWERED_THREAD})
        result = sut.read_thread(runner, thread_id="omt_new", self_id=SELF_ID)
        self.assertEqual(result["answer"]["message_id"], "om_card")
        self.assertEqual(runner.calls[0][:2], ["im", "+threads-messages-list"])


if __name__ == "__main__":
    unittest.main()