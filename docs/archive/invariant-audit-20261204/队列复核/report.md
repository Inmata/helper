# 队列、取消和消息接力复核

同刻旧草稿覆盖、新任务完成后旧重试遗留占位、插件关停窗口放行旧图片，都有离线生产调用证据。搜索重入和慢队列双生产者仍有组件反例，正式调用限制排除了各自的构造。当前轮未修改现场源码。

## 复跑与范围

在当前「现场」目录执行 `python -B ../队列复核/replay.py`。脚本成功后生成同目录 `results.tsv`。从任意目录也可用绝对脚本路径执行。脚本使用现场 Python 源码、真实线程、真实 ServiceFacade、PluginContext、真实内存 SQLite，复用首批额度脚本中的纯函数及离线轨迹。模型选择、图像和音频生成、发送后端均为合成输入；等待通常以事件控制，五秒仅用于检出测试卡住。没有启动应用、真实机器人、微信、外部服务或原生桥接。复跑中的媒体成功、失败和回执未知均指本地接口结果。

行号依据[验收报告](../主控验收报告.md#复跑)所列的冻结源码。表中的「步」指使结论成立的业务状态变化，不计线程握手与清理夹具。「最短」限于该行命题与起始状态。报告中的归纳涉及任意**有限**转换前缀，结论不依赖重放次数，也不主张线程一定退出。依据包括 [首批额度](../额度/report.md)、[首批交付](../交付/report.md)、[首批学习](../学习/report.md) 和 [复跑脚本](replay.py)。

## 取材时钟和慢回复队列

| 编号 | 初态、正式调用和最短序列 | 处置 |
| --- | --- | --- |
| 队复01 | 固定锚点 3，同一工具箱先用限额 1 读更正，再将锚前更正 2 写入原编号，第三步换限额 2 重新读取。三次工具请求含一次完全同参命中，回传依次见「甲、甲、乙」，两个不同正文合计只记 3 字节。若更正消息编号达到锚点，旧锚点将直接筛掉更新后的行。 | **额03 保留为有条件可达。** 不同成员的工作可交叠，锚前更正消息可能晚完成写库。同成员正式队列串行，同参查询由当次工具循环缓存。合并额02 的前缀命题时加「同源同偏移对应同一内容版本」。学09 的版本独立仍适用于各自有独立编号的更正，不能代替这里的同编号原地更新。 |
| 队复02 | 预算初始暂停标记为空。正式搜索在调用线程进入暂停，子线程只调用搜索客户端，退出统一清标记。成功、搜索异常和停止都从同一退出分支恢复；额度已耗尽或已关闭的新调用入口拒绝。组件重入最短为外进、内进、内退、外退，最后一步对空标记做减法。 | **额05 降为组件反例，合并额04 的串行命题。** 补话预判用新的临时预算并恢复外层，找不到对子线程再次调用同预算搜索的正式入口。实测搜索停止后父调用释放暂停，另一工具可运行，原子线程仍未退出。带时限的 `_within` 同样允许父调用先退，故「无后台工具重叠」不成立。 |
| 队复03 | 同一正式插件记录只有一条主回调线程；两个控制命令与普通回复在同一入口探测并交接。同键已存在就追加，空键只由主回调建立，工作线程只消费、转移或删除。实测首任务运行、第二个入尾、首任务抛错、第二个开始，共四个转换。首批对照是两次空探测再两次交接，导致两个工作者同键运行。 | **额07 降为组件反例，合并额06 和插件-01。** 对任意队长，初始空键无工作，成功交接建立唯一在途项，追加不另发工作，收尾一进一出或删键。满队拒绝不建项，停机已排队的生成器可关闭，已有工作退出后清尾，新实例从空队起步。后台超时草稿、独立应声、直达生图命令和脱离等待的工具线程有各自路径，此串行命题的对象是同键慢队列正文。 |

证据位置：[更正版本和锚点](https://github.com/Inmata/helper/blob/0bdbef0ef3c3a11f3406e829ae59b4f50368aab6/wxbot_framework/memory/corrections.py#L53)、[更正片段和字节键](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/evidence_tools.py#L301)、[字节账](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/reply_budget.py#L70)、[工具缓存](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/tool_loop.py#L17)、[更正正式写入口](https://github.com/Inmata/helper/blob/0bdbef0ef3c3a11f3406e829ae59b4f50368aab6/wxbot_framework/conversation/correction_capture.py#L216)、[工作线程交接](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/slow_replies.py#L25)、[分发单线程](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L47)、[艾特入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L394)、[工具超时与搜索](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/mention_tools.py#L231)、[补话动作预算](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/reply_actions.py#L113)。

## 到期、回执和补话

| 编号 | 结论和可复跑边界 |
| --- | --- |
| 队复04 | **额09 保留，收窄为同时间戳下的生产路径反例。** 初态旧轮已开且草稿可发。最短越界顺序为旧草稿通过门面并返回真值、旧轮退出、新轮成功登记并退出、旧草稿回调登记。实测在旧门面返回后用事件暂停，再用同一门面提交新答，随后放行旧回调。旧回调遇到活跃新轮会退出，已有严格较新登记也会退出，同刻时却会覆盖。消息默认取单调钟，接收序号独立，代码允许时间戳相等。等值为合成时钟输入，现场时钟与接收器是否实际出现碰撞、频率多少留待实测。额08 的结论保留「严格较新且记录仍存在」。 |
| 队复05 | **额10 降级并拆分合法入口。** 群内清空先在数据库锁下换代和设水位，再清旧轮缓存。到期回调登记也在同一锁下重新验代。归纳一看清空先完成，旧回调拒绝；二看旧回调先完成，随后清空移除缓存。未发送、发送失败和清空后补发也没有旧缓存写入口。控制台物理删除只删原文并换代，已有内存续答仍可读，旧快照后续登记依然拒绝。复跑分别观察群内重置、物理删除和进程内停止。新进程装配新轮次对象，空缓存起步。 |
| 队复06 | **并入交付-03，接续交付-01/04。** 未确认的草稿回执是假值，立即分支不触发 `draft.on_sent`；真实 `PendingText.confirm()` 只走数据库回调。未确认行按条件最多改写一次，回执存在时检查原代次与原来源水位。首回调先于清空和清空后回调分别按该顺序处理。复跑三条待确认轨迹，每条确认两次，覆盖原代次、重置、物理删除。假值后端、错配回显、外部迟确认可以影响本地回执分类，不能从这条回调进入轮次缓存。交付-01 容量截断和交付-04 回显归因沿用，各自仍适用。 |
| 队复12 | **正文草稿与接力。** 单轮有稿，真实入库捕获一条同人的补话，到期检查拒收旧稿。正式合并逻辑更新目标消息并把接力事件同时标记为已合并、已认领，消费游标只向前；随后独立分发这一事件从已合并分支退出。实测一轮一补话。失败、关闭、换代会让旧预算或旧快照拒绝；下一轮仍可重新认领。这里有 128 条环形窗口，同一键过滤以连接、群、发言者为域，控制消息不进补话，变更受意图判断。全进程恰好一次不成立为此数据结构的保证。并入接收-01/02/03 的接收链，保留接收-04 尚未核完的跨插件命令。 |
| 队复13 | **显式补发。** 同一个保存对象在等待锁内将 `used` 从假变真，首段已确认就跳过，此后仍逐段验保存对象、快照、修订与有效期。四种条件各尝试两次，最多两段。原回执仍未知且群友明确要求补发时，允许再提交首段。显示已开始补发后失败不恢复同一个保存对象的资格；换对象为新的业务操作。清空使守卫拒绝，较新问题移除旧对象，关闭清空保存表，重启空表。 |

到期通知线程先摘走预算再自己发送，慢回复线程可观察预算已闭而退出。这解释了队复04 的线程重叠。它是**返回真值之后的到期草稿登记**，普通 PendingText 的迟到回执适用队复06。九条到期轨迹为同刻、严格较新、新轮活跃、群内清空、物理删除、未确认、群内清空后迟确认、物理删除后迟确认、停止。每条至多两轮、两次本地文本提交及两次迟确认。发送后没有新的登记，旧回调填回空缓存是到期草稿的一项合法行为，前提是原快照仍有效、没有其他活跃轮、没有一条时间严格更新的缓存。

预发有三个不同入口。正文草稿由 `finish` 在等待锁下单次取走；已发送或发送中退出，已经尝试的未确认正文不再自动发同一份草稿。预算修订和未审补话在发送门面内复核。取材应声由 `_reply_once` 的局部布尔变量限制为每次执行至多安排一次，同一轮重规划重入会创建新变量，旧任务通过 `done_event` 与预算状态拦截。生图受理应声按任务的 in-flight、已确认标志与待确认回执判断，任务替换使其身份守卫过期；真实待确认窗口仍允许后续重报条件，不能把「未确认」算作已确认。三处限定的对象各不相同，前两类应声分支依据源码核对，本轮对正文预发、补发和接力提供重放。

证据位置：[草稿摘取与到期发送](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/reply_wait.py#L160)、[轮次覆盖条件](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/turns.py#L233)、[时间戳来源](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/message.py#L31)、[清空指令](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/controls.py#L8)、[物理删除](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/history.py#L55)、[原文守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/history.py#L163)、[群内重置](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/members.py#L404)、[迟回执登记](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/context.py#L157)、[补话合并](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L347)、[正文复核](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L696)、[取材应声](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L802)、[生图应声](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L108)。

## 主动发言和定时任务

**队复10，额13 提升为占位和记账的无界归纳。** 以一个 MemberStore、其中一个群为证明单位，初态无占位。事件插件装配时取该成员库的预算，定时任务也取同一实例。成功占位用预算锁写入未记账状态。第二个生产者在同一锁发现已占位便拒绝，其他群用独立键。首段正常返回后在数据库守卫内把占位改为已记账并追加一次；随后分段重复调用不追加。发送守卫拒绝或发送抛错时不执行正常返回后的记账，调用方仍在 `finally` 释放；已经记账的部分保留。返回假值也会走守卫退出代码，保守地占一笔。允许用出口成功标志给尚未记账的占位补记一笔。取消、插话、重试、清空以及旧会话拒发均走这些转换，群友消息只重置连续次数，配置更新也不会交出当前占位。每一步保持「同群至多一个占位者、每个占位最多记一次」。新进程建立新 MemberStore 才从空内存账开始，插件重载共用仍存活的账本。定时持久额度及重启恢复沿用额11、额12。

十二次有界占位另外覆盖四种首段记账与释放标志组合，各重复三次，每次有一个并发竞争者。两条生产路径各自套同类会话、快照、人格与插话守卫。事件路径另查事件版本及最新消息，定时路径另有候选状态和定时额度。插话检查是在首段后启用，读不到水位或原话时放行是实现选择。证明只覆盖已成功取得占位且进入生产发送区的调用序列；直接调用预算的公开 `record` 或替其他调用者无配对地 `release` 属于组件接口误用。

证据位置：[成员库预算](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/members.py#L347)、[事件插件绑定](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/proactive_chat/__init__.py#L102)、[事件守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/proactive_chat/__init__.py#L237)、[事件占位释放](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/proactive_chat/__init__.py#L380)、[定时占位与守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/memory/hourly.py#L264)、[预算全部转换](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/planner.py#L219)、[插话检查](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/utterance.py#L169)。

## 生图任务的占位、替换和关闭

**队复07，额14 的替换子命题升级为无界归纳。** 定义进入本地图片发送为 **门面已经持有发送锁和连接锁，任务守卫到达 `yield`**。初态无任务，业务请求按成员键建立当前对象和占位；每次替换在任务锁内验证来源对象、把旧对象标取消、发布新对象。待入队、执行中、等远端结果、等待发送锁、异常收尾、同任务续查不会把曾被替换或淘汰的旧对象重新写回 `_jobs`。任务从字典淘汰也没有恢复旧身份的写分支。老任务可在生成线程继续返回成品，最终守卫在同一任务锁下查身份并持锁跨本地提交。若替换先过锁，旧成品无法到达守卫放行点；若旧提交先取得守卫，替换在提交之后生效。旧收尾仅在对象仍为当前任务时释放成员，避免误交出替换者的占位。任意重复的上述转换保持这一性质。清空换代与人格换代分别由数据库守卫保护，连接取消与换会话由门面保护；新实例无旧对象。

该结论还涵盖队复14 中的过时续查。即使过时对象重新排队，身份校验也会拒绝。复跑七条生产图像路径，含正式 `/生图` 补条件替换、群内重置、换连接、已关闭、关停窗口、生成失败及进入门面后回执未知。首批另有确认成功和等待截止的轨迹。单独续查轨迹包含一次发起、两次同一编号查询、一次媒体后端尝试；提交未确认后再次问重试不会再入队。

**队复08，额14 的关停子命题出现反例。** 从图片已生成且连接可用开始，最短序列为守卫通过停止检查并停在任务锁之前、关闭线程设置停止标记并在任务锁内将任务设为取消、守卫拿到锁查到同一对象并放行。重放用冷处理判断边界定位这一点，关闭前后任务都保留同一对象，后端实际收到一笔合成提交。实现只在取任务锁之前看插件停止，并在锁内只验对象身份，没有再次检查停止或任务的 cancelled 事件。关停顺序有以下例外：

- 整个应用常规退出先在 ServiceFacade 作连接取消，再卸载插件。连接取消在同一连接锁提交后，新的旧会话媒体守卫无法进入。若图片门面已经先持有连接锁，退出线程须等待该次门面返回才可完成取消。
- 插件单独关闭中，停止事件先置、任务锁后取。守卫已过停止检查但未取任务锁时，存在上述放行窗口。已取得任务锁并在后端调用中的提交先于锁下的任务取消完成。正常热重载遇到忙碌插件会拒绝，故此处不宣称普通热重载可以强行触发。
- 完整 `ImageReply.close()` 返回前会等待当前图片工人结束。已经走出的远端辅助线程仍可能晚返回，图片工人退出与该外部任务的取消需要各自判断。截止时间本身不等同于关闭。

**队复09，合并额20。** 从成品就绪且当前快照仍有效开始，守卫前等发送锁、时钟跨过任务截止、取得发送锁并提交，三个转换便出现超时后本地提交。六条首批快照、关闭、连接、失败、成功及跨截止重放通过，后两类运行在真实 ServiceFacade 与合成后端之间。额15 仍仅保留已进入本地后端之后的外部送达问题。

**队复14，新增独立占位反例。** 初态原任务有远端编号、已超时且释放成员。旧任务进度重试保存原对象并进入判定，正式 `/生图` 命令在另一个生产入口发布新对象、工人完成新任务并释放成员，旧判定返回后看到成员空闲并给旧对象再占位，旧对象随后在真正守卫前被判失效。旧对象的 `_finish` 只在自身仍是当前对象时才清占位，于是成员留下忙碌标记。最短业务序列为「旧判定挂起 → 新任务发布并结束 → 旧判定复排 → 旧对象拒绝并收尾」。实际复跑仅新对象到达一次合成本地后端。正式慢回复中的 `status` 可与插件主回调的 `/生图` 命令并发，这与队复03 的**慢队列交接**单生产者约束相容。如果新任务仍忙，旧重试会被现有成员占位挡住。新实例从空表恢复。管理员清聊天不会直接替这个图片对象释放成员。

证据位置：[进度重试](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L164)、[图片关闭](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L226)、[图片发送守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L419)、[任务发布与替换](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L511)、[收尾与异常](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L593)、[媒体最终调用](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L726)、[艾特命令入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L394)、[状态入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L605)、[门面锁](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L115)、[应用关闭](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/bootstrap.py#L81)、[热重载停止条件](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L85)。

## 语音、点歌与外部假设

**队复11，补充额16、额17，并保留原结论。** 正文转语音有普通正文的认领、预算与修订守卫，自动语音按群冷却、固定语音按成员有发送间隔。合成失败允许把未提交的剩余文字改发，已尝试但未知则停止。点歌可因片段制备异常尝试下一个候选，进入一次语音提交后立即根据结果返回，不自动送下一段。手动语音检查权限、冷处理、人格和群暂停；手动语音守卫只查人格与手动限制，清空聊天代次不是该命令现有的取消范围。点歌检查聊天快照与人格，二者也共用门面连接守卫。

重复收到**同一控制事件**时，接收层可以只落库一行仍分发两次，手动点歌的认领标记未作为去重消费，`/语音` 也未进入正文 `_claim`。从空态最短是同一事件两次进入接收，一次媒体后端返回假值后仍可由第二次分发再触发。两种命令各运行这两步，使用真实入口、慢队列和语音门面，均观察到一条输入原文和两次提交尝试。区别在于「一次消费内不盲补」通过，「同一控制事件重复分发只提交一次」存在入口反例。上游是否会把同一事件实际交给接收入口两次属于外部观察问题；本地收到重复输入后的行为已重放。用户真正再次发同一指令是新事件，可以再次执行。

仍需外部事实的项目是原生提交后对端可见性、用户撤销能否使外部生成终止、报告或回显延迟与唯一性、接收器重复事件与实际时钟碰撞的出现频率，以及外部调用会否一直阻塞。本地队列放行、成员占位、清空换代、迟回执登记、关停锁顺序和接力都已在本报告按本地所有者判定。定时和事件两边的生产接线为源码证明，十二次竞争重放测的是实际共享预算对象。收尾活性依赖外部函数最终返回，题设没有给出生产网络或原生完成时限。

证据位置：[接收入库与分发](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/ingress.py#L42)、[原文唯一插入](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/history.py#L224)、[手动语音入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L455)、[点歌入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L524)、[点歌发送](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/song_request.py#L230)、[语音冷却和结果](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/voice_reply.py#L207)、[本地语音门面](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L122)。
