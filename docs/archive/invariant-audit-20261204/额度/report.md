# 第二轮业务不变量复核 · 额度、队列与媒体

冻结基线为 `f6582b7d8875027cc52703ded0c30434854ebb51`。按工作清单使用冻结现场副本，其中点歌测试属于清单指定的工作树取证版本。负责清单的 108 个相对路径均已读取并对齐 `coverage.json`。本次共登记 20 项，7 项已证明，6 项实现反例，6 项仅有界通过，1 项未决。反例按公开组件或正常业务入口区分，精确范围见下文。

从冻结现场运行 `python -B ../额度/replay.py`。重放只用合成消息、人工时钟、内存 SQLite、线程屏障、本地合成语音子进程和合成后端。生图计划从已整理状态开始，图片接收替换下载和落盘边界；真实微信、远端、模型、本地图片和声音生成资源均未调用。每次成功运行会生成或更新 `results.tsv`。

## 资料预算与回复计时

### 额01 · 已证明 · 整数分配守恒

**含义与假设。** 每个取材分支获配量至多为申请量，分光 `min(总申请, 总预算)`。输入为长度任意有限且可索引、遍历期间不修改的序列，需求和预算都是任意非负 Python 整数。限于正常完成的计算，分配列表、排序和大整数运算均需要可用内存。调用方提取字节长度或整数条数。

**实现。** [分配循环](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L22)、[调用窗口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/answer_material.py#L247)、[按消息与档案字节分配](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/evidence_tools.py#L117)（另见第 570、692 行）。

**归纳。** 空序列输出空，剩余额 `B`。令当前剩余额 `b`、尚未处理项数 `k≥1`、按非降序下一需求 `r`。分配 `x=min(r,ceil(b/k))`；因为 `0≤ceil(b/k)≤b`，写入满足 `0≤x≤r`，更新保持 `b+Σ已分配=B`。如果每项都有 `x=r`，最终给足需求，且总需求不超过 `B`。如果首次出现 `x<r`，设 `q=ceil(b/k)`，下一余额满足 `b-q≤(k-1)q`。余下需求均至少为 `r>q`，余下每步的均分上取整不超过前一步的上取整，最后 `k=1` 取走全部余额。循环按项数递减终止，写回原索引不改变和。排序和整数地板除没有浮点位数前提，也无需假定最大申请量。排序最坏需 O(n log n) 次比较，分配线性走一遍。单次比较及加减除的成本随整数位数增长，结论没有固定延迟上界。

一次调用没有共享写入；失败或取消未返回部分分配，重试同输入重新从空列表开始，清空和重启没有持久对象。回放枚举长度 0–4、申请集合 `{0,1,2,10**900}`、每组 8 个预算，共 2,728 组。有限样本佐证适用实现，覆盖任意输入的依据是上述归纳。

### 额02 · 已证明 · UTF-8 前缀按最长已账前缀计费

**含义与假设。** 整轮串行共用一个账本。单个 `(来源, 偏移)` 记已返回的最大 UTF-8 字节长 `L`，来源身份需绑定稳定的正文，同偏移的各个输入可以是该正文从同一位置截出的不同长度前缀。文本可编码为 UTF-8。局部额度为非负整数，分账权重满足 `0≤权重≤分母` 且分母为正，嵌套按进入顺序反向退出。稳定身份的作用是保证重读的字节确为旧文字。

**实现。** [窗口与摘录](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L31)、[配窗及剩余权重](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/answer_material.py#L247)、[取材账本与来源键](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/evidence_tools.py#L43)（另见第 126、312、572、625、694 行）。

**归纳。** 初态 `U=0, S=∅`，外部上限 100 来源、16,000 字节。设窗内剩余新增字节 `a=min(窗字节上限-U, 本次字节限制)`，无额外限制时取第一项。新来源无名额时直接返回空；按 `L+a` 切片，解码丢弃末尾半个码点，若结果字节数为 `m`，则 `m≤L+a`。空结果不写；其余替换为 `max(L,m)`，同时只增加 `max(0,m-L)`。所以始终有 `U=Σ L` 且未越窗；读同长度或更短不增，扩读只计差，另一偏移单独计。同来源的未见偏移可增加字节，来源数量保持；新来源非空才加入且入前检查名额。

令进窗时已用字节为 `u`、已见来源数为 `s`。子窗将来源上限设为旧窗与 `s+追加` 取小，字节上限设为 `u+floor((旧窗上限-u)×权重/分母)`；两个上限都落在当前用量与父上限之间，故任意有限的嵌套复用同一归纳。异常、取消及普通退出都在 `finally` 恢复两个上限，已完成摘录保留，因此重试不重复扣同前缀。编码异常在写账之前发生。流程中无清空账本动作；新回复或重启重建空账本。复跑覆盖 2 层嵌套及空读、同偏移扩读、相邻偏移与异常离开。

### 额03 · 实现反例 · 同标识改文会复用旧字节额度

**命题。** 若同来源同偏移的正文允许改变，新文本的可见字节必须重新计账。前提放宽为公开 `excerpt` 允许同键传入不同正文。[摘录实现](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L70)

**最短组件序列。** 空账本 → 读同键文本「甲」，记 3 字节 → 该键请求「乙」，新增额度为 0，仍返回「乙」，已用为 3。原因是代码比较长度，不比较字节内容。回放使用两个十字节前缀并保留另一个偏移，合计 17 字节始终不变。再读或退出子窗口不消除此行为；整轮重建才清账。正式档案键带版本，聊天键带消息编号，更正只使用记录 ID。第二条轨迹走真实 SQLite：在同一取材实例和同一快照锚点下先读取「甲」，通过已核实更正的写入口更新相同事实，再读取「乙」。两个来源消息编号均小于锚点，更新保留更正行 ID，账本一直是 3 字节。这条轨迹打通了真实存储写入口和资料读取入口。普通群消息在取材开始后到达时通常超过快照锚点，本例没有模拟该消息竞序。[更正覆盖写入](https://github.com/Inmata/helper/blob/0bdbef0ef3c3a11f3406e829ae59b4f50368aab6/wxbot_framework/memory/corrections.py#L65) · [取材读取和来源键](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/evidence_tools.py#L285)

### 额04 · 已证明 · 串行搜索冻结计时，退出恢复

**含义与假设。** 同一回复同一时刻最多一个 `searching`，墙钟单调。用实现中的有限浮点运算描述返回值，搜索冻结要求相同输入得出相同值。理想秒数减法只用于解释，系统计时精度由单调时钟和浮点运算决定。[计时与额度](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L120)、[唯一搜索包裹入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/mention_tools.py#L301)、[搜集当前资料](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/answer_material.py#L514)

**归纳。** 初态累计冻结量 `e=0`，起点为空。非搜索输出 `now-e`；进搜索前先检查剩余，失败无写入；成功先记墙钟 `s`，搜索期间恒输出 `s-e`。退出将 `e←e+(now-s)` 并清空 `s`，因此理想运算在退出瞬间仍是 `s-e旧`，以后按非搜索耗时前进。正常、工具失败、超时和取消均经过同一 `finally`。实际 HTTP/工具等待有独立墙钟上限，`_within` 抛出后失效结果无人消费。搜索期间 `remaining(kind="search")` 只忽略阶段截止，仍验回复总截止、关闭和计数。计数初为 0，每个成功申请先自增，已达 2 次则拒绝；失败调用不返还已申请次数。清空由外层快照守卫取消，关闭后不再发放，重启新预算从 0 开始。实测 2 段搜索、1 次异常、2 次申请及第 3 次拒绝，并验新实例。

### 额05 · 实现反例 · 搜索计时器无法重入

放宽额04的串行前提后，期望 `嵌套期间时钟冻结 ∧ 两层退出后恢复`。初态新预算，外层进 → 内层进覆盖私有起点 → 内层退把起点清空 → 外层退尝试减去空值，实测 `TypeError`。异常的内层退出也会先清起点。新预算可恢复单层工作。正常调用点只见 `MentionTools.search` 包裹单次 `_call`，它不递归发起下一次 `search`，当前按组件误用边界登记。[重入状态槽](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L142)

## 慢回复、旧答与清空

### 额06 · 已证明 · 正常入口同键同时至多一项

**适用范围。** 以插件实例独占队列、同一插件主线程串行调用 `queue_if_active→handoff` 为合同。艾特与档案插件各自持实例，键为连接、群、发言者。状态文本实例用一次性 `object()` 键直接交接。允许不同插件同时处理其各自的工作，也允许独立的到期收口与发送流程。[插件分发](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L47)、[艾特分派](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L432)、[档案分派](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/knowledge/__init__.py#L26)、[状态实例](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/status_replies.py#L130)

**归纳。** 初态无键、计数为 0。每个 `following[key]` 对应一份头任务（在就绪队列或在执行）及其等待后继，`总计数=Σ(1+后继数)≤容量`。无键探测到交接之间其他生产者不能新建同键；有键只在锁内追加，不启动第二个头；满队保持原状态。在工作线程 `finally` 中先结束旧头、扣一次，再提升唯一后继，或摘掉键并扣除全部后继；普通结束和异常共用同一路径。关闭标志设置后拒绝交接，未提升后继取消，已就绪头不遍历任务但可创建生成器后关闭，正在遍历的任务仍需终止或配合业务守卫。群清空不直接撤队；旧回复的上下文资格由发送守卫撤销。重复关停只等待线程；重启使用新空队列。进展依赖工作线程调度、首项结束和生成器能退出，队列自身的 `join` 无限时。回放容量 3，1 个同键后继、1 次满队拒绝、1 个异键并行、首项异常、关闭及新空实例。[队列转换](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/slow_replies.py#L10)

### 额07 · 实现反例 · 两个生产者可重复交接同键

初态空队，放宽额06的入口合同。两生产者同键各探测一次，均返回未占用；第一交接启动并阻塞，第二交接用新 `deque` 覆盖同键后启动。两个屏障同时置位，实际活跃数 2；放行后一个线程的收尾删键，另一个触发 `KeyError`。这也解释失败后再试可能缺 worker。重复交接的组件最短序列是两次 `handoff`，复跑保留两次探测还原误用时序。正常插件分发适用额06的单生产者合同。[交接与收尾](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/slow_replies.py#L37)

### 额08 · 已证明 · 严格较旧的确认不覆盖仍在账的较新回复

设键 `K=(连接,群,成员)`，较新回复仍在 `_replied[K]`，且其请求时间严格大于旧请求。初态两张表为空。打开可替代活动轮，不改已答表；关闭只按对象身份删除活动轮；普通确认只处理当前活动轮。在正常同键请求按到达顺序串行、旧轮没有重新 `open` 的前提下，旧确认遇到新活动轮就退出，旧关闭后的确认须 `allow_closed` 才能进，且必经 `previous.request_at>old.received_at` 分支退出。其他群独立。续问读取但不写入，且受深度、前答时间窗约束；确认失败不触发登记，重试同样比较。清空、记录过期被清理、重启均可移去此前提；新实例初态无旧答。回放对同键执行旧开关、新开记关、旧确认及读取，查到新答。[轮次登记和清空](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/turns.py#L200)、[正式到期回调](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L719)

### 额09 · 实现反例 · 同刻时旧确认覆盖较新的请求

初态同键空，按照实际时间戳接口输入两个同刻的请求：旧开后关闭 → 新开并记答后关闭 → 旧轮 `allow_closed` 确认。实测续问看到旧答。违反 `接收顺序 old<new ⇒ 新答登记后旧确认保持新答`，根因只比较时间戳的严格大于；消息默认单调时钟并未约束值唯一，分发序号没有参与比较。必须同时满足旧到期回调在新轮登记后抵达。本次在公开轮次接口构造了这种时序；完整发送回调的确定性竞序未测。清账后也没有比较基准，重启新对象无旧回调身份。[消息时间](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/message.py#L32)、[比较条件](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/turns.py#L233)

### 额10 · 实现反例 · 组件清空不能单独封住迟到确认

初态空，最短序列为开一轮 → 清空该群 → 旧轮 `sent(...,allow_closed=True)`。两张表都已空，允许的关闭分支因此重新登记旧答。回放另加已确认的新轮且先清除它，证明同样可以重建旧答。正常 `/清空` 调用 `reset_context`，增群代数并清轮次；到期回调在发送后正式登记前再次进入 `response_guard`，旧代数已经变化时抛弃。控制台删除聊天记录的门面只调用 `Transcript.clear`，同样增代数，但不直接清轮次字典。正常回调与组件直接调用的结果分别如上，清空与重登旧轮缺失版本绑定属于组件缺陷。新进程不会重用旧回调。[清上下文](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/members.py#L404)、[删记录](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/history.py#L55)、[确认前复核](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/reply_wait.py#L247)

## 主动发言额度与恢复

### 额11 · 已证明 · 定时候选按北京时间计划日和计划时间记账

初态无候选，`count=0, 冷却允许`。范围为由公开调度入口写入的规范固定精度 UTC 时间和带时区的查询时刻。计划时刻 `slot` 决定北京时间半开区间 `[当日0点,次日0点)`；等式为 `count=#{账号和群匹配 ∧ due在区间 ∧ status∈{sent,unknown}}`，冷却为 `无最新候选或 slot-max(due_已占额)≥冷却时长`。最新候选跨日查找；若已存在比输入候选更晚的计划时刻，该旧时刻查询冷却为假。可比较的 UTC 字符串排序给出此最大值。

`schedule` 写 scheduled，不入集合；活动数据写入不改投影；成功转 sent 或未知转 unknown 后加入，幂等地再写同状态不增行数，失败/取消若标记非占额状态则移出。调度器在发送阶段的异常及未确认保守记 unknown，发送前其他异常记 failed；发送实际时间仅写 `sent_at`。清群上下文使快照失效，候选表的持久历史独立。重启只将旧 scheduled 转 missed，不改变占额投影。回放两账号、两群、两个北京时间日期，回执于次日，含冷却等号及历史时刻查询。[持久查询](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/proactive.py#L26)、[调度与结果](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/hourly.py#L191)、[发送后状态](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/hourly.py#L281)

### 额12 · 已证明 · 重启恢复只收起上一运行尚未执行的定时候选

持久投影为候选行的账号、群、运行标识、计划时刻、状态及业务字段。初态新账号无行；任意数据库中，令 `M(s)` 对当前账号且不同运行的 scheduled 行设为 missed，其余行保持。第一次之后已无匹配行，因此同一运行 ID 满足 `M(M(s))=M(s)`；恢复前后的占额集合也相同。新运行重新排各群规划时刻，不补发旧候选。处于 model_called 的历史行保留原状态且不入占额集合；这条与进程崩溃后远端究竟收过请求是两个观测量。失败时事务回滚，下一次新调度器可再尝试；进程内 `_start_run` 先设已启动标志，报错后同实例无再次调度的证明。回放重开 SQLite 序列化快照并连续恢复 2 次，核对 4 个状态、日额度和冷却。[恢复动作](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/proactive.py#L26)、[启动计划](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/hourly.py#L63)

### 额13 · 仅有界通过 · 主动事件和定时分支共用内存占位

目标为同群成功占位数 `≤1`，每次占位最多一次记账，进程重建零计数。初态内存各表为空；`reserve` 同锁检查及置位，另一分支得 busy；`mark_sent` 只把 False 改为 True 并记一次，`release` 移出并在需要时补记，失败、取消以实际结果释放。占位依赖调用方每次成功 `reserve` 后恰好释放一次；直接重复调用 `release(sent=True)` 不属于此合同。调参保留计数，按单调钟滚动窗口淘汰，群友消息在阈值后清连续计数；跨午夜仍按该钟，重启用新实例。清群上下文调用守卫取消，不清内存账本。回放 1 次占位、1 次竞争、确认、释放与重建。动态配置及两线程真实竞争未在本脚本枚举。[内存预算](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/planner.py#L192)、[实例归属](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/members.py#L347)、[事件驱动发送与释放](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/proactive_chat/__init__.py#L381)、[定时发送与释放](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/hourly.py#L264)

## 媒体、语音和点歌

### 额14 · 仅有界通过 · 失效或取消后拦住迟到生图

初态每个成员无活跃任务。目标 `失效早于最终发送守卫 ⇒ 该任务原生提交数=0`。受理为连接、群、成员绑定当前任务，最多 3 个不同成员在职；重复事件有 128 条索引，补充可以替换任务、置旧取消标记。匹配群快照、人格、冷处理、停止与成员当前任务身份才可继续。远端已接单时用任务编号轮询，等待取消或超时后结束，结果晚到只在独立线程结果盒。取到图片后经过守卫，发送门面再次验连接和守卫再提交。提交失败转 delivery_unknown，不重启远端或盲补发。已受理任务在清空、换人格、冷处理或成员任务被换时失效，关闭设置标志并等待 worker，重启新对象的队列为空。重启后的历史图恢复由独立账户数据库与最近图片索引处理。

五条单任务轨迹分别为快照变旧、关闭后迟到、连接撤销、返回失败、正常；每条一次合成远端完成，再取真实门面的提交计数与任务终态，计数为 0、0、0、1、1。已整理要求从测试注入，待确认、修订抢占、多任务队满、真实下载、重复事件缓存耗尽未在这五支轨迹中枚举。返回成品与真正发送间还要等发送锁，守卫判定的位置在这个等待之后。[任务提交与成员身份](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L406)、[替换与回收](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L506)、[远端结果与最终发送](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L725)、[原生发送门面](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L115)

### 额15 · 未决 · 原生提交后的实际送达及跨进程恢复

初态无提交。命题是 `本地收到确认 ⇔ 对端可见` 以及取消后跨进程不会再出现同一远端任务的图或音频。适用动作包括原生提交、回执未确认、网络迟到、重复请求、接收侧切换、关停和重启。公开接口只返回桥接提交结果，失败由上层分类，关闭不保持生图远端队列以供下一实例跟踪；成功的发送记录和照片索引有各自持久载体。没有对端状态观察器的合成样本无法填入等式右侧。因此保留实际送达与跨进程远端状态未决，额14、额17、额18给出本地边界样本。原生头文件按公开下载/发送入口登记，不参考内部地址、挂接和桥接细节。[插件上下文接口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/context.py#L115)、[门面回执](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L14)、[最近图片恢复](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/recent_images.py#L129)

### 额16 · 仅有界通过 · 点歌默认清唱并按当次曲库决定

初态未选歌；规则是 `无伴奏要求 ⇒ 选 vocal_audio`，明确歌曲查不到时才登记想听，一次自然语言选曲和播放使用同一份曲库。回放含一条无参数解析和三条单歌曲交付轨迹，分别覆盖默认清唱、指定伴奏、后端未确认。每条交付各读取一次合成曲库、解码一次、提交一次。代码中正式曲库读取失败不登记；选歌歧义要求确认；音频解码失败尝试随机候选中的下一首或提示；回执未确认返回空，不盲重发。点歌守卫复用连接、上下文和停止条件，重启按当次曲库重新解析，无自动补发。真实音频解码、自然语言选歌、想听清单写入、最近语音的引用优先顺序未纳入本脚本。[解析与模型回退](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/song_request.py#L60)、[同次曲库及播放](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/song_request.py#L194)、[艾特点歌发送守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L658)

### 额17 · 仅有界通过 · 迟到语音不串到下一句，关闭后不再创建 worker

初态无未收响应，管道一问一答且串行锁保护合成。目标为 `送出的音频只属于该句 ∧ 关闭后不新建音色进程`。开始写句时设合成截止；本轮回复先到期保留尚未取得的响应槽。下一请求先丢弃旧槽的响应才写新句；若旧进程合成超时或退出，本次报错，后续可重启音色。发送前用业务守卫复验，清群或切换连接时旧音频不得进入后端；插件关闭先置停止并关闭音色，再等慢回复，重启创建新缓存。复用冻结语音测试三条轨迹：首句超时后只发第二句、进程失败后重试（两类错误）、关闭取消预热且不重建。用合成管道，不连接语音模型和微信；未穷举输入语种、多段拆分、语音条接收与重复回执。[管道状态](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/voice_local.py#L68)、[语音交付](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/voice_reply.py#L220)、[现有离线样本](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/tests/test_voice_reply.py#L248)

### 额18 · 仅有界通过 · 图片接收的候选重试与失效丢弃

初态受理队列为空；目标为 `若下载返回前停止或连接失效，则无 ready 事件及 commit 调用`。入队先校验和清理原始 XML，写公开元数据。处理可先试高质量，再按元数据允许退回标准图，明确跳过不试下一地址。入队满、解析失败或尝试耗尽发安全失败事件；停止做有界等待、排空队列，阻塞下载可迟到，返回后复核。新的连接创建接收器并清实时最近索引，明确引用可经持久记录恢复。复跑 3 条单事件轨迹，每条最多 2 次下载，以真实解析与工作线程检查重试、断开及零等待关闭；下载和文件提交用替身。单独的 `_deliver` 检查到回调有交接间隔，生产原生接收器的活动判定还会核对桥接所有权及账号，投递回调再查停止标志，跨层任意并发未作无界证明。数据库归属由后续接收入口处理。[入队及收尾](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/image_receiver.py#L93)、[下载及公布](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/image_receiver.py#L139)、[原生回调和索引关闭边界](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/native/text_service.py#L135)

### 额19 · 仅有界通过 · 内置表情目录与媒体发送边界

初态只取磁盘静态目录，规则为 `目录[名称]=枚举到的对应常规图像文件`，命令指定名或抽样走同一图像发送接口。回放读取冻结目录 15 个名，核对来源文件实际存在。未知名称走帮助，主动选择受共同额度和发送守卫约束，取消或失败不新添文件，重启按同目录重建。未枚举发送前文件移除、重名多后缀或主动重复素材判定。第三方表情接收经独立下载适配，使用额18的下载等待和会话规则。[共享目录](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/_shared/stickers.py#L7)、[命令分支](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/stickers/__init__.py#L8)、[事件驱动候选](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/proactive_chat/__init__.py#L355)

### 额20 · 实现反例 · 等待发送锁跨过生图期限后仍可提交

初态一笔有效生图请求，连接、群快照和任务身份保持有效。候选条件为整个任务期限覆盖最终提交，公式为 `t提交≥deadline ⇒ 不进入原生提交`。已整理的任务在期限内得到合成成品 → 另一个发送工作持有共用发送锁 → 等待期间人工单调钟推进到期限后 → 释放锁。实际经发送门面提交一笔，任务状态为 complete。只改写时钟来源并在发送锁制造可控等待，未更改有效身份或发送守卫。

根因是取远端结果之前才计算任务剩余时间，最后调用的守卫核对连接、上下文、停止、冷处理和替换，未重查任务截止。项目设计文档明确覆盖排队、查询和图片落盘到期限范围，截止是否也应覆盖最终发送等待需要产品确认。失效或关停仍可拦截提交，单独的期限流逝复现该反例。重新请求会创建新期限，重启不恢复旧任务。[图像任务守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L419) · [期限、取成品与发送](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L725) · [共用发送锁](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L115) · [时间预算设计](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/docs/生图功能调研与设计.md#L97)

## 缺陷清单及跨模块结论

| 编号 | 涉及交界 | 继续查证的条件 |
| --- | --- | --- |
| 额03 | 资料 ID → 预算身份 | 已复现同锚点两次取材之间旧 ID 原地改写，复用旧额度 |
| 额05 | 工具调用 → 回复时钟 | 现行搜索为串行，组件重入目前无业务入口 |
| 额07 | 插件主线程 → 慢队列 | 当前两种正式生产者串行；重复交接的组件状态会损坏 |
| 额09 | 消息单调时钟 → 回调登记 | 无时间唯一约束；完整超时回调和新请求的确定性排序仍待复跑 |
| 额10 | 清空快照 → 轮次缓存 | 当前到期回调复核快照；控制台删记录和群内清上下文调用链不同 |
| 额15 | 生成、桥接提交与真实送达 | 需要可观测的独立送达回执和明确的可恢复任务协议 |
| 额20 | 生图期限 → 发送锁与守卫 | 已复现排队至期限后仍提交；确认最终提交与任务期限的产品边界 |

另核对了 12 处提供方与使用方交界：取材需求与分配、资料键与摘录、搜索与时钟、插件分发与慢队列、到期收口与轮次、成员清空与快照、定时调度与 SQLite、两类主动发言与共用占位、生成服务与生图任务、发送门面与桥接、媒体接收与最近索引、点歌及合成语音与语音条提交。配置和评测文件仅列其适用角色，图片按完整字节和 PNG 容器读入，素材实际目录由回放验证。未对 108 个文件的全部组合路径做全状态证明。
