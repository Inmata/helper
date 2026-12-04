# 第二轮快审返工

本机同一离线接收线程的两次 10 万条测试均未出现同刻。旧草稿覆盖可在注入同刻后由真实到期线程触发。普通重载和停用挡住忙碌生图，独立管理器强停的反例未找到应用入口。生图截止后仍可提交，旧进度重试与新生图也确实能经正式入口交错并留下忙碌占位。

## 复跑与证据口径

从「现场」运行 **python -B ../快审返工/replay.py 快审01**。更换末尾编号可单独复跑每项，省略编号会重跑全组并更新 [results.tsv](results.tsv)。每个编号均已在独立进程运行。Windows、Python 3.13.15，内存 SQLite，真实线程和锁。原生轮询数据、远端生成、模型与发送回执用离线替身，部分生图段从已整理计划切入。未启动机器人、微信或外部服务。行号指「现场」源码。

四态为「已证明」覆盖限定接口的全部转换，「仅有界通过」覆盖所列有限轨迹，「实现反例」表示实际重现题中约束失败，「未决」表示自然发生或端到端记录仍缺。步数按条目指定初态的业务转换计。

## 快审01 · 同一接收线程与到期收口

**仅有界通过。** 裸钟和同一真实离线接收循环每次各采样 100,000 次、各比较 99,999 对。系统报告分辨率 100 ns，浮点步距约 0.015 ns。独立运行裸钟重复 48,553 对，整组运行重复 32,681 对。接收两次均 0 对同值，最短正间隔分别 3,400 ns 和 3,500 ns。真实循环经 poll、发布回调和默认时间构造，原生映射及落库省略。结果限定于本机有限样本。

初态旧草稿有效、旧轮活跃。最短四步为旧草稿获门面同步真值、旧轮退出、新轮登记并退出、旧到期回调登记。实测每轨迹两轮两次合成发送，真实 ReplyWait 计时线程在门面真值返回后暂停，新轮由调用线程完成。同刻旧答覆盖，严格较新时新答保留。生产的新轮正文走慢回复工人，计时线程独立，回调前发送锁已释放。新轮还活跃时旧登记被挡。失败或未确认不走同步登记，迟确认适用队复06。重试沿当前活动对象和较新记录规则，群内重置使旧快照失效，物理删除见队复05，新实例从空表开始。当前两轨迹只重放时间排序，未重跑新轮模型及其完整预算。

**合并队复04、额09，降为同刻输入合同反例。** 额08 保留严格较新且记录仍在的前提。正常构造没有时间唯一约束，异线程输入留快审07。即使自然同刻，也须满足旧草稿可发且暂停期间新轮有效登记和退出。

源码见 [消息默认时间](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/message.py#L32)、[接收线程](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/native/filehelper_service.py#L185)、[到期工人与回调](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/reply_wait.py#L247)、[慢轮收尾](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L702)、[时间比较](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/turns.py#L233)。

## 快审02 · 停用、重载和应用退出

**仅有界通过。** 从连接可用、成品仍占位开始，每条一个任务，共六条。直接停用、按名重载、整包重载走禁用分支均拒绝忙碌旧记录。应用退出测两种连接锁顺序，管理器独立强停测取消后仍提交。

| 正常调用 | 到插件关闭的条件 |
| --- | --- |
| 控制台 reload、维护 reload_plugins、应用启动整包重载 | reload 经 load_one 替换旧记录，或经 disable(persist=False) 停用。两者都调用非强制 deactivate，先取主回调锁，再查 has_pending_callbacks。艾特检查慢队列、图片占位和状态回复，有在途图的旧记录被挡。候选失败时卸掉候选，旧记录仍在。 |
| 管理器 disable 和 enable | disable 先检查再持久化与移除。enable 经 load_one，有旧记录同样检查。现场 disable 的内部业务调用来自 reload。 |
| 停止、退出及重启时旧进程收尾 | bootstrap.release 先 ServiceFacade.cancel_pending，再断开，最后 plugins.shutdown。强制 deactivate 跳过忙检查，由记录退出线程调用 on_unload，再到图片 close。连接先取消时后续门面拒绝。发送先持有连接锁时退出等待发送完成。 |
| 单独 PluginManager.shutdown 或直接关闭插件 | 管理器独立使用会绕过忙检查且不撤销门面连接。现场应用唯一 plugins.shutdown 调用在 bootstrap.release。独立强停已实测，未找到对应独立运维调用。直接图片 close 的应用路径来自插件卸载。 |

最短组件反例三步为守卫过停止检查、关闭线程取任务锁取消同一对象、守卫取锁仅查对象身份并提交。应用退出的连接锁明确排序。任务失败或完成后释放占位，停用可重试。清空另由快照守卫裁决，关闭等待工人退出，新实例从空队起步。按名重载替换候选装配，实际执行 load_one 和候选卸载。**队复08 降为独立强停组件反例**，额14 保留应用退出与快照失效的原有范围。

源码见 [控制台](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/console.py#L82)、[维护命令](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/maintenance.py#L493)、[应用启动与退出](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/runtime.py#L217)、[退出顺序](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/bootstrap.py#L82)、[忙检查](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L85)、[管理器分支](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L208)、[强停](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L310)、[艾特卸载](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L179)、[图片守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L419)、[连接门面](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L115)。

## 快审03 · 生图期限与本地提交

**实现反例。** 规格写单次 MCP 请求最多 35 秒、受理起整项最多 300 秒，另写取得成品后直接发送及停止等守卫生效。按整项含交付的字面合同，本地提交已经越界。若采用只限制生成的产品语义，跨锁行为符合该解释，规格仍需明确阶段边界。接单回话和普通文字另有各自期限。

受理设任务截止。规划借用剩余预算，生成提交及结果查询用剩余量和单次上限取小值。成品返回后任务守卫及门面检查连接、任务身份等条件，发送锁后没有时间比较。最短三步为成品进入门面排队、钟跨截止、放锁后本地提交成功。复跑用真实锁、合成时钟与后端，最终 complete。六条各一个任务，另有失效、关闭、连接取消、发送失败及正常提交。失败按状态收尾，有远端号的合资格任务可明确续查并取得新期限，发送未确认不自动再发。清空、关停由各自守卫拦截，重启无旧任务恢复。**额20、队复09 合并保留本地提交反例**，额15 真实送达独立未决。

源码见 [规格时间](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/.spec/mention-reply/spec.md#L404)、[规格交付](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/.spec/mention-reply/spec.md#L411)、[续查](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L164)、[规划](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L654)、[生成与发送](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L726)、[发送锁](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/messaging/delivery.py#L115)。

## 快审04 · 艾特与档案的单消费者

**已证明。** 初态一条记录一条主回调线程、慢队列空。艾特和档案各自实例独占队列，以连接、群、成员为键。入队只投递，唯一主回调可建立空键，已有键只追加，满队拒绝。慢工人只取头，正常结束和异常都提升唯一后继或删键。停止后记录不再启动回调，慢队拒绝交接并清退未提升的后继。业务清空影响快照发送资格，重试按新消息排队，重启建空队。不同记录、键及后台线程可并行。

两插件各两次正式回调，首项抛错后同键第二项才执行。组件对照含容量 3、异键并行、关闭与重建。组件最短反例从空键两次直接 handoff，首批四步探针先让两个生产者都探测为空、再两次交接，观察两个工人同键并行及收尾 KeyError。**额06 合并队复03、插件-01。额07 降为组件误用。** 档案业务状态沿用学习批证据。

源码见 [插件记录](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/plugin_engine/manager.py#L25)、[艾特入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L394)、[档案入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/knowledge/__init__.py#L14)、[慢队列](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/conversation/slow_replies.py#L25)、[学习批](../学习/report.md#跨插件状态与档案接口)。

## 快审05 · 旧进度重试与新生图

**实现反例。** 同一连接、群、成员。初态旧图取得远端号，查询超时且释放占位。最短后续四步为旧进度读取旧对象后停在判定、新任务受理并完成本地提交后释放、旧判定恢复并复排、工人拒绝旧对象并收尾。当前对象仍是新任务，成员却留有忙碌。共三条消息、一个远端号、一次图片后端调用。旧任务预置计划，「重试」和新 /生图 经真实 PluginRecord。前者由慢回复工人发起判定，后者由插件主回调直接受理。

新任务仍占位时旧重试会被拒。旧图身份检查阻止提交，但旧对象收尾只释放当前对象的占位，留下本次复排创建的标记。清空使快照失效，群聊天清空没有直接清该占位，新实例空表。**队复14 保留生产入口反例**，与快审04限定的同键慢队列串行兼容。

源码见 [命令直达](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L406)、[慢回复进度分流](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/__init__.py#L595)、[续查](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L164)、[图片守卫](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L419)、[替换与收尾](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L533)。

## 快审06 · 接龙帮助及失败水位

**仅有界通过。** 一个群、一个局、10 条消息回调。无局时先捕获旧提示和换题，开场发送成功时取水位 3，随后旧命令交给接龙回调均被挡。直接投递的 /help 不在接龙插件回复且不推进水位。新提示模拟发送返回假及快照取消，各有一次回复尝试，内存对象与持久水位均保留。成功重试扣一次提示并采新水位。同域重载保持水位，换编号代次恢复至 0，成功退出删局。最短失败对照为已有有效局、一次新提示返回假、水位不变。最短旧帮助对照为已有水位、一次旧提示或换题、零发送且状态保留。

按源码，提示耗尽、换题耗尽、没有可用题或发送失败均不提交。成功提示和换题进同一提交入口。答题另查水位，成功通关或退出删局，群聊天清空与接龙保存分立。模型失败但应答成功、库写入失败、物理清除和超时沿用首批条目。**合并接龙-01 的帮助和失败子证据**，接龙-02、接龙-05 分立。边界为接龙 on_message、编号器、群状态与合成回复。档案插件有自己的 /help 回复。

源码见 [接龙入口](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/idiom_chain/__init__.py#L89)、[恢复](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/idiom_chain/__init__.py#L120)、[提交与帮助](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/idiom_chain/__init__.py#L198)、[退出和开局](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/idiom_chain/__init__.py#L253)、[档案帮助](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/knowledge/__init__.py#L41)。

## 快审07 · 异线程接收时间入口

**未决。** 两种原生后端共用基类的注册回调，经 Message.from_native 的默认工厂采单调钟。普通文字、引用、转发走基础接收循环，转发仅落库。图片可经下载线程回调，类型 3 走艾特图片入口。语音在线程池单工人转写，成功经发布回调以带语音上下文的文字进入正常消息模型。在独立线程各调用一次真实图片及语音回调，验证构造器、线程和输出类型。两回调依次运行，用于区分入口，未统计跨线程并发碰撞。

编号、冷处理和群状态标注沿用原时间。生图补条件复制新消息的时间至旧请求，是生图专用替换。嵌入式直接分发可由调用方提供同刻。初态无消息，回调发布时才采样，失败或取消可在发布前终止；后续新消息重新采样。清空不改已有单调时间，重启重建连接及接收编号域。队复04 的异线程输入留在本项。当前缺可进入同键正文的自然同刻事件以及快审01的完整反例顺序。

源码见 [后端注册](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/integrations/wechat.py#L81)、[图片回调](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/native/text_service.py#L178)、[语音工人](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/native/text_service.py#L238)、[语音发布](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/native/text_service.py#L373)、[图片工人](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/image_receiver.py#L56)、[落库与发往插件](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/wxbot_framework/app/ingress.py#L31)、[生图时间复制](https://github.com/Inmata/helper/blob/f6582b7d8875027cc52703ded0c30434854ebb51/plugins/mention_chat/image_reply.py#L403)。
