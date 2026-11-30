---
name: call-sentinel
description: 以本人飞书身份在指定群里 @Sentinel 提问，并轮询话题取回它的结论卡片。用于“call sentinel / 问问 Sentinel / 让 Sentinel 查一下”，需要把平台侧问题（分支、发布单、流水线、CMDB 等）转给 Sentinel agent 并等它回复时。
---

# call sentinel — 向 Sentinel 提问并取结论

Sentinel 是群里的 AI 同事，只做只读查询，不执行变更。本 skill 用**本人 user token** 发问（消息看起来就是你发的），并等待它的话题回复。

## 何时用

- 用户说 `call sentinel`、`问问 Sentinel`、`让 Sentinel 查一下`。
- 你缺平台内部知识、或想让第三方复核你的判断（例：AI 分支为什么不能被归档）。
- **不要**用它代替你自己能查到的只读事实；也不要让它代做写操作。

## 用法

```bash
# 提问（默认发到 oc_347e3b9811d978d5cd82f9db3ea691c0，等 300s，每 10s 轮询）
python3 skills/call-sentinel/scripts/ask_sentinel.py --question "AI 分支怎么归档？branch_id 13847，type=ai"

# 只打印将执行的请求，不发送
python3 skills/call-sentinel/scripts/ask_sentinel.py --question "..." --dry-run

# 已有话题：只读取结论（不发消息）
python3 skills/call-sentinel/scripts/ask_sentinel.py --thread omt_1863282ef9ce5ba9 --read-only

# 已有话题：等它出结论
python3 skills/call-sentinel/scripts/ask_sentinel.py --thread omt_... --wait-sec 600

# 换群 / 结构化输出
... --chat-id oc_xxx --json
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--chat-id` | `oc_347e3b9811d978d5cd82f9db3ea691c0` | 目标群（本人须在群内） |
| `--agent-name` | `Sentinel` | @ 的名字（也用于从历史 mentions 反查 id） |
| `--agent-open-id` | `ou_4b3a46ad9a3a30f919cda6dddf0352fc` | @mention 用的 open_id |
| `--wait-sec` / `--interval` | `300` / `10` | 轮询总时长与间隔；`0` 表示发完就走 |
| `--read-only` | 关 | 只读话题，必须配 `--thread` |

输出：`message_id` / `thread_id` + `--- Sentinel 结论 ---` + 卡片原文；超时则打印已收到的最后一条。

## 链路（2026-11-25 实测）

1. `lark-cli api POST /open-apis/im/v1/messages --as user --params '{"receive_id_type":"chat_id"}'`，正文 `<at user_id="ou_...">Sentinel</at> 问题`；响应 `data.message_id` / `data.thread_id` / `data.sender.id`。
2. 轮询 `lark-cli im +threads-messages-list --thread <thread_id> --as user --sort asc`。
3. 判终态：`msg_type=interactive` 或正文含 `结论有用吗`。Sentinel 会先回一条「已收到…正在排查」，**不是**结论。
4. 打印卡片原文（标题 + 核实状态 + 建议处理 + 反问）。

## 坑（都踩过）

- `lark-cli im +messages-send` / `+messages-reply` 是 **bot-only**：`--as user` 直接报 `only supports: bot`。必须走原生 `api POST`。
- 把 `receive_id_type` 写进 **path**（`?receive_id_type=chat_id`）会**静默失败**：exit 1、无 stdout/stderr、消息未落地。必须用 `--params`。
- Sentinel **不在群成员列表**（`is_agent` 全 false），拿不到 open_id；只能从历史消息的 `mentions[].id` 反查。
- 它回复时的 `sender` 是 **app_id**（`cli_aa83968ae4f8dbed`），与 @mention 的 open_id 不同；判「非本人消息」用 `sender.id != 自己 open_id`。
- 真实耗时：ack 秒级，结论卡片约 60～120s（实测 61s / 4 轮 6 次查询）。
- 问题会**发到群里**、别人可见：不要带密钥、手机号、客户数据；发送属外部副作用，只在用户明确要求时执行。
- 一次提问只有一个话题；追问要新发一条（脚本会建新话题）。

## 排障

| 现象 | 原因 / 处理 |
| --- | --- |
| `only supports: bot` | 用了 bot-only shortcut；改本脚本的原生 `api POST` |
| exit 1、无任何输出、消息没发出 | `receive_id_type` 写在 path 里；改 `--params` |
| 超时只拿到「已收到…」 | Sentinel 还在查（实测 60s+）；加 `--wait-sec 600`，或 `--thread ... --read-only` 回看 |
| `lark-cli returned non-JSON` | token 失效/未登录：`lark-cli auth status` 看 `tokenStatus`，必要时 `lark-cli auth login --domain im` |
| 230035 / 230038 | 群禁言或被拉黑 / 跨租户限制；换群或人工处理 |
| 卡片里有事实错误 | 以 Efficiency MCP 只读结果为准确认，别照抄（实测它把创建人 open_id 写错） |

## 验证

```bash
python3 -m unittest discover -s skills/call-sentinel/tests -v   # 13 例
python3 skills/call-sentinel/scripts/ask_sentinel.py --question "..." --dry-run
python3 skills/call-sentinel/scripts/ask_sentinel.py --thread omt_1863282ef9ce5ba9 --read-only
```

期望：单测 13/13 通过；`--read-only` 打印该话题内已存在的那张结论卡片。