# 钉钉机器人 Stream 模式全功能 API 调研

> 调研日期：2026-12-12。只用公开资料，未索取、未使用任何凭据，未做真机/真实账号验证。
>
> 标注口径：
> - ****：钉钉官方帮助/开放平台公开文档（或其镜像）明确写明。
> - ****：钉钉官方开源项目或多个公开实现一致使用；不等于官方文档承诺，字段可能随版本变化。
> - ****：只有单方说法、推测，或本次公开检索未找到可靠依据；上线前必须真机验证。
> - ****：公开资料互相矛盾，文中并列写明，不取其一当结论。

## 0. 总览：Stream 只解决“收”，发仍走 HTTP

- 企业内部应用机器人消息接收模式选 Stream 后，客户端主动向钉钉网关建出站 WebSocket 长连接，无需公网回调地址；单聊消息、群里 @ 机器人的消息经长连接推送。建连流程（公开实现一致）：`POST https://api.dingtalk.com/v1.0/gateway/connections/open`（带 clientId/clientSecret 与订阅列表）换 `endpoint + ticket`，再连 `{endpoint}?ticket=<url-encoded ticket>`；机器人消息订阅 topic 固定为 `/v1.0/im/bot/messages/get`，类型 `CALLBACK`；另有 `SYSTEM` 类型的 `ping`/`disconnect` 帧由 SDK 内部处理。
- 每帧回调必须回 ACK，否则服务端重推（公开实现称约 60 秒后重推、重推时协议层 messageId 可能变化），因此要“先 ACK、后异步处理”并按业务层 `msgId` 去重（常见做法：5 分钟窗口）。
- 同一套凭据只应维持一条连接；多实例/多机器同凭据连接会导致回调被随机分流。
- 发消息不在 Stream 连接上发，而是三条 HTTP 路径（见 §3）：入站自带的 `sessionWebhook`、主动发送 API（单聊 `oToMessages/batchSend`、群聊 `groupMessages/send`）、AI/互动卡片 API。另有群自定义机器人 Webhook（只能发不能收、20 条/分钟限流），与应用机器人是两套东西，不要混用其限流口径（见 §9）。

## 1. 收消息：文本 / 图片 / 文件 / 语音

### 1.1 入站消息体公共字段

官方《消息发送与接收类型》列出的字段（Stream 与 HTTP 回调消息体相同，HTTP 模式多 `timestamp`/`sign` 头）：

| 字段 | 说明 |
|---|---|
| `msgId` | 加密的消息 ID（去重、表情回应的 `openMsgId` 来源） |
| `msgtype` | `text` / `richText` / `picture` / `audio` / `video` / `file` |
| `conversationType` | `1` 单聊，`2` 群聊 |
| `conversationId` | 会话 ID（群聊时即主动发群消息要用的 `openConversationId`） |
| `conversationTitle` | 群聊才有 |
| `senderStaffId` | 发送者 userId（企业内成员；外部成员为空；应用发布上线后才返回） |
| `senderNick` / `senderId` / `senderUnionId` / `senderCorpId` / `senderPlatform` / `isAdmin` | 发送者昵称/加密 ID/unionId/企业/平台/是否管理员 |
| `chatbotCorpId` / `chatbotUserId` | 机器人所在企业 / 加密机器人 ID |
| `robotCode` | 机器人编码（自定义机器人无此字段）；下载文件、主动发送、表情回应都要用，优先取回调里的值 |
| `atUsers` | 被 @ 人列表：`dingtalkId`（加密）、`staffId`（userId，外部用户为空）、`unionId` |
| `isInAtList` | 机器人是否在 @ 列表中（群聊判断“是否在叫机器人”的结构化依据，不要靠解析正文里的 @昵称） |
| `sessionWebhook` / `sessionWebhookExpiredTime` | 本会话临时回复地址及过期时间戳（毫秒），见 §3.1 |
| `createAt` | 消息时间戳（毫秒） |

### 1.2 各类型载荷与场景限制

| 类型 | `msgtype` | 关键字段 | 单聊（人与机器人） | 群聊（@机器人） |
|---|---|---|---|---|
| 文本 | `text` | `text.content` | ✅ | ✅ |
| 富文本（图文混排） | `richText` | `content.richText[]`，元素含 `text` 与 `picture`（图片带 `downloadCode`） | ✅ | ✅ |
| 图片 | `picture` | `content.downloadCode` | ✅ | ✅ |
| 语音 | `audio` | `content.downloadCode`、`content.recognition`（语音识别文本）、`content.duration`（毫秒） | ✅ | ❌ 官方明确：群聊 @机器人不支持接收语音 |
| 视频 | `video` | `content.downloadCode`、`videoType`、`duration`（毫秒） | ✅ | ❌ 同上 |
| 文件 | `file` | `content.downloadCode`、`fileName` | ✅ | ❌ 同上 |

注意：官方文档文件消息一节把 `msgtype` 误写为 `video`，结合上下文应为 `file`，实现时以真机回调为准。

- 有公开实现称“在群里引用一条文件/图片消息再 @机器人”可以绕过群聊文件限制拿到被引用附件；官方文档未承诺此路径，需真机验证后才能依赖（引用字段见 §5）。
- 合并转发（聊天记录）也能以引用/转发形态到达，公开实现会展开为文本并对图片/文件/音频/视频做占位；官方消息类型表未单列此类型，字段形态，不要假设稳定。

### 1.3 媒体下载：downloadCode → 临时链接

图片/语音/视频/文件/富文本图片都不给直链，只给临时下载码 `downloadCode`，两步取文件：

```http
POST https://api.dingtalk.com/v1.0/robot/messageFiles/download
Header: x-acs-dingtalk-access-token: <accessToken>
Body: { "downloadCode": "<回调里的 downloadCode>", "robotCode": "<回调里的 robotCode>"}
→ 返回临时下载链接，再 GET 该链接取二进制
```

- 权限：企业内机器人发送消息权限。`downloadCode` 与 `robotCode` 必须配对（即接收该消息的那个机器人），否则报 `invalidParameter.robotCode.auth`；下载码有误/过期报 `invalidParameter.robotCode.downloadCode`。
- `downloadCode` 与临时链接的具体有效期官方未在所查页面写明；有第三方称约 5 分钟。稳妥做法：收到即下载落盘，不要存码后用。
- 语音自带 `recognition` 识别文本，很多场景可免 ASR；识别质量与语种覆盖。

## 2. 鉴权与 robotCode

- 主动 API 先换 accessToken：`POST https://api.dingtalk.com/v1.0/oauth2/accessToken`，body `{appKey, appSecret}`，返回 `accessToken` + `expireIn`（7200 秒）；后续请求头 `x-acs-dingtalk-access-token: <accessToken>`。Token 必须集中缓存、提前刷新（有获取频率限制，不要每条消息都换）。
- `robotCode` 通常等于应用的 AppKey（即 Stream 的 clientId）；但回调里有现成的 `robotCode` 字段，下载/表情/主动发送优先用回调值，配置里的 clientId 只作兜底。扫码创建的机器人同理（见 §8）。
- 媒体上传走旧版 oapi 接口（§4.1），多个公开实现为它单独用旧版 `gettoken` 换 oapi token，与 v1.0 token 分开缓存；也有实现直接复用。哪种在当前账号体系下可用，需真机验证。

## 3. 发消息：三条路径对比

### 3.1 sessionWebhook（被动回复）

- 每条入站消息自带 `sessionWebhook`（形如 `https://oapi.dingtalk.com/robot/sendBySession?session=...`）与 `sessionWebhookExpiredTime`。向它 POST 即可回复到同一会话，**不需要 accessToken**。
- Webhook 方式支持类型：text、markdown、link、actionCard、feedCard；**不支持图片、语音、文件、视频**（官方类型表明确 ❌）。要在回复里带图片，只能 markdown 内嵌图片语法（图片 URL 或 media_id 的渲染可靠性见 §4.2 的），或改走主动 API 发独立媒体消息。
- 报文形态（与群自定义机器人 Webhook 相同）：
- 文本：`{"msgtype":"text","text":{"content":"..."},"at":{"atUserIds":["<userId>"],"atMobiles":["<手机号>"],"isAtAll":false}}`
- Markdown：`{"msgtype":"markdown","markdown":{"title":"首屏透出标题","text":"..."},"at":{...}}`，title 必填。
- 有效期：官方只给过期时间戳字段、不承诺时长；公开实现有“约 2 小时”“约 35 分钟”两种说法。正确做法是只认 `sessionWebhookExpiredTime` 并留安全余量（如提前 5 分钟停用），过期后降级主动 API。机器人自己发消息不会刷新 sessionWebhook，只有用户再发消息才有新的。
- 缓存 sessionWebhook 时要校验域名为 `api.dingtalk.com`/`oapi.dingtalk.com`（防 SSRF），并按会话缓存、过期清理；进程重启后缓存丢失是常见故障，过期/缺失时应自动降级 §3.2，而不是报错丢消息。
- 单条长度：有实现称 sessionWebhook 文本约 2000 字符、长回复需分片（另有 markdown 约 3800 字符分片的说法）。官方未在所查页面给出上限，按“分片发送”设计并真机核对。

### 3.2 主动发送 API（oToMessages/batchSend 与 groupMessages/send）

接口方式支持全部类型：text、markdown、图片、link、ActionCard、语音、文件、视频（FeedCard 仅 Webhook 有）。统一形态：`msgKey`（模板 key）+ `msgParam`（**JSON 字符串**，不是对象，传对象会 400）。

单聊（批量）：

```http
POST https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend
Header: x-acs-dingtalk-access-token: <accessToken>
Body: {
"robotCode": "<robotCode>",
"userIds": ["<senderStaffId>"], // userId/staffId，最多 20 个
"msgKey": "sampleText",
"msgParam": "{\"content\":\"你好\"}"
}
```

群聊：

```http
POST https://api.dingtalk.com/v1.0/robot/groupMessages/send
Body: {
"robotCode": "<robotCode>",
"openConversationId": "<回调 conversationId>",
"msgKey": "sampleMarkdown",
"msgParam": "{\"title\":\"标题\",\"text\":\"正文\"}"
// @ 字段见 §4.3
}
```

- 两条路径不可互换：单聊按收件人 staffId 寻址，群聊按 conversationId 寻址；把单聊 conversationId 发到群接口会报错。
- userId 体系：发送 API 只认企业内 `userId`（= `staffId`，即回调 `senderStaffId`）；`unionId`/`openId` 不能直接发。外部群外部成员 `senderStaffId` 为空，这类人无法用主动单聊 API 触达。
- 权限：企业内机器人发送消息权限；应用需发布、机器人可见范围需覆盖收件人，否则收得到发不出。
- 返回：单聊成功含 `processQueryKey`（可查已读/撤回，官方单聊文档提及查询已读与撤回机器人消息接口，本次未深挖字段）。

### 3.3 路径选择建议（基于上文事实的推论）

| 场景 | 路径 | 理由 |
|---|---|---|
| 即时回复文本/markdown | sessionWebhook 优先，失败/过期降级主动 API | 免 token、天然定位会话；但会过期且不能发媒体 |
| 发图片/文件/语音、定时/主动通知、无入站上下文 | 主动 API | 唯一支持媒体类型；需 token + robotCode + 目标 ID |
| 流式长回答、审批按钮 | AI 卡片（§7） | 原地更新，不刷屏 |

## 4. 发媒体：media_id 上传与各 msgKey

### 4.1 上传媒体文件

```http
POST https://oapi.dingtalk.com/media/upload?access_token=<oapi token>&type=image|voice|video|file
Content-Type: multipart/form-data，文件字段名 media（带文件名）
→ { "errcode": 0, "media_id": "@...", "type": "...", "created_at":...}
```

- `media_id` 无公开 URL，不能拼 `down.dingtalk.com/media/<id>` 当直链用（公开实现实测 404）。
- 大小/格式：旧资料称 image ≤1MB（jpg/gif/png/bmp）、voice ≤2MB（amr/mp3/wav）、video ≤10MB（mp4）、file ≤10MB（doc/docx/xls/xlsx/ppt/pptx/zip/pdf/rar）；较新的公开实现按 20MB 设计图片/文件。官方当前上限，实现时按较小值预检、超限明确报错，真机核对后再放宽。
- `media_id` 有效期：官方未在所查资料写明；不要跨天复用，发送前现传现用。
- 前导 `@` 处理：有公开实现称嵌入 markdown/卡片前要去掉 `@`，而 sampleFile/sampleAudio/sampleVideo 要用带 `@` 的原始 media_id。逐类型真机验证，不要全局 strip。

### 4.2 各类型 msgKey / msgParam

| 类型 | msgKey | msgParam（JSON 字符串内容） | 说明 |
|---|---|---|---|
| 文本 | `sampleText` | `{"content":"..."}` | |
| Markdown | `sampleMarkdown` | `{"title":"...","text":"..."}` | title 为首屏透出内容 |
| 图片 | `sampleImageMsg` | `{"photoURL":"..."}` | 官方称 photoURL 可填完整 URL 或 mediaId；但有公开实现实测“只接受可公网抓取的 URL、media_id 不渲染”，改走 sampleFile 发图。**本地图片最稳妥的公开路线是上传后用 sampleFile 发送；sampleImageMsg+media_id 必须真机验证后才能用** |
| 文件 | `sampleFile` | `{"mediaId":"@...","fileName":"表格.xlsx","fileType":"xlsx"}` | 官方称 fileType 支持 xlsx/pdf/zip/rar/doc/docx；更宽的扩展名支持 |
| 语音 | `sampleAudio` | `{"mediaId":"@...","duration":"<毫秒>"}` | 官方称支持 ogg、amr |
| 视频 | `sampleVideo` | `{"duration":"<秒>","videoMediaId":"...","videoType":"mp4","picMediaId":"<封面 mediaId>","width":..,"height":..}` | 需另传封面图 |
| 链接 | `sampleLink` | `{"title":"...","text":"...","picUrl":"...","messageUrl":"..."}` | 不支持 @ |
| ActionCard | `sampleActionCard` 等（2–6 为多按钮变体） | `{"title":"...","text":"...","singleTitle":"...","singleURL":"..."}` | 跳转型按钮；要回传点击用互动卡片（§7） |

Markdown 语法为子集（标题、粗体、链接、图片、列表、引用、代码块、表格等在公开实现中有支持记录；确切子集以官方 markdown 说明为准，窄屏表格横向滚动）。

### 4.3 @ 人

- 入站：`isInAtList` 判断机器人是否被 @；`atUsers[]` 给出所有被 @ 人的 `staffId`/`unionId`。群聊默认只有 @ 机器人消息才推送（个别实现提到可配置接收全部群消息，官方口径）。
- sessionWebhook 出站：`at: {atUserIds, atMobiles, isAtAll}`，且正文 content/text 里要带 `@<userId>` 或 `@<手机号>` 才真正生效；只有群成员可被 @，非成员手机号会被脱敏。link/feedCard 不支持 @。
- 主动群聊 API 出站：`groupMessages/send` body 可带 `atUserIds`、`atOpendingtalkIds`、`isAtAll`（钉钉官方开源 SDK 规格中有此字段）；是否还需正文内嵌 `@userId`、单聊 API 是否支持 @（无意义），真机核对。
- @所有人是否受群权限/机器人权限限制。

## 5. 引用 / 回复字段

- 入站引用：用户引用（回复）一条消息再发给机器人时，回调里带引用元数据。公开代码显示形态为消息内容对象内嵌 `isReplyMsg: true` 与 `repliedMsg: {msgId, msgType, senderId, senderNick, content: {...}}`（text 与 richText 两种载荷位置都出现过）；钉钉官方开源 connector 有递归解析引用的实现（最多 3 层，覆盖 text/richText/picture/video/audio/file/markdown/interactiveCard，被引用媒体的 downloadCode 会一并提取）。但官方消息类型文档未列这些字段，**确切字段名/嵌套位置，必须抓真机回调样本定版**，且要容忍新旧两种形态。
- 被引用的是机器人自己的回复/AI 卡片时，引用里可能只有卡片/消息别名而非原文，公开实现靠本地保存的出站记录反查；无本地记录时只能拿到有限预览。即：想支持“引用机器人上一条回答追问”，必须自己落库出站消息。
- 出站引用（机器人回复时挂引用原消息）：本次检索未找到官方文档承诺的字段（如 repliedMessageId/quoteMsgId）；有第三方 issue 声称平台支持但未给出字段证据。sessionWebhook 与主动 API 的公开报文里均无引用字段。结论：在真机验证出字段前，按“不支持原生引用回复”设计（可用 @ 提问人 + 正文摘录代替）。

## 6. 表情回应（emotion reply / recall）

（钉钉官方开源 connector 使用，官方文档另有“表情回应范围”页被引用，但接口本身未在所查官方页列明）：

```http
POST https://api.dingtalk.com/v1.0/robot/emotion/reply # 贴表情
POST https://api.dingtalk.com/v1.0/robot/emotion/recall # 撤回表情
Header: x-acs-dingtalk-access-token: <accessToken>
Body: {
"robotCode": "<回调 robotCode，缺省用 clientId>",
"openMsgId": "<回调 msgId>",
"openConversationId": "<回调 conversationId>",
"emotionType": 2,
"emotionName": "🤔思考中",
"textEmotion": {
"emotionId": "2659900",
"emotionName": "🤔思考中",
"text": "🤔思考中",
"backgroundId": "im_bg_1"
}
}
```

- 典型用法：收到消息立即贴 🤔/👀 表示处理中，回复完成后 recall。无打字指示的钉钉里这是主要即时反馈手段。
- 可用表情全集、`emotionId` 取值表、单聊/群聊是否都可用、贴表情是否消耗 API 调用量、失败错误码。`2659900`/`im_bg_1` 是公开实现里的现成组合，照抄前真机验证渲染效果。
- 表情回应是“机器人给用户消息贴”，用户给机器人消息贴表情是否会回调给机器人（未找到公开证据）。

## 7. AI 卡片 / 互动卡片

### 7.1 能力与前置

- 两种卡片：AI 卡片（流式输出：处理中→输出中→完成等状态，同一张卡原地更新 markdown）与互动卡片（按钮点击回传，如审批同意/拒绝）。模板在开放平台卡片平台创建（场景选 AI 卡片），模板 ID 形如 `xxxx.schema`；也有钉钉发布的公共 AI 卡片模板可直接用、免建模板（模板 ID 以各实现配置为准，勿硬编码来历不明的值）。
- 权限：`Card.Instance.Write`（创建投放）、`Card.Streaming.Write`（流式更新）；另需机器人发送消息、媒体上传下载等权限。应用发布后权限才生效。

### 7.2 创建 / 流式更新 / 更新

```http
POST https://api.dingtalk.com/v1.0/card/instances/createAndDeliver # 创建并投放
PUT https://api.dingtalk.com/v1.0/card/streaming # 流式更新（isFinalize=true 收尾）
（另有更新卡片实例接口 updateCard 一类，改 cardData 变量）
```

创建关键字段：`cardTemplateId`、`outTrackId`（开发者自定的卡片实例跟踪 ID，后续更新/回调都靠它；按 outTrackId 幂等，同一 ID 发往两个群第二个不会更新，每群每卡要唯一）、`openSpaceId`（场域标识，格式 `dtv1.card//...`，单聊/群聊的 spaceType 与投放模型字段名在公开实现间有出入，单聊字段名写错会 400——，以真机/官方 SDK 为准）、`cardData.cardParamMap`（模板变量，值均为字符串；AI 卡片状态变量 `flowStatus`：1 处理中、2 输出中、3 完成、4 执行中、5 失败）、投放模型（机器人/会话信息）。

- 流式更新把增量/全量 markdown 写进模板的流式组件变量（如官方模板的 `msgContent`/`content`，变量名必须与模板定义一致，写错不报错、只渲染为空）。
- 更新频率：每块一次 API 调用，公开实现普遍做节流合并；官方流式更新限频未在所查资料写明，过密更新既耗调用量（§9）也可能被限流。
- 卡片内嵌图片：markdown `![](media_id)` 在卡片/ActionCard 中有公开实现使用；与 §4.2 的 `@` 前缀冲突问题相同，需真机验证。

### 7.3 卡片回调（按钮点击）

按钮开启“回传”后，点击经 Stream（或 HTTP）回调：

```json
{
"type": "actionCallback",
"outTrackId": "<卡片实例 ID>",
"corpId": "...",
"userId": "<点击人 userId>",
"content": "{\"cardPrivateData\":{\"actionIds\":[\"1\"],\"params\":{\"action\":\"accept\"}}}"
}
```

- `params` 即模板按钮 `value` 里预埋的业务参数；靠 `outTrackId` 定位业务对象、靠回调 `userId` 知道谁点的。
- 回调响应可直接带 `cardData.cardParamMap` 原地更新卡片；注意只传部分变量会把其余变量清空，要么全量回写、要么只回 `outTrackId` 再走更新接口。
- 回调同样要立即 ACK 并按 messageId 去重，否则约 60 秒重推（同 §0）。

## 8. 扫码创建机器人可行性（dsh-im 机制）

以 xmanrui/dsh-im（及单渠道版 dsh-dingtalk）公开 README 为据：

- 流程：本地设置页生成一次性二维码 → 手机钉钉扫码 → 钉钉授权页点「一键创建新机器人」→ 插件自动拿到机器人凭据并以 Stream 长连接上线，全程不在开放平台手工建应用。钉钉当前把该扫码入口命名为 OpenClaw 注册流程，官方授权页可能显示 OpenClaw 品牌；协议参考钉钉官方 MIT 开源项目 `DingTalk-Real-AI/dingtalk-openclaw-connector` 的扫码注册实现，消息长连接用官方 `dingtalk-stream`。
- 前提：扫码账号已加入一个企业/组织且有权创建机器人；无组织/无权限账号扫不了。
- 返回内容：只有机器人 `client_id` + `client_secret`，**不返回扫码人的 staffId**。因此插件无法假定第一个发消息的人是管理员，需要本机批准首个使用者、并建议在开放平台限制机器人可见范围。可重复扫码添加多个机器人，各自独立凭据/连接/会话。
- 凭据处理（该实现的做法，可作设计参考）：二维码与脱敏状态才进前端，`client_secret` 直接写本机凭据服务，不回传浏览器。

可行性判断：

- 技术上可行且已有多个公开实现（dsh-im、Hermes 等均含 QR 注册流程），本质是复用钉钉为 OpenClaw 暴露的机器人创建授权协议，产出标准 clientId/clientSecret，之后与手工建应用的机器人无区别（Stream 收、主动 API 发、卡片、表情都走同一套）。
- 该注册端点是否对任意第三方长期开放、是否有品牌/用途限制、钉钉是否会变更或关闭；官方开放平台文档未将其列为通用 API。把它做成唯一接入方式有单点失效风险，应保留“手工填 clientId/clientSecret”兜底。
- 扫码创建的机器人默认权限集（卡片、媒体、通讯录等）与可见范围是否与手工建应用一致；若默认权限不足，仍可能要去开放平台补开权限并发布。
- 合规提示：授权页显示第三方品牌时，要向扫码人说明实际接入的是自有系统，避免误认。

## 9. 断连、重连与“12 小时”

- “Stream 连接约 12 小时被服务端断开”这一具体时长，本次公开检索未找到官方文档或可靠实测出处（任务中提到的 12h 断连现象与公开资料对不上号：另有平台称“服务端约每 30 秒断开做负载均衡”——同样只有单方说法、与 12h 说法互相矛盾）。可确认的只有机制层事实：
- 服务端会通过 `SYSTEM/disconnect` 帧通知断开/切换，客户端应立即重连；心跳为客户端 ping、服务端 pong，pong 超时即判定连接已死并重连（半开连接靠这个发现，不能只等 TCP 报错）。
- 重连要重新走 `connections/open` 换新 endpoint/ticket（ticket 与连接绑定、不可复用旧的），并做指数退避 + 抖动（如 2→5→10→30→60 秒封顶）；进程级守护（容器 restart 策略/systemd）兜底未捕获异常退出。
- 断连期间消息靠服务端重推 + 业务层 msgId 去重兜底，但重推窗口有限（公开实现以约 60 秒/5 分钟去重窗口设计）；长时间离线（进程停机数小时）期间的消息是否补推，不要假设不丢。
- 设计结论：无论真实断开周期是 30 秒、12 小时还是随机，正确实现都是同一套——心跳探活、disconnect 立即重连、退避重连、先 ACK 后处理、msgId 去重、连接状态可观测（最后收帧时间告警）。不要写“每 12 小时主动重连”这类针对未证实周期的逻辑。

## 10. 限流与调用量

分清三层，不要混用：

1. **群自定义机器人 Webhook**：每机器人 20 条/分钟，超限限流 10 分钟。这是自定义机器人的规则，**不直接适用于企业内部应用机器人**；但 sessionWebhook 是否套用同一计数。
2. **服务端 OpenAPI 频率**：企业内部应用每应用每接口 40 次/秒（错误码 90018）、1500 次/分钟（90006）；IP 维度 20 秒 6000 次、触发禁 5 分钟；全局维度错误码 90002。主动发送、媒体上传/下载、卡片创建/流式更新、表情回应都吃这层（各自接口分别计数）。
3. **月调用量配额**：标准版 OpenAPI 累计 1 万次/月，专业版 50 万次/月，专属版 500 万次/月；机器人 Webhook/Stream 用量超量时入站消息会带 `errorCode 20001` 且无 text/content，服务暂停，需升级版本或买增购包。AI 卡片流式更新是调用量大户（一次回答 1 次创建 + M 次流式更新），节流合并直接决定配额消耗。

- accessToken 获取本身有限频，集中缓存（§2）。
- 主动发送对同一用户/同一群的更细粒度限频、sessionWebhook 条数上限、表情/卡片接口的单独限额。实现上对 429/900xx 类错误做退避重试、对发送做本地令牌桶（远低于 40 次/秒）即可覆盖个人/小团队量级；真机压测前不要宣称具体上限。

## 11. 未证实清单（真机验证项汇总）

1. 入站引用字段确切形态（`isReplyMsg`/`repliedMsg` 位置与嵌套）；群里引用文件绕过群文件限制是否成立。
2. 出站原生引用回复字段是否存在。
3. `sampleImageMsg` 的 photoURL 填 media_id 是否渲染；media_id 前导 `@` 在各 msgKey/markdown/卡片中的正确处理；媒体上传当前大小上限与 media_id 有效期；oapi 上传 token 与 v1.0 token 是否通用。
4. sessionWebhook 实际有效时长（只认过期时间戳）、单条长度上限、是否套用 20 条/分钟计数。
5. 主动群聊 @ 字段（`atUserIds`/`atOpendingtalkIds`/`isAtAll`）与正文内嵌要求；@所有人权限。
6. 表情回应可用表情集、单聊可用性、调用量消耗；用户贴表情是否回调。
7. AI 卡片单聊投放模型字段名、流式更新限频、公共模板 ID 现行值；扫码机器人的默认卡片权限。
8. 扫码注册端点的长期可用性与用途限制；扫码机器人默认权限/可见范围。
9. Stream 服务端主动断开的真实周期（12h/30s 均未证实）；长时离线消息是否补推。
10. 现行 OpenAPI 频率限额数值（40 次/秒、1500 次/分是否为现行口径）。

## 12. 来源（公开资料）

官方：
- 消息发送与接收类型（钉钉帮助中心，2026-11-23 更新）：https://help.dingtalk.io/zh/open/development/robot-message-type
- 下载机器人接收消息的文件内容（钉钉 API 文档镜像）：https://dingtalk.apifox.cn/api-140599627
- 企业内部应用机器人单聊场景（钉钉 API 文档镜像）：https://teheggwhh1.apifox.cn/doc-7366387

公开实现/文档：
- dsh-dingtalk（扫码创建机制、OpenClaw 注册流程）：https://plugin.dshx.dev/item/xmanrui/dsh-dingtalk/
- dingtalk-openclaw-connector 引用消息解析发布说明：https://github.com/dingtalk-real-ai/dingtalk-openclaw-connector/blob/HEAD/docs/RELEASE_NOTES_V0.8.9.md
- DingTalk Channel SDK 规格（Stream 线协议、主动发送、媒体矩阵）：https://github.com/dingtalk-real-ai/dingtalk-channel-sdk-java/blob/HEAD/SPEC.md
- 表情回应 API 调研（基于官方 connector）：https://jishuzhan.net/article/2039915931362136065
- Qwen Code 钉钉渠道文档（引用、表情、媒体、isInAtList）：https://qwenlm.github.io/qwen-code-docs/zh/users/features/channels/dingtalk/
- AgentScope 钉钉渠道文档（AI 卡片、权限、多模态）：https://docs.agentscope.io/zh/versions/2.0.13/deploy/channel/dingtalk
- sessionWebhook 机制说明：https://github.com/hootandy321/task-scheduler/blob/HEAD/docs/openclaw-sessionwebhook.md
- 互动卡片回调格式：https://developer.aliyun.com/ask/687973
- API 流控口径（2022）：https://developer.aliyun.com/article/989850
- 自定义机器人 20 条/分钟限流：https://developer.aliyun.com/ask/588489
