"""和已发送的生图追问绑定的选择，不是群聊动作或机器人台词。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ImageChoice:
    person: str
    accepts_picture: bool

    @property
    def offered(self):
        options = {"invent_appearance": f"由机器人构思{self.person}的长相，按原任务继续；其他人物、图片和要求不变"}
        if self.accepts_picture:
            options["await_photo"] = f"发来一张{self.person}的照片，画图时参照这个人的长相"
        return options

    def facts(self):
        return {"确认类型": "画图选择", "待确认": f"没有找到{self.person}可用的档案照片",
                "人物": self.person, "可接收群图片": self.accepts_picture, "可选操作": self.offered}


ANSWER_OPTIONS = {
    "other": "不是在回答这道生图问题，或在对其他群友说、转述、闲聊、求教程、提出另一个问题或新任务（包括叫停旧图同时另画一张）。",
    "unclear": "明确是在答这道生图问题，但给的选择互相矛盾、指向另一人或无法确定；不要因没引用就选本项。",
    "cancel": "明确不要再画这一单；不是暂时等照片，不是例句或转述。",
    "status": "只问这张图的进展或为什么缺素材，没作选择。",
}
ANSWER_INSTRUCTION = (
    "根据机器人刚才实际问的话和提供的选项，判断同一发起人这句话是否在回答这一项。自然短答不必重复问题，"
    "也不必引用；若回答是在给别的群友说、只在讨论或只把文本当例子，就是 other。"
    "选择让机器人决定要约束在问题所问的人物长相；只放开背景、还要求长得像、等资料、条件未成真，均不是同意现在用虚构长相。"
    "若答复还夹带别的话，选择只适用于其中答这道题的明确意思；不要拿别的话改变对象、素材、其他要求。"
    "普通不相关消息选 other，不要给无关聊天追问。"
)


def questions_for(offered):
    return {
        "image_answer": (ANSWER_INSTRUCTION, {**ANSWER_OPTIONS, **offered}),
        "image_answer_relation": (
            "只判断这句是否在回答眼下这道生图选择，不判断选哪个。回答哪边拿不定也可以是在答本题。",
            {"answering": "结合实际追问与当前原话，确实在回答或商量这道选择。",
             "other": "没有足够证据表明在答这道题；发给别人、另起话题或只是闲聊。"}),
    }


def outcome(scores, offered, *, directed, competing=False):
    answer, probability = max(scores["image_answer"].items(), key=lambda item: item[1])
    gap = probability - max(value for key, value in scores["image_answer"].items() if key != answer)
    attached = scores["image_answer_relation"]["answering"]
    audit = (answer, round(probability, 3), round(gap, 3))
    if attached <= .28 or (answer == "other" and probability >= .72):
        return "other", audit
    threshold, margin = (.65, .15) if directed else (.80, .22) if competing else (.72, .20)
    if attached >= threshold and probability >= threshold and gap >= margin:
        if answer in offered:
            return ("portrait_fiction" if answer == "invent_appearance" else answer), audit
        if answer in ("status", "cancel", "unclear"):
            return ("clarify_choice" if answer == "unclear" else answer), audit
    if attached >= (.90 if competing else .80) or (directed and attached >= .60):
        return "clarify_choice", audit
    return "uncertain", audit
