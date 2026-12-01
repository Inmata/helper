---
title: 文本发送
code:
  - wxbot_framework/messaging/delivery.py
  - wxbot_framework/messaging/text_receipts.py
related:
  - wxbot_framework/messaging/pacing.py
  - tests/test_text_pacing.py
  - tests/test_text_routing.py
  - tests/test_framework.py
---

# 文本发送

## 职责

插件与后台任务唯一的发送入口：序列化发送、连接切换保护、发送节奏与取消。
发送内容的生成不在本规范内。

## 必须成立的规则

| 编号 | 规则 | 失败行为 |
|---|---|---|
| 1 | 发送前校验正文：UTF-8 编码后 1–1023 字节，且不含 NUL。 | — |
| 2 | 发送前检查连接与上下文：`expected_session` 与当前后端会话不一致时拒绝，报“消息所属的微信连接已结束”，不发出旧会话回复。 | 未连接或连接已切换：抛 `RuntimeError`，调用方据此放弃该条回复。 |
| 3 | `delivery_guard` 在发送前再次判定；判定失败时取消本次发送（清空、跨天、人工资料修订与连接切换都会让旧回复失效）。 | — |
| 4 | 等待（发送节奏）不占连接锁：状态查询、断线清理与退出可以及时进行。 | — |
| 5 | 发送锁覆盖等待与原生发送，多个插件不会同时等待后集中发送。 | — |
| 6 | 需要真实艾特而当前后端不支持时，抛 `CapabilityError`。微信文字入口明确返回忙碌、尚未接单时，重新检查连接和发送守卫，再试一次。 | 再次忙碌记为 `not_submitted`。结果未知时等待回执。 |
| 7 | 文字、语音和图片的原生调用返回后，在当前发送守卫内登记请求锚点、群上下文版本、回复版本和提交结果。已确认正文和图片来源同事务入库。 | 返回未确认时登记状态，不把候选正文写成机器人原话。登记失败写日志，保留原生调用返回值。 |

## 文字回执

本次文字请求的独立报告确认完成，或本连接收到同一群、相同完整正文和相同艾特成员的唯一自身回显时，在两分钟内把原回执更新为 `submitted`，登记一次原文。清空群记录后拒绝恢复旧正文。同文、同收件人的多笔提交须靠各自的报告区分。

## 群图片发送

- 桥接导出 `WxSendImage` 时，后端声明 `group.image.send`。插件经 `ctx.reply_image(message, path)` 回复本地图片，复用发送锁、消息所属连接与发送守卫，不走文本节奏。
- `/表情` 在群内发送随机内置图片；`/表情 吃瓜` 可指定图片。内置表情通过普通图片消息发送。

## 语音条发送

- 通用桥接导出 `WxSendVoice` 时，后端声明 `voice.send`。本地控制台使用 `send-voice 会话ID "音频路径"`；插件可经 `ctx.reply_voice(message, path)` 回复。两者复用现有发送锁及连接校验，不走文本节奏。
- 本地单声道 16 位 PCM WAV 在内存中转成微信 SILK，也可直接发送支持的 SILK 文件。最多 60 秒、输入最多 20 MiB，发送为可播放的原生语音条（类型 34）。发送结果表示微信接受提交。
- `ctx.reply_voice` 也接受内存中的音频；提供语音正文时，只在发送成功后将其记为机器人发言。发送回执提供客户端编号；首次收到同群引用时用它对上原文并绑定微信服务器编号。

## 验收

- `tests/test_text_pacing.py`：按长度随机等待与关闭等待。
- `tests/test_answer_material.py`：真实发送与清空的顺序、未确认结果、截止收口原话进入续问。
- `tests/test_text_routing.py`、`tests/test_framework.py`：会话校验、旧会话拒绝、
  取消与发送 guard。
