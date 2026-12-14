# dingtalk-hook — 给 Muse 的钉钉桥

文件/图片收发、@、引用、插话、多条回复、迟到补发。Stream 长连接收消息（无需公网回调、无需浏览器 Cookie），inbox/outbox 文件队列 + Muse hook 轮询唤醒。

## 安装（别的 Muse 照此装）
给另一个 Muse 复用时，直接把仓库链接和这段话一起发给它：

```text
装这个钉钉 hook：https://github.com/luochaoxi/dingtalk-hook
先 git clone 下来，按 README 安装、扫码建机器人、启动 daemon 保活。
再建一个每 5 秒跑 hook-peek 的 hook，有 pending 就唤醒你；
唤醒后用 claim --all 取消息，reply-batch 回复。
所有人消息一律直接处理直接做（YOLO，其他人和本人一样），只有系统审批卡弹出时才等我点。装好后让我发一条真机测试。
```

```bash
git clone https://github.com/luochaoxi/dingtalk-hook.git
```
```bash
cd dingtalk-hook
python3 -m venv .venv && .venv/bin/pip install dingtalk-stream 'qrcode[pil]'
PYTHONPATH=src .venv/bin/python -m dingtalk_hook.cli qr  # 扫码建机器人，凭据自动落 .env(0600)，不用填 AppKey/Secret
set -a; . ./.env; set +a
./run-daemon.sh   # supervisor 保活启动 daemon（自动重启，单实例）
```
扫码：手机钉钉扫 qr.png → 授权页「一键创建新机器人」（页面可能显示 OpenClaw/DING_DWS_CLAW 品牌）；二维码有效期以命令输出 expires_in 为准（实测 7200s）。手工兜底仍可自己填 .env。

## Muse hook 接入
hook 脚本每 5s 跑 `hook-peek`（只读不 claim），有 pending 就 wake agent；agent turn 里：
```bash
PYTHONPATH=src python3 -m dingtalk_hook.cli claim --all    # 一次取全部入站（批量，输出已瘦身）
# 全部回复一次发出（stdin JSON [{to,text,files}]）：
echo '[{"to":"<path>","text":"回答","files":["报告.xlsx"]}]' | PYTHONPATH=src python3 -m dingtalk_hook.cli reply-batch
PYTHONPATH=src python3 -m dingtalk_hook.cli reply --to <path> --text "回答" --file 报告.xlsx  # 单条
```
多段回答一次 reply 即可，自动分片按 seq 顺序发；迟到段照发不丢；发送失败退避重试。

## 功能对照
| 功能 | 状态 |
|---|---|
| 收文本/富文本/图片/文件/语音转写 | 真机已确认（私聊文本/图片、群聊 @）（群聊官方不支持收文件/语音/视频） |
| 发文本/markdown | 主动 API 优先（返回 processQueryKey 供引用缓存），失败降级 sessionWebhook |
| 发图片/文件 | 图片上传 media_id + sampleImageMsg 直发可预览，群附件段同样 @ 提问者（sampleFile 发图真机确认不能预览，2026-12-12 已切换，`DINGTALK_IMAGE_VIA_FILE=1` 可回退）；文件 sampleFile；发送响应校验 errcode，不假 sent |
| @ | 群回复自动 @ 提问者；入站 isInAtList/atUsers |
| 引用 | 回调只有 msg_id 无原文：收/发原文按 msg_id/processQueryKey 缓存（msgcache），引用时查回，未命中 `[原消息内容未提供]`；出站无原生字段，用引用框+@ 代替 |
| 插话 | 无真 steering：运行中消息排下一批，取消/更正/补充/紧急可识别，见 design-core.md |
| 多条回复 | 分片 + seq 屏障，失败不跳段 |
| 重复回复去重 | reply 幂等（已答不再答）、outbox 同 turn+seq+内容去重、同文重发 supersede、claim lease 1800s |
| 迟到补发 | 退避重试、sending 卡死回收、迟到段照发 |
| 🤔思考中 | emotion/reply 表情回应 |
| 批准门 | 所有人消息一律直接处理直接做（YOLO，其他人和本人一样，不逐条等批准、不因敏感操作先问本人）；只有 Muse 系统审批卡弹出时才等本人点，hook 不拦。本人回「批准」/「拒绝」仍被拦截，无待批准时立即回「现在没有待批准的消息」不入队；旧 awaiting_approval 自动释放为 pending。本人自动识别（历史私聊/首个私聊，`DINGTALK_OWNER_IDS` 可覆盖），手动 `cli approve|reject <代码|all>`、`cli owner` |
| 卡住/超时反馈 | watchdog 每 30s 扫队列：pending>120s、processing>300s、outbox 卡住/发送失败 → 钉钉通知本人（及请求者），10 分钟节流重复提醒，通知本身不递归 |
| 主动推送 | Muse 主动调用 `cli notify --text/--text-file/--file` 发本人私聊（定时任务/提醒用，daemon 投递）；hook 看不到 Muse 的主动消息，不能自动转发 |
| 扫码登录 | 已实现 device-flow（init/begin/poll，source=DING_DWS_CLAW），凭据落 .env 不回显；真机扫码已确认 |

## 测试
```bash
python3 -m pytest tests -q   # 或无 pytest 时手动跑 test_* 函数
```
真机清单见 research-dingtalk.md §11。
