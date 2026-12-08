# 回复验收回放

从包含本工具的工作树运行命令。准备两版代码的工作树、冻结用例文件和本机模型网关配置。原消息和快照留在本机 `.runtime`，统计报告只写案例编号和测量值。

## 冻结用例

把 `$robot` 设为机器人工作树的绝对路径。`--date` 选择受理日志日期。追加 `--history-id` 和原消息编号可指定固定故障，每条追加一次。已有的冻结文件可直接重复使用。

```powershell
python -B -X utf8 -m tools.acceptance.corpus `
  --db (Join-Path $robot .runtime/member_data.sqlite3) --log (Join-Path $robot logs/bot.log) `
  --date (Get-Date -Format yyyy-MM-dd) --count 50 --seed 0 `
  --out .runtime/reply-acceptance-cases.json
```

## 比较两版

把 `$baseline`、`$candidate` 设为两版工作树的绝对路径。把 `$manifest` 设为冻结用例文件，把 `$gatewayConfig` 设为现用 `llm_config.json`。`$out` 指向 `.runtime` 下一个新的目录。

```powershell
python -B -X utf8 -m tools.acceptance.run `
  --baseline $baseline --candidate $candidate --manifest $manifest --out $out `
  --cohort sample --batch-size 3 --gateway-config $gatewayConfig --codex-fast --local-voice
```

- `--codex-fast` 直连 `codex/gpt-6.2-sol`，使用 low 推理和 priority 服务档。换模型时使用 `--fixed-model`，可加 `--reasoning-effort` 和 `--service-tier`。
- 以批次边界切分用例，前半先跑基线，后半先跑候选。少于两批时按基线、候选的顺序运行。`sample` 和 `history` 各自运行并出表。
- 使用 `--recorded-response` 可做无网关调用的回放诊断。使用 `--song-catalog` 指向现有点歌曲库，可验证历史点歌的实际歌曲音频路径。
- `--local-voice` 在两版工作树分别使用本机星瞳资源，并把语音合成纳入请求耗时。
- 网关明细按响应编号关联。实际路线核验失败时，命令返回退出码 2，并保留逐条记录供排查。未返回的缓存或费用字段显示为未知。

## 看结果

`report/paired.tsv` 逐条列出入站、首条和最后一条发送确认、进度提示以及缺项。`report/report.json` 还包含排队、模型、语音处理、发送等分段、代码版本、实际路由、Token 用量和费用来源。未得到答复的案例保留在表里。两版都有发送确认的样本另算配对统计。

回放的起点是测试入口，终点是隔离收件端的发送确认。上线验收按仓库规定的微信与后台证据执行。读取已有后台确认日志时可用 `tools.acceptance.backend` 转成同格式事件。

```powershell
python -B -X utf8 -m unittest discover -s tests -p 'test_acceptance_*.py'
```

## 同一人连续三问

三条虚构艾特进入同一个隔离机器人实例。每轮走普通艾特和写回复流程，隔离收件端收到实质答复后才发下一问。状态提示、模型候选和逐段交付各有事件记录。原始请求和回复留在 `replay/events.jsonl`，按 `case_id`、`write_attempt` 和 `delivery_id` 对照 `result.json`。出现缺段、失败或无法关联时，对应轮次不通过。

加 `--playful` 可先通过群人格命令切到俏皮损友。离线运行加 `--echo-first` 可检查微信回显先入库。结果中的 `same_scope_as_previous`、`exact_append` 和 `system_sha256` 分别核对会话范围、原请求与原答的拼接、系统正文。HTTP 会话证据仅记录 `X-Magpie-Session` 和 `X-Magpie-Conversation`。

```powershell
python -B -X utf8 -m tools.acceptance.series --out .runtime/mention-series-offline
python -B -X utf8 -m tools.acceptance.series --out .runtime/mention-series-hydrogen --gateway-config $gatewayConfig --fixed-model agy-tui/gemini-4-hydrogen --reasoning-effort low
```

离线首条答复由本机 HTTP 替身现场生成，第二、三轮写回复请求必须包含本次生成的名字。真实入口只使用工具内置的虚构群和问题。真实网关的账号、会话续接及用量以独立网关证据核对。

### 旧版前缀及冻结语料验收

在基线 `add19add9afa841d57fab7d4ca4ce6063f1b3d13` 直接运行原始前缀检查，重复输入、固定规则改写、问题变化、时钟变化、换群隔离 5 项通过。更换提问人、群风格变化和滚动历史 3 项失败，验收套件将它们登记为已知失败。落实公共开头后移除这三项的 `expectedFailure`。

```powershell
python -B -m unittest discover -s tests -p 'test_acceptance*.py' -v
```

原有冻结清单在本机 `D:/git-repo/helper/.runtime/reply-acceptance-20261205/manifest.json`，SHA-256 为 `ed4272be90d5a095eec00b30e8429fa1b87d33f1333bca6d1b3a332adc89f9b8`。该清单的 50 条抽样和 8 条历史使用录制正文离线重放，原文、生成的子清单和日志都留在本机 `.runtime`。两类用例在配对表中各自标记。

```powershell
$manifest = 'D:/git-repo/helper/.runtime/reply-acceptance-20261205/manifest.json'
python -B -X utf8 -m tools.acceptance.run --baseline . --candidate . --manifest $manifest --out .runtime/mention-history-offline --cohort sample --cohort history --recorded-response
```
