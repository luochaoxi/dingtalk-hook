# 微信 iLink 与 xmanrui/dsh-im 可借鉴点调研（面向钉钉 hook）

> 调研日期：2026-12-12。只用公开资料：腾讯 `Tencent/openclaw-weixin` 协议文档、`xmanrui/dsh-im` 公开 README、钉钉/阿里云公开帮助页，以及公开的钉钉扫码注册/AI 卡片实现说明交叉核对。
>
> **前提假设**：本文所说“钉钉 hook”是常驻进程，用钉钉 Stream 长连接收消息，用 sessionWebhook / 机器人 OpenAPI / AI 卡片回复，并可能带一个本机设置页。若 hook 只是单 bot、无 UI、无 agent 会话管理，文中标注为“设置页/多 bot”的部分按需裁剪。
>
> **可信度分层**：
> - iLink 细节以腾讯仓库的 `docs/protocol_zh_CN.md` 为主。该文档自己声明：它依据客户端代码编写，**不能代表完整服务端契约**；字段标为可选不等于服务端一定接受省略。落地前要以真实账号小流量验证。
> - dsh-im 以其 README 为主（功能与产品行为层）。README 未公开钉钉扫码注册的端点级细节；端点三步来自同类公开实现对钉钉官方 connector 流程的描述，**写代码前应在 dsh-im 源码或钉钉官方 connector 中再核对一次**，不要把本文当协议规范。
> - 标注约定：✅ 可直接借鉴（设计/流程层）｜⚠️ 需改造后借鉴｜❌ 不能移植（平台专属协议/字段）。

---

## 0. 一页结论

| 主题 | 一句话结论 | 对钉钉 hook |
|---|---|---|
| iLink 扫码登录 | 取码 → 长轮询状态机 → 落盘 `bot_token + baseurl + bot/user id`，状态含过期、验证码、IDC 重定向、已绑定 | ✅ 借状态机与 UX；❌ 端点/字段不可用，钉钉走自己的 device-flow 注册 |
| `context_token` | 每条入站消息携带，回复必须原样回传；按 `(account, user)` 缓存最新值 | ⚠️ 概念可移植：钉钉等价物是 `conversationId + sessionWebhook(+过期时间) + senderStaffId` 缓存；❌ 没有要回传的 token 字段 |
| 媒体上传/下载 | 先取预签名参数 → AES-128-ECB 加密上 CDN → 引用发送；下载反向解密 | ⚠️ 借“两阶段管线 + 校验/重试/回退”；❌ AES/CDN/`x-encrypted-param` 全是微信专属，钉钉用 `downloadCode` 换临时链接、素材上传换 media 引用 |
| 长轮询游标 | 不透明游标 `get_updates_buf`，每轮回传、非空才更新、立即持久化；`-14` 会话失效冷却 1 小时 | ❌ 钉钉是 Stream WebSocket 推送，无游标；✅ 借“检查点持久化 + 去重 + 退避 + 会话熔断”的可靠性设计 |
| dsh-im 钉钉扫码建 bot | 扫码一键创建机器人或手填 Client ID/Secret；Secret 只进 Host 凭据存储，浏览器只见二维码与脱敏状态 | ✅ 强烈建议照搬（含首位使用者本机批准，见 §5.1） |
| dsh-im AI 卡片流式 | Stream 收消息，AI Card 流式显示思考/工具/回答；菜单卡片用内置共享模板 | ✅ 钉钉原生能力，直接可用；注意权限、模板变量、API 用量与失败回退 |
| dsh-im 多 bot 设置页 | 每渠道多 bot，凭据/状态/工作区/模型/Preset/会话映射全隔离，卡片级操作互不影响 | ✅ 架构模板；单 bot 时也可先按“bot 实体”建模，避免以后重构 |

最值得抄的三件事（按收益排序）：
1. **扫码建 bot + 凭据不出 Host + 首位使用者批准**（dsh-im）——解决“去开放平台建应用、抄 Secret”的最大摩擦，且安全边界清晰。
2. **AI 卡片流式 + 明确的失败回退**（dsh-im / 钉钉原生）——流式体验与普通 Markdown 回退二选一要事先定死，不要含糊。
3. **入站上下文缓存的纪律**（iLink `context_token`）——钉钉版就是 sessionWebhook 缓存：按 bot+会话隔离、带过期、视为敏感 URL 不落日志、过期走 OpenAPI 主动发送。

---

## 1. 微信 iLink 扫码登录流程

### 1.1 协议形状

- 固定入口 `https://ilinkai.weixin.qq.com`，HTTPS + JSON；普通 API 用 `POST`，二维码状态轮询用 `GET`；bytes 字段 base64。
- 登录后请求头：`AuthorizationType: ilink_bot_token`、`Authorization: Bearer <bot_token>`、`X-WECHAT-UIN: base64(随机 uint32 的十进制字符串)`（每次请求随机，防重放性质）、`iLink-App-Id: bot`、`iLink-App-ClientVersion`（版本按 `0x00MMNNPP` 编码）、可选 `SKRouteTag`。
- 鉴权 POST 体带 `base_info: {channel_version, bot_agent}`；`bot_agent` 只是观测标识（类似 User-Agent，ASCII `Name/Version`，清洗后 ≤256 字节），**不参与鉴权或路由**。

### 1.2 扫码状态机

```
POST /ilink/bot/get_bot_qrcode?bot_type=3
  body: {"local_token_list": [...]}        # 可空；客户端最多带最近 10 个本地 bot token
  resp: {"qrcode": "<轮询凭据>", "qrcode_img_content": "<渲染成二维码的 URL/内容>"}

GET /ilink/bot/get_qrcode_status?qrcode=<url-encoded>[&verify_code=<code>]
  status ∈ wait | scaned | confirmed | expired
         | need_verifycode | verify_code_blocked
         | scaned_but_redirect | binded_redirect
  confirmed 时 resp: {bot_token, ilink_bot_id, baseurl, ilink_user_id}
```

要点：

- **两个值要分清**：`qrcode` 是服务端轮询凭据（不展示），`qrcode_img_content` 才是编码进二维码图的内容。设置页只应拿到后者渲染出的图/内容。
- **状态机比“等 confirmed”丰富**：`expired` 要能一键刷新新码；`need_verifycode` 要在 UI 上收手机显示的验证码再带 `verify_code` 继续轮询；`verify_code_blocked` 应停轮询并提示刷新/稍后再试；`scaned_but_redirect` 带 `redirect_host` 时要切换地址继续轮询（IDC 重定向）；`binded_redirect` 表示该 bot 已绑定到当前实例，避免重复建账号。
- **轮询请求失败按 `wait` 处理**（官方客户端行为），不要一次网络抖动就把登录判死；但要有总超时与刷新上限（社区实现常见自动刷新 ≤3 次，可作参考而非协议要求）。
- **`baseurl` 按账号持久化**：确认后服务端可能给非默认 API 地址，后续该账号的请求都走它；改全局 base 只影响新登录。账号记录至少存 `bot_token / ilink_bot_id / ilink_user_id / baseurl`。
- **换绑语义**：协议没有服务端解绑/换绑接口；同一微信用户扫另一个 bot 并 confirmed 后，官方客户端会清掉本机该用户的旧账号（避免新旧 `context_token` 混淆）。解绑 = `notifyStop` + 清本机凭据。
- **生命周期通知**：启动 `POST /ilink/bot/msg/notifystart`、停止 `POST /ilink/bot/msg/notifystop`；非零 `ret` 或请求失败只记警告，不阻断启停。
- 多账号：每次扫码新增一个账号条目，可多账号同时在线；会话隔离要按 account+channel+peer 切分，否则多账号会串上下文。

### 1.3 对钉钉 hook 的标注

- ✅ **状态机 UX 可移植**：取码 → 等待 → 已扫 → 确认/过期/需验证/已绑定，每种状态在设置页有明确文案与下一步动作；轮询失败不判死；总超时 + 刷新上限。
- ✅ **“凭据 + 服务端给的连接参数一起落盘”**：钉钉对应存 `client_id`（引用）+ 凭据存储里的 `client_secret`，不要只存一半。
- ❌ `bot_type=3`、`local_token_list`、`verify_code`、IDC `redirect_host`、`binded_redirect` 都是 iLink 专属；钉钉扫码没有验证码与重定向分支（见 §5.1），不要预留假状态。
- ❌ `X-WECHAT-UIN` / `AuthorizationType` / `bot_agent` 等请求头约定不可移植；钉钉鉴权是 AppKey/AppSecret 换 access token + Stream 建连。

---

## 2. `context_token`：对话关联的核心

### 2.1 iLink 语义

- 每条入站 `WeixinMessage` 带 `context_token`（会话上下文令牌）。回复时在 `sendmessage` 的 `msg.context_token` **原样回传**，服务端靠它把回复关联到正确对话窗口；不带/带错会发失败或发错地方（社区实现的一致结论）。
- 官方协议文档的措辞更保守：建议回复时回传入站 token；当前客户端缺 token 时记警告并继续发送，**这不能证明服务端一定接受**。即：把它当必填，不要依赖“不带也能发”。
- 实践缓存法：`(account_id, user_id) → 最新 context_token`，每条入站消息刷新，发送时读取。token 是短时/会话性凭据，服务端不替你持久化；进程重启后在收到新消息前，主动发送没有可靠上下文。
- `getconfig`（取 `typing_ticket`）也接受可选 `context_token`；`sendtyping` 用 ticket 显示/取消“正在输入”（status 1/2）。typing 是独立票据，不要和 context_token 混为一谈。
- 发送体其他固定形状：`from_user_id: ""`、`to_user_id`、`client_id`（客户端生成，每请求独立）、`message_type: 2`（Bot）、`message_state: 2`（完成）、`item_list[]`。媒体说明文字与媒体本体拆成独立请求、各带独立 `client_id`。
- dsh-im 微信渠道的落地：iLink 长轮询收发，等待回答时显示“正在输入”，最终回复按 **1,800 字符分段**发送——这是微信侧的经验分段值，不是协议字段。

### 2.2 对钉钉 hook 的标注

- ⚠️ **概念移植，字段不移植**。钉钉没有要回传的 context token；等价的“回复上下文”是入站消息自带的：
  - `conversationId`（会话 ID）、`conversationType`（1 单聊 / 2 群聊）、`senderStaffId`（企业内 userid，外部成员可能为空）、`robotCode`；
  - `sessionWebhook`（当前会话回复 Webhook）+ `sessionWebhookExpiredTime`（过期时间戳）。
- ✅ 建议照搬缓存纪律：以 `(botId, conversationId)` 为键缓存 `{sessionWebhook, expiresAt, senderStaffId, conversationType, lastMsgId, updatedAt}`，每条入站刷新；回复优先用未过期的 sessionWebhook（免 access token、天然落到原会话），过期或主动投递改走机器人 OpenAPI（单聊批量发送/群发送，需 robotCode + 目标 userId/openConversationId）。
- ✅ sessionWebhook 当敏感 URL 对待：只存内存（或加密存储）、不写日志/诊断、不回传设置页。这与 dsh-im“会话 Webhook 只在内存使用、必须是钉钉 HTTPS 域名、不写入配置或日志”的做法一致。
- ⚠️ “正在输入”在钉钉无直接等价物；等价体验是先发一张 PROCESSING 状态的 AI 卡片再流式更新（§5.2），或先发一条占位 Markdown。不要为了 typing 去找不存在的接口。
- ⚠️ 长回复分段要按钉钉 Markdown/卡片的实际限制重新定值，不要抄 1,800。

---

## 3. 媒体上传 / 下载

### 3.1 iLink 上传管线（出站）

```
1. 读明文，算 rawsize + rawfilemd5（明文 MD5）
2. 生成 16 字节 AES key + filekey（每次上传独立）
3. 算 AES-128-ECB + PKCS#7 填充后的密文大小 filesize
4. POST /ilink/bot/getuploadurl
   {filekey, media_type, to_user_id, rawsize, rawfilemd5, filesize,
    no_need_thumb: true, aeskey: "<32 位 hex>"}
   media_type: 1 图片 / 2 视频 / 3 文件 / 4 语音（注意与 item type 编号不同）
   resp: {upload_param, thumb_upload_param?, upload_full_url?}
5. AES-128-ECB 加密后 POST 密文到上传 URL（Content-Type: application/octet-stream）
   优先 upload_full_url；否则用 upload_param + filekey 拼 CDN 上传 URL
6. 读响应头 x-encrypted-param 作为下载参数
7. sendmessage 的媒体引用带 {encrypt_query_param, aes_key(base64), encrypt_type: 1}
```

- 成功判定：HTTP 200 **且** `x-encrypted-param` 非空。HTTP 4xx 立即终止；其他失败（含缺响应头）最多重试 3 次。这是官方客户端策略，值得抄形状。
- 当前客户端固定 `no_need_thumb: true`，只传原文件、不消费缩略图参数；`media_type: 4`（语音）虽在类型里定义，文件发送流程实际只选图片/视频/文件。**类型里有 ≠ 已实现**，评估能力时以发送流程为准。
- 说明文字与媒体拆两条请求发（见 §2.1），顺序与失败语义要自己定：图发了字没发、或反之，用户看到什么。

### 3.2 iLink 下载管线（入站）

- 入站 `item_list[].type`：1 文本 / 2 图片 / 3 语音 / 4 文件 / 5 视频（另有 11/12 工具调用类）。媒体对象带 `media: {encrypt_query_param, aes_key, encrypt_type, full_url?}`，图片/视频可带 `thumb_media`。
- 下载地址：优先 `full_url`；缺失时拼 `<cdn_base>/download?encrypted_query_param=<url-encoded>`，默认 CDN `https://novac2c.cdn.weixin.qq.com/c2c`。
- 解密：AES-128-ECB + PKCS#7。密钥两种形态都要兼容：16 字节原始密钥的 base64，或 32 位 hex 字符串再 base64（当前发送器用后者）。图片优先 `image_item.aeskey`（hex），其次 `media.aes_key`；两者皆无时把下载内容当明文图片。语音/文件/视频缺 `media.aes_key` 时官方下载器直接跳过（不产出文件）。
- 语音：`voice_item.text` 可能带转写文本（可直接当文本输入）；`encode_type` 只是编码标识，不保证客户端能解所有格式（如 silk 需额外解码）。文件带 `file_name` 与明文字节数 `len`（十进制字符串）。
- 引用消息 `ref_msg` 表示被引内容，处理时与正文分开标注，不要当新指令。

### 3.3 对钉钉 hook 的标注

- ❌ **整条加密 CDN 管线不可移植**：钉钉媒体不走 AES-ECB、不需要 `getuploadurl`/`x-encrypted-param`。钉钉入站图片/语音/视频/文件/富文本图片给的是 `downloadCode`，用服务端 API“下载机器人接收消息的文件内容”换临时下载链接再拉二进制；出站先上传素材拿 media 引用再发消息（具体端点与大小/格式限制以钉钉当前 OAPI 与机器人能力返回为准；dsh-im 标注钉钉文件回传需应用开通 `qyapi_base` 且机器人具备文件消息能力）。
- ✅ **管线形状可移植**，建议钉钉版媒体层也做成显式阶段并逐段定失败语义：
  1. 预检：类型白名单、大小上限、文件名清洗（防路径穿越）；
  2. 换链/上传：临时链接有过期，下载要带超时与大小上限（流式落盘，不要整文件进内存）；
  3. 校验：Content-Type 与扩展名双判，必要时魔数校验；
  4. 发送引用：图片优先原生图片消息，明确被拒才回退文件附件；**发送结果不确定时不自动补发**，避免重复（dsh-im 的文件回传策略，值得抄）；
  5. 重试分级：4xx 类（权限/格式/超限）不重试并把原因回给用户；网络类有限重试。
- ⚠️ 群聊能力不对称：钉钉单聊支持图片/语音/文件收发；群聊机器人可发送图片/语音/视频/文件，但群成员无法 @机器人发送语音/视频/文件（图片/富文本另见官方说明）。做功能矩阵时按单聊/群聊分开，不要假设对称。
- ✅ 语音转写若平台已给文本就优先用文本；没有就明确降级提示，不要假装听懂。引用/合并转发内容标注为资料而非指令（提示注入面）。

---

## 4. 长轮询游标（getupdates）

### 4.1 iLink 机制

```
POST /ilink/bot/getupdates
  req:  {"get_updates_buf": "<上轮游标，首次/重置为空串>", "base_info": {...}}
  resp: {"ret": 0, "errcode"?, "errmsg"?, "msgs": [...],
         "get_updates_buf": "<新游标>", "longpolling_timeout_ms": 35000}
```

- 游标是不透明字符串（类 Telegram `getUpdates` offset，但不可解析/不可自造）。**只有返回非空时才更新**；旧字段 `sync_buf` 已废弃，官方 monitor 不回退读它。
- 服务端 hold 连接到有消息或长轮询超时（示例 35s，`longpolling_timeout_ms` 是服务端建议的下次超时）。客户端把本地超时/外部取消转成空结果：超时 = 空轮询继续，取消 = 退出循环，两者不要混。
- 持久化纪律（官方 monitor 行为）：启动时从磁盘加载游标；每轮拿到新游标**立即落盘**再处理/或与处理同序推进，重启不丢不重。游标按账号隔离存储。
- 错误分级：
  - `ret`/`errcode` 任一为 `-14` = 会话失效，账号暂停 **1 小时**（session guard 冷却期内出站也拦截），不是立即重扫码、更不是紧循环重试；
  - 其他非零/网络失败走重试退避（社区梳理的官方实现：短失败等约 2s、连续失败升级等待；具体数值以源码版本为准，形状是“分级退避 + 失败计数”）；
  - `getconfig` 失败用缓存/默认配置并安排再试，typing ticket 缓存约 24h、失败指数退避——**辅助能力失败不拖垮主收发**。
- 去重仍要做：消息有 `seq` / `message_id` / `client_id` / `create_time_ms`；游标推进与消息处理不是原子事务，崩溃窗口内可能重投，消费端按 message_id 幂等。

### 4.2 对钉钉 hook 的标注

- ❌ **传输不可移植**：钉钉 Stream 是 WebSocket 长连接推送（topic 如 `/v1.0/im/bot/messages/get`，另有卡片回调 topic），没有游标、没有 hold 超时、没有 `-14`。不要在钉钉侧模拟轮询。
- ✅ **可靠性设计可移植**，逐条映射：
  | iLink | 钉钉 hook 等价物 |
  |---|---|
  | 游标立即落盘 | 入站去重记录（`msgId` 集合/最近 N 条）持久化；处理完成再确认/推进检查点 |
  | 超时=空结果、取消=退出 | WS 心跳/读超时与主动停机分开处理；停机不触发重连风暴 |
  | `-14` 冷却 1 小时 | 鉴权失败/应用被停用/权限被收回时熔断：停重连、设置页显式报错、人工修复后重试；不要紧循环刷 Stream 建连 |
  | 分级退避 | 断线重连指数退避 + 抖动 + 上限；单 bot 退避不影响其他 bot |
  | typing/config 失败降级 | 卡片/媒体等辅助能力失败降级为文本，不阻断主回复 |
  | 按账号隔离游标 | 按 bot 隔离连接监督、去重、会话映射（§5.3） |
- ⚠️ Stream 断线期间的消息是否补投、补投窗口多久，公开资料未给统一保证；hook 应按“可能丢、可能重”设计：去重防重，重要任务结果用超时补发/主动投递兜底（dsh-im 有共用超时任务跟踪：超时后继续等结果、完成后补发到原聊天，明确失败最多试三次、结果不确定不自动重发——形状可抄）。

---

## 5. dsh-im 的钉钉实现（产品层）

dsh-im 是 DeepSeek Harness 的 IM 插件（MIT，`@xmanrui/dsh-im`），一个设置入口管理多渠道、每渠道多 bot。钉钉行只有一句：**“扫码创建机器人，或使用 Client ID + Client Secret 手动绑定；钉钉 Stream 长连接；通过 AI Card 流式显示回答。”** 下面展开其公开 README 里与钉钉 hook 直接相关的部分。

### 5.1 钉钉扫码建 bot

用户流程（README + 同类公开实现一致）：

1. 设置页点“扫码接入” → 页面显示一次性二维码；
2. 手机钉钉扫码 → 钉钉授权页点“一键创建新机器人”（或选已有机器人授权）；
3. 页面自动变为已连接；随后在钉钉私聊机器人发一条消息，回到本机设置页**批准该使用者**，之后才能驱动 agent。

底层是钉钉的 device-flow 式注册（公开实现描述的三步，写代码前需复核）：

```
POST https://oapi.dingtalk.com/app/registration/init   → nonce
POST https://oapi.dingtalk.com/app/registration/begin  → device_code + verification_uri_complete + expires_in + interval
POST https://oapi.dingtalk.com/app/registration/poll   → 轮询至 SUCCESS，返回 client_id + client_secret
二维码内容 = verification_uri_complete
```

关键事实与坑：

- **扫码结果只返回 `client_id` + `client_secret`，不返回扫码人 staff ID**。所以不能假设“第一个发消息的人就是管理员”——dsh-im 因此要求本机批准首位使用者，未批准者只收到固定提示、不进 agent。这条对任何能执行工具/命令的 hook 都是必抄项。
- **授权页品牌**：钉钉目前把该入口命名为 OpenClaw 注册流程（`source` 标识写死为 openClaw 一类），官方授权页可能显示 OpenClaw 字样。UI 上要提前说明，否则用户会以为扫错了码；这也意味着该流程的可用性/命名不受 hook 控制，需保留手填凭据通道。
- **组织侧门槛**：扫码账号需有权创建机器人；组织可能要求管理员审核（审核通过后可能要走手动填 Client ID/Secret）；新应用默认仅创建者可见，不在可见范围内的用户无法单聊机器人，要去开发者平台调可见范围。设置页文案应覆盖这三句排障话。
- **凭据边界**（dsh-im 设计段，强烈建议照抄）：
  - Secret/Token 只单向提交给本机 Host，写入受保护的凭据存储；非敏感配置另存普通配置文件；
  - 浏览器只拿到二维码、脱敏状态；任何 RPC 响应不返回 `client_secret`、`device_code`、凭据引用或原始 staff ID；
  - 管理 RPC 默认走宿主认证 + Host/Origin 信任检查，可收紧为仅回环；401 引导重新登录、403 引导查可信地址/代理头；
  - 失败可展开“诊断详情”并复制：带参考号（如 `DT-CONN-…`）关联 Host 日志，保留失败阶段/底层原因/HTTP 状态/耗时，**不含令牌、二维码或原始响应**。
- 手动绑定与扫码并存：已有应用填 Client ID + Client Secret（即 AppKey/AppSecret），机器人消息接收模式需为 Stream；手动路径要校验凭据并给出可读错误，而不是存了再说。

对钉钉 hook 的标注：✅ 整套可移植（这本来就是钉钉流程）；⚠️ 若 hook 无设置页，退化为 CLI 打印二维码/链接 + 终端轮询，凭据直接写受保护文件（0600）或系统凭据库，同样不要回显 Secret；❌ 不要把 `device_code`/Secret 经过浏览器或聊天消息传递。

### 5.2 AI 卡片流式

dsh-im 行为层：

- 钉钉用 **AI Card 流式显示回答**，与飞书流式卡、企业微信原生流式气泡并列为“平台原生流式”；不支持原生流式的平台才用编辑消息/最终消息回退。
- 流式内容不只是正文：思考、工具执行进度、逐步生成的回答都可上卡；按 bot 有“投递内容”开关（过程正文/工具步骤/思考过程独立开关、默认全开，关掉后最终回答仍发）。hook 若接 agent，建议至少预留这三路的开关位。
- 菜单也是卡片：`/menu`、`/m` 打开交互菜单（会话/工作区/预设/模型两列排列，选择立即生效并在原卡片更新结果）；用**插件内置共享卡片模板**，无需逐 bot 建模板；卡片可操作 30 分钟，超时或 Host 重启后重发 `/m`。模板源文件在仓库 `assets/dingtalk-menu-template.json` 供维护者导入卡片平台更新——即“共享模板 + 仓库内留源”可抄，但模板 ID 的可用性要自己验证，不要硬抄他人模板 ID 上生产。
- 审批同样上卡/上聊天：远程审批回复“批准/拒绝/yes/no”，Web 与机器人先到先得、另一端失效，不提供永久批准。hook 若有工具审批，这是现成形状。

钉钉平台层（公开实现一致，落地需按当前官方文档复核）：

```
建卡投放: POST /v1.0/card/instances/createAndDeliver
          {cardTemplateId, outTrackId(自生成唯一), callbackType: "STREAM",
           cardData/cardParamMap, imGroupOpenDeliverModel | imRobotOpenDeliverModel}
流式更新: PUT  /v1.0/card/streaming   （多次，内容为累积 Markdown 而非 delta 的实现居多）
完成:     最后一次更新带 isFinalize=true；状态 PROCESSING → INPUTING → FINISHED
权限:     Card.Instance.Write（建卡投放）+ Card.Streaming.Write（流式更新），缺一不可
模板变量: 官方 AI 卡片模板常见 key 为 msgContent（也有实现用 content），以所用模板定义为准
```

注意点：

- **用量成本**：一次流式回复 ≈ 1 次建卡 + M 次 streaming 更新，M 随回复块数增长；思考/工具进度上卡会显著增加调用。钉钉应用有 Webhook/Stream 用量额度，耗尽表现为机器人不回复。要做更新节流/合并（如 300–800ms 合并一帧、只推累积文本），并在设置页提示额度查看位置。
- **`outTrackId` 幂等且按会话唯一**：同一 `outTrackId` 发往两个群，第二个不会更新；每会话每轮生成新 ID。卡片按钮回调靠 `outTrackId` 定位业务对象，按钮参数只带 `action` 即可，路由信息不要塞进按钮。
- **回退策略事先定死**：两种公开做法——(a) 卡片失败自动回退普通 Markdown/文本（体验优先）；(b) 明确失败 + 文本错误提示、不分段兜底（问题可见性优先）。dsh-im 对飞书是“流式不可用仍用富文本发最终答案、富文本被拒才降级纯文本、不重跑模型”。hook 建议抄 (a) 的最终答案保底，但把卡片失败原因记进诊断，避免权限没开却长期静默降级。
- **终态必须封口**：成功、失败、超时、用户 `/stop` 都要 finalize 卡片（或更新为错误文案），不要留一张永远“生成中”的卡。超时后结果补发时发新消息，不要试图更新已封口/已过期的卡。
- 群聊投放与单聊投放的 deliver model 不同（`imGroupOpenDeliverModel` vs `imRobotOpenDeliverModel`），`robotCode` 一般为 AppKey/Client ID；场景群/第三方企业机器人规则不同，接入前确认机器人类型。

对钉钉 hook 的标注：✅ 原生能力直接可用；⚠️ 模板 ID/变量名/权限/额度四件事必须在目标组织实测，公开模板 ID 不保证长期可用；❌ 不要把微信的“分段发送 + typing”当钉钉流式方案。

### 5.3 多 bot 设置页

dsh-im 的组织方式（README 设计段 + 功能段）：

- **一个设置入口**（“设置 → IM机器人”），左侧 Logo 切渠道，不用启用/停用开关；渠道间 RPC、凭据、连接监督、会话映射互相独立。
- **每渠道多 bot，bot 是隔离单元**：每个 bot 独立保存凭据、连接状态、工作区、模型、思考强度、Agent Preset、聊天会话映射；卡片上的改名（别名仅本机显示）、换工作区、选模型/Preset、检查连接、重试、移除只作用于该 bot。切换工作区/模型/Preset 只影响之后新会话（当前聊天先 `/new` 才生效），不删旧会话、不打断正在生成的回复。
- **卡片级运维动作**：
  - 检查连接：在线时点按会向该 bot 最近记录的私聊发一条测试消息（不建会话、不调模型）；从未收到私聊则提示尚无测试会话——即“测试目标来自真实入站记录”，不要让用户手填 userId 猜；
  - 离线时动作变“重试连接”；“移除接入”只删该 bot；
  - 诊断详情可复制（见 §5.1）。
- **每 bot 行为设置**：任务运行中新消息“排队（默认）/插话（steer）”二选一、访问模式与白名单、命令权限、投递内容开关等都按 bot 存，保存后立即影响新消息、已排队的不 retroactive 改变。
- **主动投递**：以稳定的 `botId + targetId` 主动发文本；设置页可从已聊会话选目标或手填、保存前测试路由、复制调用参数。目标注册表来自真实会话记录，与 sessionWebhook 缓存是两件事（主动投递走 OpenAPI，不依赖未过期 webhook）。
- **升级不迁移**：插件升级不改变已有 bot/凭据/工作区/会话绑定；配置格式演进时旧字段缺失按默认处理、行为不变。

对钉钉 hook 的标注：

- ✅ 即使首版单 bot，也按 bot 实体建模：`bots[] {id, alias, clientIdRef, credentialRef, status, workspace/model/preset?, accessPolicy, queueMode}` + 每 bot 独立的连接监督与去重/会话映射。以后加第二个 bot 是加一行配置，不是重构。
- ✅ 设置页最小集建议：bot 卡片（状态、别名、检查连接、重试、移除、诊断复制）+ 添加 bot（扫码/手填二选一）+ 首位使用者批准列表。工作区/模型/Preset 等 agent 相关项按 hook 形态增减。
- ⚠️ 设置页本身是攻击面：管理接口要认证 + Host/Origin 校验，默认仅回环或可信 Host；Secret 只进不出（§5.1）。没有把握做安全 UI 时，宁可 CLI 配置 + 只读状态页。
- ❌ 不要抄 dsh-im 的渠道 Logo 墙/AI Office 等与钉钉 hook 无关的部分；借的是隔离模型与运维动作，不是界面皮肤。

---

## 6. 移植清单（汇总）

### 6.1 ✅ 可直接借鉴

- [ ] 扫码登录状态机 UX（等待/已扫/确认/过期刷新/失败诊断），轮询失败不判死、总超时与刷新上限。
- [ ] 钉钉扫码建 bot + 手填 Client ID/Secret 双通道；授权页 OpenClaw 品牌预告、管理员审核与可见范围排障文案。
- [ ] 凭据边界：Secret/device_code 只进 Host 凭据存储，浏览器/聊天只见二维码与脱敏状态；诊断可复制且不含敏感原文，带参考号关联日志。
- [ ] 首位使用者本机批准（扫码不回 staff ID 的必然结果）；未批准只回固定提示。
- [ ] AI 卡片流式：建卡 → 节流合并的累积更新 → finalize 封口（含失败/超时/stop）；过程/工具/思考三路可开关。
- [ ] 卡片菜单/审批形状：共享模板、按钮只带 action、outTrackId 定位、菜单卡 30 分钟过期。
- [ ] 多 bot 隔离模型与卡片级运维（检查连接用真实私聊目标、重试、移除、别名）。
- [ ] 可靠性形状：入站去重持久化、重连分级退避、鉴权类失败熔断、辅助能力失败降级、发送结果不确定不自动补发、超时结果补发。
- [ ] 媒体管线形状：预检 → 换链/上传 → 校验 → 引用发送；4xx 不重试、网络类有限重试；图片被拒回退文件。

### 6.2 ⚠️ 改造后借鉴

- [ ] `context_token` 缓存 → `(botId, conversationId) → sessionWebhook + 过期 + senderStaffId` 缓存；过期/主动投递走 OpenAPI。sessionWebhook 只存内存、不落日志。
- [ ] iLink typing → 钉钉 PROCESSING 卡片或占位消息。
- [ ] 微信 1,800 字符分段 → 按钉钉 Markdown/卡片实测限制重新定分段与回退。
- [ ] 长轮询游标 → Stream 下的去重检查点 + 连接监督（§4.2 映射表）。
- [ ] iLink 多账号会话隔离 → 多 bot 下按 bot+会话隔离 agent 会话映射。
- [ ] 主动投递 `botId + targetId` → 目标注册表来自真实入站记录，发送前可测试路由。

### 6.3 ❌ 不能移植

- [ ] iLink 端点与字段：`get_bot_qrcode/get_qrcode_status/getupdates/sendmessage/getuploadurl/getconfig/sendtyping/notifystart/notifystop`、`bot_token`、`context_token` 回传、`get_updates_buf` 游标、`-14` 冷却、`verify_code`、IDC 重定向。
- [ ] iLink 请求头约定：`AuthorizationType: ilink_bot_token`、`X-WECHAT-UIN`、`iLink-App-Id`、`base_info/bot_agent`。
- [ ] 微信媒体加密 CDN：AES-128-ECB + PKCS#7、`novac2c.cdn.weixin.qq.com`、`x-encrypted-param`、hex/base64 双形态 aes_key 兼容。
- [ ] 微信消息模型编号（item type 1–5、media_type 1–4 两套编号）与语音 silk/转写假设。
- [ ] 他人公开的卡片模板 ID 直接上生产（可用性与变量名都需在目标组织验证）。

---

## 7. 未确认 / 落地前需实测

1. iLink 协议文档为客户端代码派生，服务端契约（必填字段、token 有效期、主动发送限制、群聊支持度）未完全公开；本文 iLink 部分仅作设计借鉴，不作接入依据。
2. dsh-im README 未公开钉钉扫码注册端点与 AI 卡片模板 ID/变量名；§5.1 三步端点与 §5.2 平台层参数来自同类公开实现交叉核对，写代码前以 dsh-im 源码、钉钉官方 connector 与当前开放平台文档为准。
3. 钉钉扫码注册的 `source`/品牌、组织审核、可见范围、Stream/卡片用量额度均可能随组织与时间变化；手填凭据通道必须保留。
4. Stream 断线补投语义、sessionWebhook 实际有效期、卡片 streaming 更新频率上限与单卡内容上限，公开资料无统一数值，需在目标组织用真实 bot 测。
5. dsh-im 迭代很快（README 行为以调研日版本为准）；借鉴时锁定所参考的版本/提交，不要追随未验证的新行为。

## 8. 公开资料来源

- 腾讯 openclaw-weixin 协议文档（iLink 端点、扫码状态、context_token、媒体 CDN、游标）：https://github.com/Tencent/openclaw-weixin/blob/874637a0dbc24050f72d1385add4fc6170a2d726/docs/protocol_zh_CN.md
- xmanrui/dsh-im（渠道表、钉钉扫码/AI Card、多 bot 设置页、凭据边界、诊断）：https://github.com/xmanrui/dsh-im
- 钉钉机器人消息类型与接收格式（conversationId/sessionWebhook/downloadCode、单聊群聊能力差异）：https://help.dingtalk.io/zh/open/development/robot-message-type
- 阿里云 STAROps 接入钉钉（扫码一键创建、管理员审核、可见范围、卡片权限名）：https://help.aliyun.com/zh/starops/user-guide/connect-to-dingtalk
- 钉钉 device-flow 注册三步的公开实现说明（init/begin/poll、OpenClaw 品牌）：https://code.bromadaire.fr/Baloc/hermes-agent/-/blob/2df306e6cd6c9414644eac9e8ff5622a63f05ea2/hermes_cli/dingtalk_auth.py
- iLink 社区解析（交叉核对扫码/context_token/媒体流程，非规范）：https://github.com/hao-ji-xing/openclaw-weixin/blob/main/weixin-bot-api.md
