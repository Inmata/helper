"""把本次取材交给正文，并从正文的内部引文取回可独立核对的原文。"""
import json
import re
from ..integrations.jev import MAX_QUESTIONS


MAX_REVIEW_BYTES = 7000
PROFILE_PROMPT = """
这次要交付一篇能读懂这个人的详细分析，按详细回答的篇幅写。资料丰富时，用大约 450 至 800 个中文字展开成几段，
字数服从信息量和用户要求。挑最能说明这个人、彼此有区别的观察；用不同场合的言行说明怎样得出判断，再谈这个观察的边界。
关注他怎么与人相处、被质疑时如何反应、投入什么、怎样处理不确定。按材料挑角度，可以深入讨论情绪、心理和可能的动机。
自述的感受可以明确归给本人；你对心理的解释要写成推测，说明哪件事支持它、是否还有其他合理解释。
群聊片段撑不起精神疾病诊断或对私下生活的定论。单次事件就谈那次，材料少时写清看得出的部分。
写出连贯的分析，把真实原话、情境和反例放进论述，每个独立判断依照引用规则标记。"""
CITATION_PROMPT = """
按提问要求交付结果。每个独立判断或一组共同有据的句子后写 <依据>E1,E2</依据>，
换成本轮实际支撑这段话的来源编号，并包含影响这个判断的反例或更正。用几个取决于这段话需要哪些证据。
这些标记不会发到群里。缺依据就缩小结论。综合观察要给出有代表性的表现，区分本人原话、他人提及和群梗。
只保留能回答提问的判断、例子和反例。单次事件只说当时发生了什么；与判断无关的近况、传闻和猜测可以省掉。
抽样只能说明所读范围。群内排名、频率和比较必须有同一总体上的统计，单人计数、个人档案和群友评价都不能推出全群名次。
涉及谁先问、谁后来回时，先把各条原话的发言人、具体内容和时间逐一对上。按消息时间还原先后。
只有原文或回复关系把两句连起来，才写谁在回应谁。不能从摘录的排列、来源编号或同一关键词推断直接对话。"""


def source_view(row):
    fields = ("来源编号", "类别", "人物", "发言人", "时间", "消息编号", "回复目标消息编号", "更新时间", "当前依据", "范围",
              "候选条数", "覆盖条数", "起点", "全文字数", "内容")
    out = {key: row[key] for key in fields if key in row}
    if "详情" in row:
        out["更正条件"] = {k: v for k, v in row["详情"].items() if k in ("范围", "生效日期", "适用范围", "关系", "资料确认至")}
    return out


def chronological_sources(records):
    return sorted(records, key=lambda r: ("消息编号" not in r, r.get("时间", ""), r.get("消息编号", 0), r.get("起点", 0)))


def tool_view(value):
    if isinstance(value, list):
        return [tool_view(item) for item in value]
    if isinstance(value, dict):
        if "来源编号" in value:
            return source_view(value)
        return {key: tool_view(item) for key, item in value.items()}
    return value


def extract_references(text):
    if "<依据>" not in text and "</依据>" not in text:
        return text, None
    parts, claims, end = [], [], 0
    for match in re.finditer(r"<依据>(.*?)</依据>([。！？，、；：.!?,;:]*)", text, re.S):
        segment = text[end:match.start()] + match[2]
        keys = match[1].strip()
        if not segment.strip() or not re.fullmatch(r"E\d+(?:[\s,，、]+E\d+)*", keys):
            break
        parts.append(segment)
        claims.append((segment.strip(), list(dict.fromkeys(re.findall(r"E\d+", keys)))))
        end = match.end()
    tail = text[end:]
    if not claims or any("<依据>" in s or "</依据>" in s for s in (*parts, tail)):
        return re.sub(r"<依据>.*?(?:</依据>|$)|</依据>", "", text, flags=re.S).strip(), []
    if tail.strip():
        parts.append(tail)
        claims.append((tail.strip(), []))
    return "".join(parts).strip(), claims


def review_packets(records, text, claims):
    available = {row["来源编号"]: source_view(row) for row in records}
    size = {k: len(json.dumps(v, ensure_ascii=False).encode("utf-8")) + 2 for k,v in available.items()}
    if claims is None and sum(size.values()) <= 1400:
        claims = [(text, list(available))]
    if not claims:
        return []
    packets, lines, ids = [], [], {}
    line_bytes = 0
    for statement, references in claims:
        length = len(statement.encode("utf-8"))
        if any(k not in available for k in references) or length + sum(size[k] for k in references) > MAX_REVIEW_BYTES:
            return []
        merged = dict.fromkeys((*ids, *references))
        if lines and (line_bytes + length + sum(size[k] for k in merged) > MAX_REVIEW_BYTES or len(lines) == MAX_QUESTIONS):
            packets.append((lines, chronological_sources(available[k] for k in ids)))
            lines, merged, line_bytes = [], dict.fromkeys(references), 0
        lines.append((statement, references))
        line_bytes += length
        ids = merged
    packets.append((lines, chronological_sources(available[k] for k in ids)))
    return packets
