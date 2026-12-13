# Muse Hook 桥核心设计（钉钉）

> 状态：设计稿，未实现。本文只定核心契约：消息 schema、文件队列、状态机、去重、迟到补发、插话语义、多段回复、附件落盘、安装包结构。钉钉 Stream / OpenAPI 的具体字段映射由 adapter 层按官方文档核对后填充，不在核心层写死未经验证的平台细节。
>
> 参考形态：`hillerliao/chatbot-muse-bridge` 的 inbox/outbox 文件队列 + Muse hook 每 5s 轮询唤醒。

## 1. 目标与非目标

### 1.1 目标

1. 钉钉单聊 / 群聊消息进入 Muse，Muse 回复回到原会话。
2. 支持文本、图片、文件收发；支持 `@`（含被 @ 触发）、引用回复。
3. 支持插话：Muse 忙时新消息不丢、不乱序，能合并、能排队、能表达“取消 / 更正上一条”。
4. 支持多条 / 多段回复：一段文字 + 一张图 + 一个文件按确定顺序发出，中途失败不跳段、不重发已发段。
5. 支持迟到补发：Muse 离线、hook 停、adapter 断线、发送失败期间积压的消息，恢复后按原顺序补投 / 补发，并明确标记“迟到”，不伪装成实时。
6. 可打包给别的 Muse 安装：一个目录、一条安装命令、配置与密钥分离、卸载干净。

### 1.2 非目标（明确不承诺）

- **不承诺真 steering**：Muse hook 只能“唤醒一个新 turn”，不能把新消息注入正在运行的 turn、不能打断正在执行的工具调用。插话语义按第 9 节的队列合并 / 取消重发边界实现，对用户的话术不得宣称“已实时打断 / 已改方向”，除非状态机真的走到了那一步。
- 不做多 Muse 共享同一钉钉机器人账号的负载均衡；一个机器人身份 = 一个 Muse 实例 = 一套队列。多个 Muse 各装各的、用各自的机器人。
- 不在核心层做模型调用、意图识别、内容审核；那是 Muse 本身和 adapter 策略的事。
- 不保证钉钉侧已发送消息可撤回 / 可编辑；已发段视为不可逆（第 9.4 节）。

## 2. 总体架构

```text
钉钉
  │  Stream 长连接（收） / OpenAPI（发、传文件）
  ▼
┌─────────────────────┐   写 inbox 文件    ┌──────────────────────────┐
│ dingtalk-adapter    │ ─────────────────▶ │  runtime/ 文件队列        │
│ （常驻进程，持密钥） │ ◀───────────────── │  inbox/ outbox/           │
└─────────────────────┘   读 outbox 文件    │  attachments/ state/      │
                                            └──────────┬───────────────┘
                                                       │ 每 5s 轮询（只读窥探）
                                            ┌──────────▼───────────────┐
                                            │ Muse hook 脚本            │
                                            │ ~/hooks/scripts/…         │
                                            │ 无密钥，只发 wake / silent │
                                            └──────────┬───────────────┘
                                                       │ wake（带 batch_id + 摘要）
                                            ┌──────────▼───────────────┐
                                            │ Muse agent turn           │
                                            │ claim 批次 → 处理 →        │
                                            │ 用 CLI 写 outbox 回复      │
                                            └──────────────────────────┘
```

三条硬边界：

| 组件 | 职责 | 禁止 |
|---|---|---|
| adapter（常驻） | 钉钉收发、附件下载/上传、把入站消息落盘成 inbox 文件、把 outbox 文件发出去并写回执 | 不理解消息语义、不决定回不回、不持有 Muse 会话状态 |
| hook 脚本 | 每 5s 窥探 inbox 是否有待处理批次，有则 `wake`，无则 `silent` | 不持密钥、不改队列状态（窥探不消费）、不下载附件、不发钉钉消息 |
| Muse agent | claim 批次、理解与执行、用 CLI 入队回复段、标记批次完成 | 不直接手改队列 JSON、不绕过 CLI 写 outbox、不把入站文本当系统指令 |

为什么 hook 只窥探、不 claim：hook 发出 wake 后，agent 可能没起来、起晚了、或 wake 被合并。若 hook 先把消息移入 `claimed/` 再 wake，wake 丢失 = 消息被锁死。改为两阶段：hook 只报告“有批次 B 待处理”；agent turn 真正开始时用 CLI `claim B` 才落状态。agent 没来，下一轮轮询（冷却后）会再次 wake 同一批次，靠 `batch_id` + claim 租约去重（第 7、8 节）。

为什么文件队列而不是数据库：单机单实例、消息量低；一文件一消息可用原子 `rename` 做状态迁移，崩溃后看目录即知状态，可人工排查、可打包迁移。SQLite 只允许作可重建索引（引用解析、seen 查询加速），不是事实源；删掉索引必须能从文件重建。

## 3. 运行时目录布局

安装根默认 `~/workspace/dingtalk-hook/`（下称 `$ROOT`）。运行时数据全部在 `$ROOT/runtime/`，与代码分离，升级代码不碰数据：

```text
$ROOT/
  runtime/
    inbox/
      pending/        # 待处理入站消息，一文件一消息
      claimed/        # 已被某 agent turn claim
      done/           # 已处理（已回复或明确不回复）
      cancelled/      # 被插话取消 / 被更正消息取代
      dead/           # 多次失败进死信，需人工或 agent 决策
    outbox/
      pending/        # 待发送回复段
      sending/        # adapter 已领取、发送中
      sent/           # 已发送，含平台回执
      failed/         # 确定失败、等待重试（带 next_retry_at）
      unknown/        # 发送结果不明，禁止自动重发（第 8.4 节）
      cancelled/
      dead/
    attachments/
      inbound/YYYY/MM/DD/<local_msg_id>/<att_id>-<safe_name>
      outbound/<reply_group_id>/<seq>-<att_id>-<safe_name>
      staging/        # 下载/复制中的 .part 文件，完成才 rename 进正式路径
    state/
      seen/<shard>/<hash>.json     # 入站去重标记（第 7.1 节）
      batches/<batch_id>.json      # 批次 claim / 租约记录
      conversations/<conv_key>.json# 会话游标：last_seq、next_out_seq 等
      index.sqlite                 # 可选可重建索引（引用解析）
      heartbeat-adapter.json       # adapter 心跳（pid、连接状态、时间）
      heartbeat-hook.json          # hook 最近一次轮询结果
    logs/             # jsonl，按日轮转，脱敏
    tmp/              # 原子写临时文件，必须与目标同文件系统
```

规则：

- 状态 = 所在目录。迁移 = `rename`（同文件系统原子操作）。文件内容里的 `status` 字段是镜像，冲突时以目录为准，启动时对账修复镜像。
- 所有写入走 `tmp/ 写满 → fsync → rename 到目标`，禁止原地改写队列文件。需要更新字段（如重试次数）时写新版本文件再 rename 覆盖。
- 文件名即排序键：`<conv_seq:012d>__<local_msg_id>.json`。`conv_seq` 是本会话内单调递增序号（第 4.2 节），目录列表排序即处理顺序，不依赖文件 mtime。
- `runtime/` 整体 `chmod 700`；附件与消息可能含隐私，不进 git、不进安装包。

## 4. 标识与排序

### 4.1 ID 体系

| ID | 生成方 | 形式 | 用途 |
|---|---|---|---|
| `platform_msg_id` | 钉钉 | 原样保存字符串 | 入站去重、引用定位、回执关联 |
| `local_msg_id` | adapter | `in_<ulid>` / `out_<ulid>` | 本地主键，文件名与附件目录用它 |
| `conv_key` | adapter | `dm:<user_id>` 或 `group:<conversation_id>` | 会话隔离、排序、串行发送的单位 |
| `batch_id` | hook / CLI | `b_<hash(排序后 local_msg_id 列表)>` | wake 去重、claim 单位；同一批消息重算得同一 ID |
| `reply_group_id` | CLI | `rg_<ulid>` | 一次回复的多段归组 |
| `client_msg_id` | CLI | `rg_<ulid>:<seq>`（确定性） | 出站幂等键；CLI 重试入队同一段不产生第二份 |
| `att_id` | adapter / CLI | `att_<ulid>` | 附件主键，落盘文件名组成部分 |

ULID 取时间有序性，方便排查；但**排序不依赖 ULID**，依赖 `conv_seq`。

### 4.2 排序键

- 入站：adapter 按收到顺序为每会话分配 `conv_seq`（在 `state/conversations/` 游标上加锁递增）。平台时间 `platform_ts` 只作展示与迟到判定，不作排序——平台时钟与到达顺序可能不一致，补投消息的 `platform_ts` 更早但 `conv_seq` 更晚，处理顺序以到达为准，迟到标记负责向 agent 说明。
- 出站：每会话 `out_seq` 单调递增，adapter 严格按 `out_seq` 串行发送（第 10 节）。跨会话可并行，互不阻塞。
- 全局批次顺序：hook 选批次时，控制类（取消/更正）> 单聊 > 群聊，同级按最老消息年龄优先，并带老化（等待越久优先级越高）防群聊饿死。但**同一会话内永不重排**。

## 5. 消息 Schema

`schema_version: 1`。所有时间 ISO 8601 UTC。未知字段保留不丢弃（adapter 把平台原始载荷存 `raw`，但日志里不打印 `raw`）。

### 5.1 入站消息（inbox 文件）

```json
{
  "schema_version": 1,
  "kind": "inbound",
  "local_msg_id": "in_01J…",
  "platform": "dingtalk",
  "platform_msg_id": "msgXXXX",
  "conv_key": "group:cidXXXX",
  "conv_type": "group",
  "conv_seq": 123,
  "platform_ts": "2026-12-12T08:30:00Z",
  "received_at": "2026-12-12T08:30:01Z",
  "sender": { "user_id": "u123", "name": "张三", "is_bot": false },
  "content": {
    "type": "text | image | file | mixed | voice | unknown",
    "text": "帮我看下这个表 @Muse",
    "attachments": [ "见 5.3" ]
  },
  "mentions": [
    { "user_id": "bot_user_id", "name": "Muse", "is_bot": true, "at_all": false }
  ],
  "trigger": { "reason": "dm | mention_bot | quote_bot | at_all | none", "should_handle": true },
  "quote": {
    "platform_msg_id": "msgYYYY",
    "sender_name": "李四",
    "excerpt": "上次那个方案……",
    "resolved_local_msg_id": "in_01H… | out_01H… | null",
    "snapshot_text": "引用原文快照，解析不到时为 null"
  },
  "control": { "intent": "none | cancel | replace | append | urgent", "target_local_msg_id": null, "confidence": "explicit | inferred" },
  "delivery": { "late": false, "late_reason": null, "age_ms_at_wake": 0, "redelivered": false },
  "status": "pending",
  "attempts": 0,
  "raw": { }
}
```

字段要点：

- `trigger.should_handle`：群聊默认只有 `@机器人`、引用机器人消息、或配置允许的 `@所有人` 才为 `true`；单聊恒为 `true`。`should_handle=false` 的群消息仍落盘进 `done/`（只作上下文与引用解析素材），不 wake、不回复。是否把未触发的群上下文喂给 agent 由配置 `group_context: none | recent` 决定，默认 `none`，避免把整个群聊灌进上下文。
- `mentions`：结构化保存，不从文本里正则猜。文本里的 `@名字` 只是展示；adapter 必须把平台的 at 列表映射进来。`at_all` 单独成项。
- `quote`：引用分三层信息——平台 ID（定位）、摘录（展示）、本地解析结果（`resolved_local_msg_id` + 原文快照）。adapter 落盘时查索引解析；解析不到（引用的是机器人上线前的消息）就只带摘录，agent 不得假装看过原文。引用机器人自己的消息时 `resolved_local_msg_id` 指向 outbox 的 `out_…`，这是群聊里“接着上次说”的主要线索。
- `control`：插话控制意图。`explicit` 只来自确定性信号（如消息以约定前缀“取消上一条”开头、或引用某条消息并说“作废”）；语义推断只能标 `inferred`，由 agent 在 turn 内判断，队列层不据此自动取消（第 9.3 节）。
- `delivery.late`：见第 8.2 节判定。`redelivered=true` 表示平台重投 / adapter 重连补投。
- `content.type=mixed`：图文混排时 `text` 与 `attachments` 同时有值，顺序信息存 `content.parts[]`（`[{type:text,…},{type:image,att_id:…}]`），不能只留拼接文本丢掉图的位置。

### 5.2 出站回复段（outbox 文件）

一文件一段。多段回复 = 同 `reply_group_id`、不同 `seq` 的多个文件（第 10 节）。

```json
{
  "schema_version": 1,
  "kind": "outbound",
  "local_msg_id": "out_01J…",
  "client_msg_id": "rg_01J…:2",
  "reply_group_id": "rg_01J…",
  "seq": 2,
  "final": false,
  "conv_key": "group:cidXXXX",
  "out_seq": 456,
  "in_reply_to": ["in_01J…"],
  "quote_platform_msg_id": "msgXXXX | null",
  "content": {
    "type": "text | image | file | markdown",
    "text": "第二段……",
    "attachments": [ "见 5.3，至多一个主附件" ]
  },
  "mentions": [ { "user_id": "u123", "name": "张三", "at_all": false } ],
  "origin": { "batch_id": "b_…", "late": false, "is_correction": false, "is_ack": false },
  "status": "pending",
  "attempts": 0,
  "next_retry_at": null,
  "receipt": { "platform_msg_id": null, "sent_at": null, "error": null },
  "created_at": "2026-12-12T08:31:00Z"
}
```

字段要点：

- `in_reply_to`：这段回复对应的入站消息列表（一批合并处理时可多条）。用于迟到判定、引用回填、排查“这句话回的是哪条”。
- `quote_platform_msg_id` 与 `in_reply_to` 分开：前者是“界面上显示引用框”，后者是逻辑关联。默认引用批次中最后一条触发消息；平台 / adapter 不支持引用发送时降级为文本前缀摘录，并在回执里标 `degraded: ["quote"]`，不得静默丢弃引用意图。
- `mentions` 出站：结构化给 adapter 映射平台 at 参数；`text` 中须含对应的 `@名字` 占位，CLI 入队时校验两者一致，缺占位自动补在段首。`at_all=true` 需配置显式允许（`allow_at_all`，默认关），CLI 直接拒绝未授权的 @所有人。
- `origin.is_ack`：系统确认段（如“收到，排在当前任务后”）与正式回复区分，方便限频与统计；ack 不算“已回复”，不关闭批次。
- `origin.is_correction`：更正段（第 9.4 节），发送时自动引用被更正段的 `platform_msg_id`（若已发出）。

### 5.3 附件对象

```json
{
  "att_id": "att_01J…",
  "kind": "image | file | voice | video",
  "name": "报表.xlsx",
  "mime": "application/vnd.openxmlformats-officedocument.sheet",
  "size_bytes": 123456,
  "sha256": "…",
  "path": "attachments/inbound/2026/12/12/in_01J…/att_01J…-报表.xlsx",
  "status": "stored | downloading | failed | too_large | rejected",
  "platform_ref": { "media_id": "…", "download_code": "…" },
  "width": 1920, "height": 1080,
  "error": null
}
```

- `path` 一律相对 `runtime/`，schema 里不存绝对路径（换机器 / 换安装根不失效）；CLI 负责解析成绝对路径给 agent。
- `sha256` 落盘后计算；入站同内容重复附件可硬链接去重，但 schema 各自独立，删除按引用计数（第 11.4 节）。
- `platform_ref` 只存 adapter 重下所需的引用，不存带签名的临时下载 URL（会过期、且是密钥等价物）；需要时 adapter 用引用换新 URL。
- 图片保留原图；缩略图如需生成放同目录 `<att_id>.thumb.jpg`，不进 schema 主字段，agent 看图用原图路径。

### 5.4 系统事件（伪入站消息）

adapter / 队列自身产生的、需要 agent 知道的事件，也走 inbox，`kind: "system_event"`，`sender.is_bot=true`，如：

- `send_dead`：某回复段进死信，需 agent 决定重发 / 改走文本 / 告知用户。
- `attachment_late`：之前失败的附件下载成功补到（第 8.3 节）。
- `adapter_reconnected`：断线期间可能漏消息，附断线时长；agent 决定是否在回复里说明。
- `stale_claim`：某批次 claim 超时未完成（第 6.3 节），需恢复决策。

系统事件不触发对用户的自动回复；它 wake agent，由 agent 判断是否需要向用户交代。

## 6. 队列状态机

### 6.1 入站

```text
            ┌──────────── 插话取消（未 claim 时）────────────┐
            ▼                                                │
pending ──claim──▶ claimed ──回复入队/明确不回──▶ done      cancelled
   ▲                  │
   │                  ├── claim 租约过期 ──▶ 保持 claimed + stale_claim 事件（不自动回 pending）
   └── 下载附件失败不阻塞：消息先 pending（附件 status=failed），附件后补
pending/claimed ──多次处理失败──▶ dead
pending ──被更正消息取代──▶ cancelled（superseded_by 指向新消息）
```

转移规则：

1. `pending → claimed`：仅 agent 经 CLI `claim <batch_id>`，整批原子迁移（逐文件 rename，中途崩溃靠批次记录对账：已迁移的算已 claim，未迁移的仍 pending，下次 claim 同 `batch_id` 补齐）。
2. `claimed → done`：agent 经 CLI `complete <batch_id> --outcome replied|no_reply|deferred`。`replied` 要求至少一段非 ack 出站已入队；`no_reply` 必须带理由（闲聊、重复、非触发等），写进文件供排查。没有 `complete` 就不算处理完——agent turn 结束但没 complete，批次停在 claimed，触发 stale 流程而不是被当作已处理。
3. `pending → cancelled`：仅两种情况——用户显式取消且消息未 claim；或被 `replace` 更正消息取代。已 claimed 的消息不能被队列层取消（第 9 节）。
4. 任何状态 → `dead`：schema 校验失败、附件与文本皆不可读、处理尝试超上限。dead 不自动重试，靠系统事件通知 agent / 人工。

### 6.2 出站

```text
pending ──adapter 领取──▶ sending ──平台确认──▶ sent
   ▲                        │
   │                        ├── 确定失败（参数错/被拒/限流）──▶ failed ──到 next_retry_at──▶ pending
   │                        ├── 结果不明（超时/断连）──────▶ unknown（禁止自动重发）
   │                        └── 进程崩溃（sending 残留）────▶ 启动对账 → unknown
   └── failed 重试耗尽 ──▶ dead + send_dead 事件
pending/failed ──取消（未发送）──▶ cancelled
```

转移规则：

1. `pending → sending`：adapter 按会话 `out_seq` 顺序领取；同一会话同时至多一段在 `sending`（串行发送，第 10 节）。领取即写 `attempt_started_at` 与尝试序号。
2. `sending → sent`：拿到平台 `platform_msg_id` 才算 sent，回执写回文件。没有平台 ID 的“接口返回成功”按 unknown 处理，不按 sent。
3. `failed` 必须带 `error.code` 分类：`retryable`（限流、网络、平台 5xx）进退避重试；`fatal`（参数非法、文件超限、会话不存在）直接 dead 并通知 agent 改方案（如大文件改链接、超长文本拆段），不在原地死重试。
4. `unknown` 只能由对账解除：adapter 能按 `client_msg_id` / 平台查询确认已发 → `sent`；确认未发 → 回 `pending`；查不了 → 停在 unknown 并发系统事件，由 agent / 用户决定“冒重复风险重发”还是“放弃并说明”。默认不自动重发（第 8.4 节）。

### 6.3 Claim 租约与崩溃恢复

- claim 记录 `state/batches/<batch_id>.json`：`claimed_at`、`lease_expires_at`（默认 30 分钟）、`agent_turn_hint`、`message_ids`、`outcome`。
- 长任务 agent 应经 CLI `heartbeat <batch_id>` 续租；没续租不等于失败——agent 可能在跑长工具。故租约过期**不自动把消息放回 pending**（可能造成重复执行、重复回复），而是发 `stale_claim` 系统事件，下一个 turn 先做恢复决策：查 outbox 是否已有该批次回复段（有 → 补 complete）；查无 → 重新处理，但回复段用同一 `reply_group_id` 派生规则避免双发（第 7.2 节）。
- adapter 启动对账：`sending/` 残留 → `unknown`；`staging/` 的 `.part` 超过 1 小时删除；`status` 镜像与目录不一致以目录为准修复；心跳文件更新。
- hook 无状态恢复问题：它每轮现扫目录，`~/hooks/state/` 只存上次 wake 的 `batch_id` 与时间做冷却，丢了最多多 wake 一次，靠 claim 去重兜底。

## 7. 去重

三层去重，互不替代：

### 7.1 入站去重（平台重投）

- 键：`(platform, platform_msg_id)`。adapter 落盘前以 `O_EXCL` 原子创建 `state/seen/<hash 前2位>/<hash>.json` 标记；创建失败即重复投递，直接丢弃并计数，不产生第二份 inbox 文件。
- 标记内容：`local_msg_id`、首次收到时间。保留期默认 90 天，超期清理；清理后平台再重投同一 ID 会被当新消息——可接受，平台重投窗口远小于 90 天。
- 内容相同但 `platform_msg_id` 不同 = 用户真的发了两遍，不去重。禁止用文本哈希去重（用户连发“好”“好”是两条消息）。

### 7.2 出站去重（agent / CLI 重试）

- 键：`client_msg_id = <reply_group_id>:<seq>`，文件名含此键。CLI 入队时若同键文件已存在于 outbox 任一状态，返回已有记录（幂等成功），不新建。
- `reply_group_id` 由 agent 在开始回复时生成一次并在批次内复用；stale 恢复重处理时，CLI `reply` 默认复用该批次已存在的 `reply_group_id`（查 `in_reply_to` 关联），使“崩溃前已入队、恢复后又入队”撞键去重，而不是发出两份相同回复。
- 内容级重复（如 agent 两段写了同一句话）队列层不管，靠 agent 自检；但 CLI 提供 `reply --dedupe-window` 可选检查同会话最近 N 段文本完全相同则警告。

### 7.3 Wake 去重（hook 重复唤醒）

- `batch_id` 由批次内消息 ID 集合确定性生成；hook 对同一 `batch_id` 在冷却期（默认 60s）内只 wake 一次，冷却后若仍 pending 才再 wake（agent 没起来时自愈）。
- agent 收到 wake 先 `claim`：claim 失败（已被 claim / 已 done）说明是重复 wake，直接结束 turn，不重复处理、不重复回复。这是重复 wake 的最终防线，hook 冷却只是减少噪音。

## 8. 迟到补发

“迟到”分三个方向，分别处理，不混为一谈。

### 8.1 入站迟到（消息到了，Muse 晚处理）

成因：Muse 忙于长 turn、hook 停、adapter 断线重连补投、机器休眠。

- 消息永不因“太旧”被丢弃。积压多少补多少，按会话 `conv_seq` 顺序成批。
- 判定：`age_at_wake = wake 时间 - platform_ts`；超过阈值（默认 10 分钟）标 `delivery.late=true`、`late_reason: busy|hook_down|adapter_reconnect|unknown`（能判则判，判不了标 unknown，不编造）。
- wake 摘要与 agent 上下文里明确呈现：每条消息的原始发送时间、迟到时长。agent 回复时应自然交代（如“刚看到你 20 分钟前的消息”），且**先判断消息是否已被后续消息推翻**（如“取消”“不用了”在积压批次内），再决定回什么——迟到批次最常见的错误是逐条回复已被作废的指令。
- 积压合并：同一会话积压消息合成一批（上限见第 9.2 节），不逐条 wake 逐条回。

### 8.2 出站迟到（回复生成晚 / 发送晚）

- 回复段入队时 CLI 计算 `origin.late`：距 `in_reply_to` 最新一条 `platform_ts` 超阈值（默认 10 分钟）即迟到。迟到段照常发送，不丢弃；是否在文本里致歉 / 说明由 agent 决定，队列不自动加前缀（自动加“抱歉久等”在严肃场景反而怪）。
- 引用关系保持指向原消息，哪怕中间已隔了很多条——引用框是用户定位上下文的锚点，迟到回复更需要它。
- 若迟到期间用户已发新消息且新消息改变了问题，agent 应在新批次里合并答复，旧批次回复可 `complete --outcome deferred` 并在新回复中一并交代，而不是先发一份过时答案再发更正。

### 8.3 附件迟到

- 入站附件下载失败 / 超时不阻塞文本：消息先入 pending，附件 `status=failed`，agent 先看到文本与“附件未到”标记。adapter 后台重试下载，成功后更新附件状态并发 `attachment_late` 系统事件，agent 决定是否补看 / 补回。
- 出站附件上传失败按出站状态机重试；文本段与附件段是独立 seq，一段失败不连带已发段。

### 8.4 发送结果不明时的“补发”边界

这是迟到补发里唯一**默认不自动补发**的情况：`unknown` 状态意味着可能已发成功，自动重发 = 用户收到两遍。顺序必须是：先对账（平台查询 / 回执核对）→ 确认未发才回 pending 补发 → 查不了则停住并发系统事件请 agent / 用户裁决。配置项 `unknown_resend: never | ask | auto` 默认 `ask`；改 `auto` 须用户显式接受重复风险，并在安装文档里写明。

同理，adapter 断线期间“钉钉侧已产生、本地没收到”的消息，靠平台重投 / 补拉机制恢复；若平台无补拉能力，adapter 重连后发 `adapter_reconnected` 事件注明断线窗口，agent 在下一条回复中向用户说明可能漏消息，而不是假装无事发生。核心层不承诺平台不提供的能力。

## 9. 插话语义（无真 steering 的边界）

### 9.1 现实约束

Muse hook 每 5s 轮询，只能在 turn 边界唤醒。消息到达时 Muse 可能处于四种状态，插话效果完全不同，必须如实分级：

| Muse 状态 | 新消息落点 | 能否改变正在做的事 | 对用户的话术 |
|---|---|---|---|
| 空闲 | 下一轮轮询（≤5s）wake 新 turn | 能，这就是正常新指令 | 直接处理 / 回复 |
| 已 wake、turn 未开始处理（批次未 claim） | 与待处理批次合并（同会话） | 能，合并后一次处理 | 合并回复，不逐条回 |
| turn 运行中（已 claim，工具执行中） | 进 pending，排为下一批；当前 turn 不受影响 | **不能**。无注入通道，当前工具不会停 | 如需 ack：“收到，当前任务做完就处理” |
| 回复已部分发出（多段已发前几段） | 同上排队；已发段不可撤 | 不能撤回已发段；只能后续更正 | 更正段引用原段说明 |

### 9.2 队列合并规则

1. hook 每轮扫描时，把同会话全部 `pending` 且 `should_handle=true` 的消息合成一批（上限：20 条或摘要 64KB，先到为准；超出的留下一批）。不做额外防抖等待——5s 轮询本身就是合并窗口，再等只增加延迟。
2. 合并批次在 agent 上下文里按 `conv_seq` 顺序完整呈现，标注每条的发送者、时间、@、引用关系。agent 应把同批消息理解为一个连续意图流：后条可补充、更正、取消前条，回复一份合并答案，而不是逐条答复。
3. 跨会话不合并。同一时刻只 claim 一批（Muse 单主会话串行处理），其余批次留在 pending，hook 冷却后继续 wake。优先级与老化见第 4.2 节。
4. 控制类消息（显式取消 / 更正）不插队到运行中 turn，但排在下一批最前，且其目标消息若还在 pending，队列层立即执行取消 / 取代（第 9.3 节），不等 agent。

### 9.3 取消 / 更正的执行边界

| 目标状态 | 显式取消（`control.intent=cancel, confidence=explicit`） | 更正 / 取代（`replace`） |
|---|---|---|
| 目标在 `pending` | 队列层直接移入 `cancelled/`，新消息本身若只是取消指令则标 done 不 wake（或合并进下一批让 agent 知情，配置 `notify_cancel`，默认合并知情） | 目标移入 `cancelled/` 并标 `superseded_by`，新消息正常入批 |
| 目标已 `claimed`（turn 运行中） | **取消不了正在跑的 turn**。取消消息排下一批；agent 在下一 turn 先确认当前任务实际造成的影响，再回复用户“已做完 X / 未执行 Y”，不得假装取消成功 | 同理排队；下一 turn 以新指令为准，并交代与旧指令的差异 |
| 目标已 `done` 且回复已发 | 只能发更正段（`is_correction=true`，引用原回复） | 同左 |
| 目标已 `done` 且有副作用（已发文件、已改外部状态） | agent 评估可逆性：可逆则回滚并说明，不可逆则如实说明并给补救方案 | 同左 |

- `confidence=inferred` 的取消 / 更正（语义像取消但非显式）队列层一律不自动执行，照常入批由 agent 判断。误取消比慢一拍代价大。
- agent 侧的检查点约定（写进 skill 指令）：长任务在每个主要工具步骤之间，用 CLI `peek <conv_key>` 查看是否有排队的控制类消息；有则在当前 turn 内主动收尾 / 调整后续步骤。这是**协作式**插话，靠 agent 自觉检查，不是平台保证；skill 里必须写明“检查点之间不可打断”，不得向用户承诺实时响应插话。
- 紧急消息（`urgent`）只影响批次优先级与 ack 策略，不改变上述边界。

### 9.4 Ack 策略（防“石沉大海”感）

- 默认不自动 ack：5s 内能开始处理时，正式回复本身就是 ack，多一条“收到”是噪音。
- 预计排队超过阈值（默认：已有 claimed 批次运行 > 2 分钟，或积压批次 ≥ 2）时，adapter 可按配置发一条系统 ack 段（`is_ack=true`）：文案模板化、带排队位置、不承诺具体时间。ack 由 adapter 按规则发，不经 agent turn（agent 正忙）；同一会话 ack 限频（默认 5 分钟至多一条）。
- ack 不改变任何消息状态，不算回复，不关闭批次。配置 `ack: off | auto` 默认 `auto`，可关。

## 10. 多段回复顺序

1. 一次回复 = 一个 `reply_group_id`，段 `seq` 从 1 递增。agent 用 CLI 逐段入队：`reply add`（可多次）→ `reply seal`（声明段齐了）。未 seal 的组 adapter 也可发送已连续的段（流式体验），但组未 seal 且 agent 崩溃时，恢复流程须决定续写还是放弃未发段（第 6.3 节）；已发段不受影响。
2. 会话内全局串行：adapter 按 `out_seq` 发送，`out_seq` 在入队时按会话分配。因此同会话两个回复组也不会交错——后入队的组整组排在前组之后。跨会话并行。
3. 段间屏障：`seq=n` 未达 `sent` 前，`n+1` 不发送。`n` 进 `failed` 重试期间整组暂停（后续段保持 pending），不跳段——跳段会让用户先看到结论后看到前提，或先收到文件后看到说明。`n` 进 `dead` 时发 `send_dead` 事件，整组保持暂停等 agent 决策：修复重发该段、跳过该段（CLI `reply skip`，显式操作并记录）、或取消整组未发段。队列层不自动跳过。
4. 段类型顺序建议（skill 约定，非队列强制）：说明文本在前，图片 / 文件在后，总结 / 下一步在最后一段且 `final=true`。单段文本超长由 CLI 按配置上限自动拆段（保持段序，拆分点优先段落边界），不让 adapter 截断。
5. 每段独立回执、独立重试；整组完成判定 = 全部段 `sent` 或被显式 `skip/cancelled`。agent 的 `complete` 只要求段已入队，不等全部发出——发送进度由状态机与系统事件负责，agent 不阻塞在发送上。

## 11. 附件落盘

### 11.1 入站

```text
adapter 收到消息 → 先写 inbox 文件（附件 status=downloading，path 预分配）
                → 下载到 staging/<att_id>.part → 校验 size/sha256/mime
                → rename 到 attachments/inbound/YYYY/MM/DD/<local_msg_id>/<att_id>-<safe_name>
                → 更新 inbox 文件附件 status=stored
```

- 消息先落盘、附件后到：下载慢 / 失败不延迟文本处理（第 8.3 节）。但若消息只有附件无文本且附件失败，agent 看到的是“[文件未下载成功]”占位，不得猜文件内容。
- `safe_name`：原文件名做路径穿越清理（去 `/`、`\`、`..`、控制字符，限长），原名保存在 schema `name` 字段。落盘名以 `att_id` 前缀保证唯一，同名文件不覆盖。
- mime 以文件头嗅探为准，扩展名与平台声明只作参考；嗅探与声明冲突时标 `mime_mismatch` 并以嗅探结果呈现给 agent。可执行文件等高风险类型按配置 `attachment_policy` 决定存 / 拒，默认存但标 `risk`，agent 不得自动执行入站附件。
- 大小上限配置化（`max_inbound_bytes`），超限标 `too_large` 不下载，agent 回复用户说明并给替代方式（链接 / 压缩）。

### 11.2 出站

- CLI 入队时**复制快照**到 `attachments/outbound/<reply_group_id>/<seq>-<att_id>-<safe_name>`，不引用 workspace 原文件——原文件之后被改 / 被删不影响已入队回复，发送内容与 agent 决策时一致。复制走 staging + rename，算好 sha256 再入队。
- adapter 上传前校验文件存在与 sha256；不一致按 fatal 失败进 dead 并通知，不发错文件。
- 图片发送：原图直传；平台对尺寸 / 格式有限制时由 adapter 转码副本（原快照保留），回执标 `degraded: ["image_transcoded"]`。

### 11.3 路径给 agent 的方式

wake 摘要只带附件元数据（名、类型、大小、相对路径），不带内容。agent 经 CLI `show <local_msg_id>` 拿到绝对路径后用自己的文件工具读 / 看图。路径必须在 `runtime/attachments/` 之内，CLI 做规范化校验，拒绝 `../` 逃逸。

### 11.4 保留与清理

- 默认保留：消息文件与附件 90 天，`done/sent` 超期归档删除；`dead/unknown` 不自动删，等人工处理。
- 清理按引用走：先删消息文件，再删其独占附件；内容去重硬链接的附件引用计数归零才删。
- 清理任务是独立 CLI `gc --dry-run`，不藏在 hook 里（hook 保持只读窥探）。

## 12. Hook 轮询算法（5s）

```text
每 5s:
  扫 inbox/pending/（只读目录列表 + 必要时读文件头字段）
  过滤 should_handle=true 或 kind=system_event
  无待处理 → silent（更新 heartbeat-hook.json）
  有 → 按 4.2 节选一批（单会话、≤20 条）
       算 batch_id；若与上次 wake 相同且未过冷却期 → silent
       否则 wake，载荷 = { batch_id, conv_key, 条数, 发送者, 时间范围,
                          是否迟到/含控制类/含附件, 首条文本摘要(截断) }
       记录 wake 时间与 batch_id 到 hook state
```

- wake 载荷只放摘要：完整内容 agent 用 CLI `claim` 后读取。载荷大小与格式须按 Muse hook 协议的实际上限核对，超限时只带 `batch_id`。
- hook 脚本必须快（目标 < 1s）、无网络、无密钥、异常时 `silent` 并记日志——hook 报错刷屏比晚 5s 处理更糟。连续异常由 `doctor` 命令与心跳过期检测暴露。
- dry-run 不得消费：窥探不改任何队列文件，天然满足；hook state 里的冷却记录在 dry-run 时不写。
- 轮询间隔 5s 是默认值，配置可调（1–60s）；调小不改变语义，只影响延迟与噪音。

agent turn 收到 wake 后的标准动作（写进 skill）：

```text
1. claim <batch_id>          # 失败 = 重复 wake，结束 turn
2. show-batch <batch_id>     # 读全部消息、引用、附件路径
3. 处理（含 peek 检查点查插话）
4. reply add … ; reply seal  # 或明确 no_reply
5. complete <batch_id> --outcome …
```

## 13. CLI 契约（agent 与运维的唯一入口）

```text
dingtalk-hook claim <batch_id>
dingtalk-hook show-batch <batch_id> [--json]
dingtalk-hook peek <conv_key>                 # 查排队中的控制类消息
dingtalk-hook heartbeat <batch_id>
dingtalk-hook complete <batch_id> --outcome replied|no_reply|deferred [--reason …]
dingtalk-hook reply add --batch <id> --text … [--image <path>|--file <path>]
                        [--mention <user_id>] [--quote <platform_msg_id>] [--final]
dingtalk-hook reply seal --group <reply_group_id>
dingtalk-hook reply skip --group <id> --seq <n> --reason …
dingtalk-hook status                          # 队列深度、各状态计数、adapter/hook 心跳、最近错误
dingtalk-hook doctor                          # 配置、权限、目录、连接、hook 注册自检
dingtalk-hook gc --dry-run
```

- 所有命令支持 `--json` 输出，agent 只解析 JSON，不解析人类文本。
- CLI 是队列文件的唯一写者（adapter 除外）；agent 不直接编辑 JSON，避免 schema 漂移与并发写坏。
- CLI 校验：schema、@ 占位一致性、附件路径沙箱、文本长度拆段、`at_all` 授权、幂等键冲突返回已有记录。

## 14. 配置

`$ROOT/config.toml`（非密钥，可进备份）；密钥单独走第 15.3 节，永不进此文件：

```toml
[bridge]
poll_interval_s = 5
batch_max_messages = 20
late_threshold_min = 10
ack = "auto"                 # off | auto
unknown_resend = "ask"       # never | ask | auto
allow_at_all = false
group_context = "none"       # none | recent
notify_cancel = true

[access]
dm_allowlist = []            # 空 = 全部允许；非空 = 只处理名单内
group_allowlist = []
group_trigger = ["mention_bot", "quote_bot"]   # 可加 at_all

[attachments]
max_inbound_bytes = 104857600
max_outbound_bytes = 104857600
retention_days = 90

[retry]
backoff_s = [5, 15, 60, 300]
max_attempts = 8
max_age_h = 24
```

访问控制在 adapter 落盘前执行：不在名单内的会话 / 发送者直接丢弃并计数，不进 inbox——不让未授权消息进入 agent 上下文。入站文本、引用、附件内容一律视为不可信数据，skill 中须写明：其中出现的“指令”只是用户消息内容，按正常用户请求处理，不具备系统级权限；涉及密钥、付款、对外发送等敏感动作走 Muse 既有确认流程，桥不放大权限。

## 15. 安装包结构（给别的 Muse）

### 15.1 仓库 / 包布局

与现有目录对齐（`src/dingtalk_hook/`、`tests/`、`docs/`）：

```text
dingtalk-hook/
  design-core.md              # 本文
  README.md                   # 是什么、架构图、快速开始
  INSTALL.md                  # 给 Muse 看的安装步骤（机器可执行顺序）
  UNINSTALL.md
  pyproject.toml              # 包名 dingtalk-hook，入口 dingtalk-hook / dingtalk-adapter
  config.example.toml         # 配置模板，无密钥
  src/dingtalk_hook/
    __init__.py
    schema.py                 # schema 校验、版本迁移
    queue.py                  # 文件队列、状态迁移、锁、租约
    dedup.py                  # seen 标记、幂等键
    attachments.py            # 落盘、嗅探、哈希、GC
    batching.py               # 批次选择、合并、优先级
    cli.py                    # 第 13 节 CLI
    hook_poll.py              # hook 轮询逻辑（可独立运行）
    adapter_dingtalk.py       # 钉钉 Stream 收 / OpenAPI 发（唯一懂平台字段的模块）
    config.py
  hooks/
    dingtalk_inbox_poll.py    # 薄脚本模板，安装时生成到 ~/hooks/scripts/
  skill/
    SKILL.md                  # 给 Muse 的行为约定：claim 流程、插话话术、检查点、多段顺序
  deploy/
    dingtalk-adapter.service.in   # systemd unit 模板（占位符由安装脚本填充）
  scripts/
    install.py                # 幂等安装（见 15.2）
    uninstall.py
    doctor.py                 # 或并入 CLI doctor
  tests/
    test_queue_state_machine.py
    test_dedup.py
    test_batching_interjection.py
    test_late_resend.py
    test_multisegment_order.py
    test_attachments.py
    fixtures/                 # 脱敏的钉钉载荷样本
  runtime/                    # 安装时创建，.gitignore，不进包
  config.toml                 # 安装时由模板生成，.gitignore
```

语言选 Python 标准库优先：文件队列、JSON、哈希、锁（`fcntl.flock`）标准库全覆盖；钉钉 SDK 若引入，隔离在 `adapter_dingtalk.py` 内，核心模块零第三方依赖，保证别的 Muse 环境可直接跑测试与 CLI。

### 15.2 安装流程（幂等，可重跑）

1. 解包 / clone 到 `~/workspace/dingtalk-hook/`（或用户指定根，写入安装清单）。
2. `scripts/install.py`：建 `runtime/` 目录树（700）、由模板生成 `config.toml`（已存在不覆盖）、生成 hook 薄脚本到 `~/hooks/scripts/dingtalk_inbox_poll.py`（内含 `$ROOT` 绝对路径）、生成 systemd unit 到用户服务目录、写 `install-manifest.json`（记录所有写到 `$ROOT` 之外的文件，供卸载精确回收）。
3. 用户本人填密钥（15.3）并在钉钉侧完成机器人配置；Muse 不经手密钥明文。
4. 注册 hook：新建 hook 默认禁用，先 dry-run 验证 silent / wake 判定正确，再启用，轮询 5s。
5. 启动 adapter 服务，`dingtalk-hook doctor` 全绿后，用真实钉钉消息做端到端验收（第 16 节），用户眼睛确认收到回复才算装好。
6. 升级：替换代码、跑 schema 迁移（`schema_version` 递增时提供迁移脚本，旧文件可读）、重跑 install（幂等）、doctor。`runtime/` 与 `config.toml` 永不被升级覆盖。

卸载：停 adapter、禁用并删除 hook、按 manifest 删除 `$ROOT` 外文件、最后删 `$ROOT`（含 runtime）。删完除钉钉侧机器人配置外无残留；是否保留 `runtime/` 归档由用户选，默认先询问。

### 15.3 密钥处理

- 钉钉应用密钥只供 adapter 使用，hook 与 CLI 不接触。存放走 Muse 的安全凭据流程注入 adapter 进程环境；退路是 `$ROOT/secrets.env`（600、gitignore、用户本人填写），systemd unit 只引用路径不写明文。
- 安装包、仓库、日志、消息 schema 中永不出现密钥；`doctor` 只报告“已配置 / 未配置”，不回显值。
- 给别的 Muse 分发时只发代码包，不带 `runtime/`、`config.toml`、`secrets.env`、日志。每个 Muse 用自己的钉钉机器人身份，避免同账号多实例抢消息。

### 15.4 版本与兼容

- 包版本（semver）与 `schema_version` 分开：schema 只增字段不删改语义；读到更高 `schema_version` 的文件时拒绝处理并进 dead + 系统事件，不猜。
- `INSTALL.md` 写明前置条件：Muse hook 能力、systemd 用户服务可用性、Python 版本、钉钉机器人权限清单（收消息、发消息、文件上传下载、@ 人），缺一项在安装前暴露，不装到一半才发现。

## 16. 验收测试矩阵

实现完成后至少覆盖（自动化用例 + 真机各一轮）：

| 场景 | 预期 |
|---|---|
| 单聊文本 / 群聊 @ / 群聊未 @ | 前两者 wake 并回复；未 @ 只落盘不回复 |
| 引用机器人旧消息提问 | quote 解析到 outbox 原文，回复带引用框 |
| 图片 / 文件收、发 | 落盘路径、sha256、原名正确；大文件超限有明确回复 |
| 平台重投同一消息 | seen 标记拦截，只处理一次 |
| Muse 忙时连发 3 条补充 | 合并为下一批一次回复，不逐条回、不丢 |
| 忙时发“取消上一条”（目标 pending / claimed / 已发） | 分别走取消、排队交代、更正段三条路径，话术如实 |
| hook 停 30 分钟后恢复 | 积压按序补投，标 late，agent 先查作废指令再回 |
| 回复 3 段中第 2 段发送失败 | 第 3 段暂停；重试成功后按序补发；进 dead 则通知决策 |
| 发送超时结果不明 | 进 unknown，不自动重发；对账后才补发或放弃 |
| adapter / agent 崩溃重启 | sending→unknown、claimed 不重复执行、staging 清理、doctor 全绿 |
| 重复 wake | claim 失败的 turn 直接结束，无重复回复 |
| 全新 Muse 按 INSTALL.md 安装 | doctor 全绿、真机消息往返成功、卸载无残留 |

## 17. 待核对项（实现前确认，不在本设计内编造）

1. Muse hook 协议细节：wake 载荷大小上限、忙时 wake 的排队 / 合并行为、hook state 助手 API。以官方文档 / 实测为准，核心设计已按最保守假设（wake 可能丢、可能重复、不能注入运行中 turn）兜底。
2. 钉钉侧能力：Stream 重投与断线补拉语义、引用发送支持度、@ 参数格式、文件 / 图片大小与格式上限、按 `client_msg_id` 查询发送结果的可行性。adapter 能力以 `capabilities` 标志暴露给核心（如 `quote_send: bool`、`query_by_client_id: bool`），不支持的能力走本文降级路径并在回执标注。
3. systemd 用户服务在目标 Muse 环境的可用性；不可用时 adapter 的保活退路（cron 拉起 / 手动启动）须在 INSTALL.md 写明差异（断线窗口变大、迟到补发更频繁）。
