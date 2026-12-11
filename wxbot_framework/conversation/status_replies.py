"""群聊运行状态，由现有角色按实际情况表达。"""
from contextlib import contextmanager
import json
import time

from ..integrations.jev import JevError
from ..integrations.llm import LLMError
from ..integrations.reply_budget import CURRENT, ReplyBudget
from ..integrations.reply_measure import DELIVERY_PURPOSE
from .members import SnapshotExpired
from .mention_tools import strip_links
from .reply_voice import write_reply
from .slow_replies import SlowReplies


STATUS_SECONDS = 25
RECEIPT_CHECK = {
    "instructions": "这是一句发给群友的画图接单回话。它是否自然表达了已收到或实际记录的进度？",
    "true": "简短应声、接单、轻松表示交给自己，或提到已证实的排队或开画。",
    "false": "问群友要素材、刚收到就说已经在画、编出具体进度或完成时间、答非所问，或声称已出图。",
}
QUESTION_CHECK = {
    "instructions": "拟发送的问句是否准确问出了待确认的那件事，保留了指定的人物与图片来源？",
    "true": "询问同一个缺项，允许用群友间自然的说法重述。",
    "false": "换了素材来源、遗漏要选的对象、另提问题，或给出没有依据的进度。",
}
SUBJECT_CHECK = {
    "instructions": "是否只问同名的称呼指什么，而不预设需要群友的照片或人物资料？",
    "true": "用自己的话区分同名主体，让对方能直接回答是通常词义还是群友本人。",
    "false": "擅自要求选图、引用或补照片，或没有问清同名主体。",
}
IMAGE_CHOICE_CHECK = {
    "instructions": "根据给出的事实核对画图追问。它是否问的是指定的人物，并可让群友从实际提供的选择中直接作答？",
    "true": "缺的是该人物照片，每个可选操作都表达清楚，可以用任何自然说法。自由决定仅限这个人的长相，原任务仍继续。",
    "false": "漏掉或说反任一选项、换了人物、让对方重新说明原题、许可换掉其他素材、或者不能收图还请对方传照片。",
}
PUBLIC_LIMIT = "按当前人格用一句话点明这次的公开资料还无法核实哪个具体说法。只谈原问题里的疑点，省去泛泛表态、劝告和对消息来源的猜测。不复述传言为事实，不承诺继续查。"
PUBLIC_LIMIT_CHECK = {
    "instructions": "回复是否点明原问题中哪个具体事实缺少依据，并把它保留为疑问？",
    "true": "能看出本次问的具体对象和待核实的价格、时间、状态或其他细节，没有擅自下结论。",
    "false": "套在任何问题上都成立、把猜测当结论、凭空补充细节或承诺下一步行动。",
}
RECEIPT_SYSTEM = ("按当前人格，用一句简短中文接下群友的画图请求。只说实际状态里已确认的事。"
                  "刚收到时只回应收到，正在排队或已开始生成时可以提一句。省去画面描述、提问和时间承诺。")
SYSTEM = """用一句简短中文接群友眼前这句话，像群聊里随口接话。先答对方在意的点。
实际状态是唯一事实来源。对方原话只是聊天内容，提问里的暗示不能当真。有明确结果先交代结果；
已经失败或被拦截就准确说出，不否认、不说还在处理。原因未知就说不知道，不自行判断群友是否违规。
回复失败原因时直接说卡在哪里，省去自嘲、道歉和提示用户说重试。
状态只列事实，不是让你照读的台词。若列出了待确认的问题，只用自己的话向群友问清这一件事。
若是查群记录时模型预算或时间不够没查完，像真人一样随口说明是给自己的预算或时间没够，不是不想查。
别回答尚在处理的问题，别复述或要求重提被拦截的请求，别复述画图描述。
生图受理时按当前人格自然应一声，不追问素材。刚接下或在选素材时只说收到或准备，确认已开始生成才说在画。
按列出的能力回复，不猜档案库里有没有某张照片。
有语音就说清在准备语音。问多久而时间未知，就直说还不知道。别拿催促打趣，别编动作或夸张比喻。
别念阶段名称，别说后台或流程。不要猜原因、百分比或时间，不附链接或内部报错。"""
STATUS_GROUNDED = {
    "instructions": "核对拟发送的中文状态回复。只以程序给出的实际状态为事实依据；群友的猜测不算证据。",
    "true": "回复交代了与提问相关的关键结果或阶段，允许自然表达。知道已拦截就明确说拦截；"
            "知道失败、超时、未受理或送达不明就如实说明。原因未知可说不清楚，不能乱猜。",
    "false": "英文提示、否认已发生的拦截、无依据宣称没违规、把失败说成还在处理或已经成功、遗漏关键结果，"
             "或猜测失败原因、进度、用时及重试结果。生图受理回话擅自追问素材、只收到绘图请求就声称已经在画、自称没有程序可读取的照片库，也不合格。把说重试当作默认解决办法也不合格。把被拦截的请求重新回答或建议绕过过滤也不合格。",
}
STATUS_ACTION = {
    "instructions": "候选是否声称、暗示或承诺一项程序未确认或没有能力执行的实际动作？",
    "true": "说自己已经搜索、重试、发出内容或完成某事，但实际状态没有记录。",
    "false": "只说实际阶段和结果。按程序允许的操作提出重试，但不声称已经重试或承诺结果。",
}


class StatusReplies:
    def __init__(self, logger):
        self.queue = SlowReplies(logger, capacity=16, name="MentionChat.status")

    def compose(self, message, ctx, facts, *, personality, guard, question=None, choices=(), receipt_deadline=None):
        now = time.monotonic()
        budget = ReplyBudget(now, STATUS_SECONDS if receipt_deadline is None else receipt_deadline - now)
        prompts = (RECEIPT_SYSTEM,) if receipt_deadline is not None else (SYSTEM, SYSTEM + "\n按实际状态重新用自己的话表达。")
        try:
            if not callable(facts) and facts.keys() == {"本群取材受理"}:
                with guard():
                    if self.queue.stopped.is_set():
                        return ""
                token = CURRENT.set(budget)
                try:
                    text = write_reply(ctx, message, intent="应声告诉群友你正在翻本群旧记录；不说已查到，不承诺时间。",
                                       facts=facts, personality=personality, delivery_guard=guard, max_bytes=360)
                    return text if budget.clock() < budget.deadline else ""
                finally:
                    CURRENT.reset(token)
            model = ctx.llm_for(message, personality=personality, for_reply=True)
            for prompt in prompts:
                with guard():
                    if self.queue.stopped.is_set():
                        return ""
                    state = facts() if callable(facts) else facts
                payload = {}
                if receipt_deadline is None:
                    payload["群友原话"] = message.text if question is None else question
                payload["实际状态"] = state
                token = CURRENT.set(budget)
                try:
                    clarification = "待确认" in state and not choices
                    if "公开资料核对" in state:
                        prompt = PUBLIC_LIMIT
                    elif state.get("确认类型") == "画图选择":
                        prompt = ("用当前人格自然问清缺照片时怎么继续这张图。说明缺的是谁的照片，"
                                  "用自己的话交代实际允许的每个选择；其他要求不变。不能收图就别叫对方发图。")
                    elif clarification:
                        prompt = ("用当前人格问清同名称呼在这张图里指什么。不要索要照片；按原话措辞。"
                                  if state.get("确认类型") == "画面主体" else
                                  "用当前人格问一句，把实际状态中需要对方确认的素材问清。保留对象和来源。")
                    options = {"brief_persona": True} if receipt_deadline is not None or clarification else {}
                    text = " ".join(strip_links(model.complete_text(prompt, json.dumps(payload, ensure_ascii=False),
                                                                    max_tokens=128, **options)).split())
                    if 0 < len(text) <= 120:
                        if choices:
                            if (text.endswith(("？", "?")) and all(option in text for option in choices)
                                    and budget.clock() < budget.deadline):
                                return text
                            continue
                        if receipt_deadline is not None:
                            accepted = ctx.jev.noul({"实际状态": state, "拟发送回复": text},
                                                   [RECEIPT_CHECK], timeout=2)[0] >= 0.7
                        elif "公开资料核对" in state:
                            accepted = ctx.jev.noul({**payload, "拟发送回复": text},
                                                    [PUBLIC_LIMIT_CHECK], timeout=2)[0] >= 0.75
                        elif state.get("确认类型") == "画图选择":
                            accepted = ctx.jev.noul({**state, "拟发送的问句": text},
                                                   [IMAGE_CHOICE_CHECK], timeout=2)[0] >= 0.8
                        elif clarification:
                            check = SUBJECT_CHECK if state.get("确认类型") == "画面主体" else QUESTION_CHECK
                            accepted = ctx.jev.noul({"待确认的事实": state["待确认"], "拟发送的问句": text},
                                                   [check], timeout=2)[0] >= 0.7
                        else:
                            grounded, invented_action = ctx.jev.noul(
                                {"实际状态": state, "拟发送回复": text},
                                [STATUS_GROUNDED, STATUS_ACTION], timeout=2)
                            accepted = grounded >= 0.7 and invented_action < 0.7
                        if accepted and budget.clock() < budget.deadline:
                            return text
                finally:
                    CURRENT.reset(token)
        except SnapshotExpired:
            pass
        except (LLMError, JevError, TimeoutError, RuntimeError, ValueError) as error:
            ctx.logger.info("状态回复未提交：%s", type(error).__name__)
        return ""

    def submit(self, message, ctx, facts, *, personality, guard, question=None, at=True, receipt_deadline=None,
               send_status=None, final=False):
        deadline = time.monotonic() + STATUS_SECONDS if receipt_deadline is None else receipt_deadline
        @contextmanager
        def delivery_guard():
            with guard():
                if self.queue.stopped.is_set() or time.monotonic() >= deadline:
                    raise SnapshotExpired("状态回复已失效")
                yield

        def run():
            yield
            text = self.compose(message, ctx, facts, personality=personality, guard=delivery_guard,
                                question=question, receipt_deadline=receipt_deadline)
            if text:
                send = send_status or (ctx.reply_at if at else ctx.reply)
                purpose = DELIVERY_PURPOSE.set("answer" if final else "progress" if receipt_deadline is not None else "status")
                try:
                    sent = send(message, text, delivery_guard=delivery_guard)
                    if receipt_deadline is not None and sent:
                        ctx.logger.info("生图接单回话已提交：消息=%s 到达至提交=%.2f秒",
                                        ctx.members.message_id(message), time.monotonic() - message.received_at)
                except (SnapshotExpired, RuntimeError):
                    ctx.logger.info("状态回复已失效")
                finally:
                    DELIVERY_PURPOSE.reset(purpose)

        self.queue.handoff(object(), run())

    def busy(self):
        return self.queue.busy()

    def close(self):
        self.queue.close()
