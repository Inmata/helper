"""把本次取材交给正文，并从正文的内部引文取回可独立核对的原文。"""
import json
import re
from ..integrations.jev import MAX_QUESTIONS


MAX_REVIEW_BYTES = 7000
CITATION_PROMPT = """
按提问要求交付结果。每个独立判断或一组共同有据的句子后写 <依据>E1,E2</依据>，
换成本轮实际支撑这段话的来源编号，并包含影响这个判断的反例或更正。用几个取决于这段话需要哪些证据。
这些标记不会发到群里。缺依据就缩小结论。综合观察要给出有代表性的表现，区分本人原话、他人提及和群梗。
只保留能回答提问的判断、例子和反例。单次事件只说当时发生了什么；与判断无关的近况、传闻和猜测可以省掉。
抽样只能说明所读范围。群内排名、频率和比较必须有同一总体上的统计，单人计数、个人档案和群友评价都不能推出全群名次。
引用群友原话时保持原意。"""


def source_view(row):
    fields = ("来源编号", "类别", "人物", "发言人", "时间", "更新时间", "当前依据", "范围",
              "候选条数", "覆盖条数", "起点", "全文字数", "内容")
    out = {key: row[key] for key in fields if key in row}
    if "详情" in row:
        out["更正条件"] = {k: v for k, v in row["详情"].items() if k in ("范围", "生效日期", "适用范围", "关系", "资料确认至")}
    return out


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
            packets.append((lines, [available[k] for k in ids]))
            lines, merged, line_bytes = [], dict.fromkeys(references), 0
        lines.append((statement, references))
        line_bytes += length
        ids = merged
    packets.append((lines, [available[k] for k in ids]))
    return packets
