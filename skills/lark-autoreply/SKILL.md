---
name: lark-autoreply
description: 以本人飞书 user_access_token 轮询指定会话新消息并按规则自动回复（消息以本人身份发出、进话题）。用于「自动回复 / 代我回飞书 / 个人账号接入 agent」场景。
---

# lark-autoreply — 个人飞书账号接入 agent 自动回复

用 **本人 user_access_token**（不是机器人）读取指定会话的新消息，按规则生成回复，并以本人身份回复进话题。
适用：想让自动回复"看起来就是本人发的"、又不想把机器人拉进群的场景。

## 一、可行性结论（2026-11 实测）

| 能力 | 结论 | 证据 |
| --- | --- | --- |
| 以本人身份发消息 | ✅ | `lark-cli api POST /open-apis/im/v1/messages --as user` → 返回 `sender.sender_type=user`、`sender.id` 为本人 open_id |
| 以本人身份回复（进话题） | ✅ | `POST /open-apis/im/v1/messages/{message_id}/reply` → 返回 `parent_id`/`root_id` 指向原消息 |
| 以本人身份读消息 | ✅ | `GET /open-apis/im/v1/messages?container_id_type=chat&container_id=oc_...&start_time=...`（本人须在会话内） |
| 实时事件推送 | ❌ | `lark-cli event +subscribe --as user` → `--as user is not supported, this command only supports: bot`；飞书事件只推给应用（tenant_access_token），个人身份拿不到 `im.message.receive_v1` |
| 搜索/历史消息 | ✅ | `lark-cli im +messages-search`（user-only） |
| 群/Chat 枚举 | ✅ | `GET /open-apis/im/v1/chats --as user` |
| 下载图片/文件 | ✅ | `lark-cli im +messages-resources-download` |

**结论：可以集成，但只能用"轮询 + 用户身份回写"，没有实时推送。**

另外注意：`lark-cli im +messages-send` / `+messages-reply` 这两个 shortcut 是 **bot-only** 的，
个人身份必须走原生 `lark-cli api POST /open-apis/im/v1/messages[...]`，本 skill 已封装。

### 三条路线对比

| 路线 | 回复身份 | 实时性 | 可靠性 | 判断 |
| --- | --- | --- | --- | --- |
| 应用机器人 + 事件订阅 | 机器人 | 实时（WebSocket 长连接） | 高，官方推荐 | 需要把机器人拉进群、开 bot scope；回复不是本人 |
| **用户身份轮询（本 skill）** | **本人** | 延迟 = `poll_interval_sec`（默认 5s） | 中，受读接口限流与单轮分页上限约束 | 已实现 |
| 桌面客户端 UI 自动化 | 本人 | 实时 | 低：界面变更即失效、需常开客户端、有条款风险 | 不采用 |

## 二、轮询稳定性实测（2026-11-23，本机）

| 指标 | 实测值 | 说明 |
| --- | --- | --- |
| 稳态调用 | 3 会话 × 20 轮 = **60 次，0 失败** | 每次调用间隔 0.35s |
| 单次耗时 | **p50 550ms / p95 938ms / max 1044ms** | 主要是 `lark-cli` 进程冷启动 + 网络，不是 API 慢 |
| 突发 | 连续 10 次无间隔调用，**全部 ok，无 429** | 远未到平台限频 |
| `start_time` 边界 | 秒级、**闭区间**：`start_time=ts` 能取到 `create_time=ts` 的消息；重复调用结果一致 | 游标回退 1 秒 + `message_id` 去重可保证不漏不重 |
| token 续期 | `tokenStatus=needs_refresh` 时 CLI 自动刷新，调用方无感；刷新后 `refreshExpiresAt` **顺延 7 天**（11-19→11-26，刷新后→11-30） | 常驻进程可长期存活 |

平台侧限频（官方文档）：`获取会话历史消息` = **1000 次/分钟 & 50 次/秒**（应用×租户）；`发送消息` = **5 QPS/同一用户、5 QPS/同一群（群内机器人共享）**。超限返回 HTTP 429 + `code=99991400`（部分老接口 400 + 230020）。

**真正的瓶颈是本机进程模型，不是飞书**：每轮每个会话都要 spawn 一次 `lark-cli`（约 0.55s）。
- 5s 轮询 → 单轮实际可容纳 **≤ 8~9 个会话**；20 个会话的一轮要 ~11s，会追不上 tick。
- 会话更多时把 `poll_interval_sec` 调到 `会话数 × 0.6`，或后续换成"常驻 HTTP 客户端 + 复用 token"。

已实现的稳定性措施：限频码（99991400/230020/11232）指数退避重试（2/4/8s，最多 3 次）；单会话连续失败进入 `/2/4/8…300s` 冷却（`backoff`），成功即清零；DLP 拒发（230022/230028）不重试、不回落成普通发送、只记 `dlp_blocked`；调用间默认 200ms 节流；`uuid` 幂等键防重启重复发。

## 三、风控与合规（按证据分）

| 层面 | 事实 | 影响 |
| --- | --- | --- |
| API 频控 | 429 / `99991400` / `230020`，带 `x-ogw-ratelimit-reset` | 已退避重试；不是封号 |
| 内容审计（DLP） | `230022 含敏感信息`、`230028 消息未通过审核`（明文手机号/邮箱易触发） | 自动回复可能被拒；不要把客户手机号原样回写 |
| 发言权限 | `230035 无发送权限`（群禁言/被拉黑/租户通信策略）、`230038 禁止跨租户单聊` | 该会话永久跳过，需人工处理 |
| 身份边界 | user token 只能操作**本人可见**的会话；企业管理员可禁用应用/收紧 scope；本人可在"账号安全中心-应用授权"随时撤销 | 撤销后立即失效，daemon 只会报权限错误 |
| 账号风控 | 走的是 OpenAPI + 官方 OAuth 授权，不是模拟登录/注入客户端，因此不触发"异常登录"类风控 | 风险主要在滥用（群发、刷屏），限流与 allowlist 已覆盖 |
| scope 现状 | 文档要求"以用户身份发消息"同时具备 `im:message` + `im:message.send_as_user`；实测 token **只有 `im:message`** 却能发成功 | 属现行行为，不要当成承诺；若某天报 `230027`，补 `lark-cli auth login --scope "im:message.send_as_user"` |

## 四、另外两条"本地读取"路径：结论都是不可用于自动回复

### 4.1 直接读聊天记录文件：不可行

本机实测（`~/Library/Application Support/LarkShell/sdk_storage/<hash>/`）：

```
messages.db        268M   首 16 字节 = 5e3eb16ce149db2b…（非 "SQLite format 3"）
im.db / contact.db         同样随机头
sqlite3 → Parse error: file is not a database (26)
strings messages.db | grep -c "SQLite format 3" → 0
grep -a "新零帮项目协同" messages.db → 0 命中（全库无明文）
```

- 飞书客户端用 **SQLCipher 静态编译**进 `liblark.dylib`（`grep -a sqlcipher` 命中），并**改过加密参数**（第三方逆向记录：`reserve_sz=99`，标准 SQLCipher 工具打不开）；消息体还要再解一层 protobuf。
- 目前公开的做法只有"用 Frida 注入运行中的客户端，借客户端自己的 `sqlite3_exec` 执行 `ATTACH … KEY ''; SELECT sqlcipher_export('pt')`"导出明文库——需要注入进程、随客户端版本失效、且属于逆向客户端，合规风险高。
- 即便导出成功，也只是**快照**，不是实时流：还得反复导出 + 解析 protobuf，成本远高于轮询 API。

### 4.2 macOS 辅助功能（AX）读消息：能读到，但只读、只管当前会话

实测（Lark 147.0.7727.149，Electron；AX 权限已授予，窗口在前台/后台都可读）：

| 项 | 实测结果 |
| --- | --- |
| 能否读到消息正文 | **能**。`webarea "messenger"` 下是匿名 group 树，逐条消息含"未读计数 / 群名 / 时间 12:30 / 发送人 解联丰 / 正文 / [Image] / @" 等 statictext |
| 消息 id | **没有**。`AXDOMIdentifier` 为空；只有 Chromium 内部的 `ChromeAXNodeId`（节点重渲染即变），映射不到 `om_...` |
| 覆盖范围 | **只有当前打开的那个会话**；会话列表只给名字和未读数，历史消息受虚拟滚动限制，旧消息根本不在树里 |
| 窗口最小化 | 窗口直接从 AX 窗口列表消失（后端找不到窗口）；要持续读必须保持客户端窗口在屏 |
| 抓取成本 | 一次 40 层 dump 约 **135ms / 800 行**，且**被节点上限截断**——长会话会漏 |
| 回复 | 只能找 `textarea` 模拟输入回车：会覆盖用户正在写的草稿、无话题语义、无幂等键 |

结论：AX 适合"看一眼当前会话在说什么"，**不适合做自动回复后端**：没有 message_id（无法用 reply API 精确回复）、一次只能看一个会话、切会话要驱动 UI、且切会话大概率会把你的未读清掉（这一点未实测，因为会破坏你的未读状态）。

**结论：不要在本地 DB / AX 上做自动回复。** 判断依据是加密 + 静态链接 + 魔改参数 + AX 无 id/无多会话，不是"没试过"。

## 五、其余已知风险

1. **冒名风险**：本人身份发出的自动回复，对方无法区分人与程序。只用 allowlist 会话，且只对低风险消息类型开自动回复。
2. **凭据有效期**：access token ~2 小时自动刷新；refresh token 每次刷新**顺延 7 天**，常驻不中断即可长期有效；断更 >7 天才需要人工 `lark-cli auth login --domain im`（启动会 WARN）。
3. **数据外发**：`reply.type=command` 若接大模型，聊天正文（含手机号、单号、门店信息）会离开飞书。`handlers/omp_agent.py` 默认 `--no-tools`，且不落库。
4. **限流**：IM 读接口按应用 QPS 限流。`poll_interval_sec ≥ 5`、每群 `max_replies_per_chat_per_hour` 上限、`lookback_sec` 控制首轮回溯。
5. **可能漏消息**：无事件推送，单轮每群最多读 3 页 × 50 条；刷屏群或 daemon 长时间停机期间的消息会被跳（`state.json` 游标前进即视为已处理）。
6. **会话边界**：只能看本人在的会话；外部租户群、未授权 scope 的会话会返回 `list_error`，daemon 记日志后跳过。

## 六、用法

```bash
# 0) 前置：本人授权（scope 已在日常使用时授予，缺则增量授权）
lark-cli auth login --domain im

# 1) 找 chat_id
lark-cli api GET /open-apis/im/v1/chats --as user \
  --params '{"page_size":50}' | jq -r '.data.items[] | [.chat_id, .name] | @tsv'

# 2) 配置（chat 白名单必填，脚本拒绝空 chats）
mkdir -p ~/.config/lark-autoreply
cp skills/lark-autoreply/config.example.json ~/.config/lark-autoreply/config.json
$EDITOR ~/.config/lark-autoreply/config.json

# 3) 干跑：只打印将要发送的内容，不发送
python3 skills/lark-autoreply/scripts/autoreply.py \
  --config ~/.config/lark-autoreply/config.json --dry-run

# 4) 前台跑 / 单轮
bash skills/lark-autoreply/run.sh                 # 常驻
bash skills/lark-autoreply/run.sh --once          # 单轮（cron 可用）

# 5) launchd 常驻（命令交人执行）
cp skills/lark-autoreply/com.xlb.lark-autoreply.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.xlb.lark-autoreply.plist
# 日志：~/Library/Logs/xlb/lark-autoreply.log ，状态：~/.local/state/lark-autoreply/state.json
```

### 配置要点

```jsonc
{
  "me_name": "朱鑫贵",                  // 群里 @ 本人口语名时的兜底 mention 识别
  "chats": [{
    "chat_id": "oc_xxx",
    "name": "只回 @我 的群",
    "require_mention": true,           // 群聊强烈建议 true
    "match": {"type": "regex", "pattern": "^(查单|进度)"},   // any | keyword | regex
    "reply": {"type": "template", "text": "收到：{text}"}    // 或 type=command
  }],
  "safety": {
    "skip_app_senders": true,          // 不理会机器人/应用消息（防机器人互相刷）
    "max_replies_per_chat_per_hour": 20,
    "quiet_hours": ["22:00-08:00"],    // 静默期不轮询、不推进游标，恢复后补处理
    "min_call_interval_ms": 200        // 调用间隔节流，别把 50/s 打满
  }
}
```

模板占位符：`{text} {msg_type} {sender} {sender_name} {chat} {chat_name} {message_id} {time}`。

`reply.type=command` 的 handler 契约：**stdin 收 JSON payload，stdout 出回复正文**；空 stdout = 不说话；非 0 退出 = 失败（记日志、不发送）。
payload 含 `message_id chat_id chat_name sender_open_id sender_name msg_type text create_time thread_root_id at_me mentions`，
以及 `image_key/file_key/file_name`（媒体消息）。

内置 handler：

- `scripts/handlers/echo.py` — 契约示例。
- `scripts/handlers/omp_agent.py` — 交给 omp 非交互一轮（`omp -p`）；**默认关闭工具**，`--allow-tools` 才放行；`--model` 可选。

### 消息类型覆盖

`text` / `post`（富文本，展开成行；`@`、链接、图片占位符保留）/ `image` `file` `audio` `media` `sticker`
（占位符 + 资源 key）/ `interactive`（卡片，抽标题与正文）/ `share_chat` `share_user` `merge_forward` `system`。
图片、文件默认只回占位符，需要真读内容时在 handler 里用 `lark-cli im +messages-resources-download` 下载。

## 七、验证

```bash
# 单元测试（25 例：自消息/应用消息过滤、mention 判定、去重、游标、静默期、限流、
#          dry-run、话题回复失败回落、限频退避重试、会话冷却、DLP 拒发、handler 契约、
#          真实 mention id 形状）
python3 -m unittest discover -s skills/lark-autoreply/tests -v

# 真实链路（只读 + 干跑）
python3 skills/lark-autoreply/scripts/autoreply.py --config ~/.config/lark-autoreply/config.json --dry-run
```

期望：日志首行打印 `identity: <姓名> (ou_...)`，第二轮同一条消息不再出现（`state.json` 已去重）。

## 八、排障

| 现象 | 原因 / 处理 |
| --- | --- |
| `--as user is not supported` | 用了 bot-only 的 shortcut；改走 `lark-cli api ... --as user`（本 skill 已如此实现） |
| `lark-cli returned non-JSON` | token 失效或未登录；`lark-cli auth status` 看 `tokenStatus`，必要时重新 `auth login --domain im` |
| 只回机器人消息 / 只回自己 | `safety.skip_app_senders`、自消息过滤是硬编码；这是刻意的防循环 |
| 群里不回复 | `require_mention=true` 但消息没 @本人；或 `match` 正则不匹配（`--dry-run` 会打印 `reason`） |
| `reason=list_error` | 无权访问该 chat 或 scope 不足；`+chat-messages-list` 单独验证 |
| 状态文件损坏 | 删掉 `~/.local/state/lark-autoreply/state.json`，会用 `lookback_sec` 重新起游标 |