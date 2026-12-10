"""真实群艾特名单来自微信 msgsource，不凭可见昵称猜测目标。

除结构化艾特外，这里还识别两种“在叫机器人”的写法：

* 手打或复制粘贴的 ``@名字``：名字与机器人昵称、群昵称、配置别名或本次运行学到的标签一致；
* 引用机器人自己的消息（``refermsg`` 的 ``chatusr``/``fromusr`` 是本账号）。

引用消息的正文在 ``appmsg/title``，被引用的原文在 ``refermsg``；解析只做只读 XML 查询，
拒绝 DOCTYPE/ENTITY，超长直接放弃。
"""
import re
import threading
from xml.etree import ElementTree

from ..account import validate_account

# 手打/复制的 @ 名字按已知称呼匹配：名字里允许空格，但前后必须是分隔符或标点，
# 免得把邮箱、域名里的 @ 当成艾特。微信插入的结构艾特用 U+2005 分隔。
_SEPARATORS = " \t\r\n ，。！？、；：,.!?;:…—（）()【】[]「」『』\"'“”‘’"
_EMAIL_CHARS = "._-"
# 结构艾特的可见标签：微信在名字后插入 U+2005 作为分隔符。
_VISIBLE_AT = re.compile(r"@([^@\r\n\u2005]{1,24})\u2005")

QUOTE_MAX_CHARS = 8191
QUOTE_TEXT_MAX_CHARS = 300
_IMAGE_MD5 = re.compile(r"(?<![\w])md5\s*=\s*[\"']([0-9a-fA-F]{32})[\"']")
_VOICE_CLIENT_ID = re.compile(r"[0-9a-f]{32}([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.I)

_learned = {}
_learned_lock = threading.Lock()


def _label_boundary(text, index, length):
    """``text[index:index+length]`` 这一段 ``@名字`` 前后是否落在边界上。"""
    before = text[index - 1] if index else ""
    after_index = index + length
    after = text[after_index] if after_index < len(text) else ""
    if before and before.isascii() and (before.isalnum() or before in _EMAIL_CHARS):
        return False
    return after == "" or after in _SEPARATORS


def visible_at_labels(text):
    """WeChat terminates a display label with U+2005, not ordinary spaces."""
    return tuple(match.strip() for match in _VISIBLE_AT.findall(text or "") if match.strip())


def parse_at_members(source):
    if not isinstance(source, str) or len(source) > 4095 or "<!DOCTYPE" in source.upper() or "<!ENTITY" in source.upper():
        return ()
    try:
        root = ElementTree.fromstring(source)
    except (ElementTree.ParseError, ValueError):
        return ()
    node = root if root.tag == "atuserlist" else root.find(".//atuserlist")
    if node is None or not node.text:
        return ()
    result = []
    for value in node.text.split(","):
        value = value.strip()
        try:
            validate_account(value)
        except ValueError:
            continue
        if value not in result:
            result.append(value)
    return tuple(result)


def strip_at_labels(text):
    return re.sub(r"@[^@\r\n\u2005]+\u2005", "", text).strip()


def _quoted_image_md5(content):
    """被引用图片 XML 里的 md5；只取这一项，aeskey、CDN 地址等不带出来。"""
    match = _IMAGE_MD5.search(content or "")
    return match.group(1).lower() if match else ""


def _quoted_voice_id(content):
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return ""
    voice = root if root.tag == "voicemsg" else root.find("voicemsg")
    match = _VOICE_CLIENT_ID.fullmatch(voice.get("clientmsgid", "")) if voice is not None else None
    return match.group(1).lower() if match else ""


def _quoted_app_fields(content):
    """49 是应用消息外壳；57 的 title 才是这条引用回复自己说的话。"""
    if not content.startswith("<") or "<!DOCTYPE" in content.upper() or "<!ENTITY" in content.upper():
        return "", ""
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return "", ""
    app = root if root.tag == "appmsg" else root.find("appmsg")
    if app is None:
        return "", ""
    kind = (app.findtext("type") or "").strip()
    return kind, (app.findtext("title") or "").strip() if kind == "57" else ""


def parse_quote(source):
    """解析引用消息 XML：返回当前正文、被引用人的标识、消息类型和可用正文，
    不是引用时返回 None。

    ``title`` 是这次回复的正文，``text`` 是被引用的原文（只取文本类引用，截断到 300 字）；
    ``svrid`` 是被引用消息的编号；引用图片或表情时 ``image_md5`` 可用于查找本地文件。
    """
    if not isinstance(source, str) or len(source) > QUOTE_MAX_CHARS:
        return None
    upper = source.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return None
    start = source.find("<")
    if start < 0:
        return None
    try:
        root = ElementTree.fromstring(source[start:])
    except (ElementTree.ParseError, ValueError):
        return None
    appmsg = root if root.tag == "appmsg" else root.find(".//appmsg")
    if appmsg is None:
        return None
    refer = appmsg.find("refermsg")
    if refer is None:
        return None
    ref_type = (refer.findtext("type") or "").strip()
    content = (refer.findtext("content") or "").strip()
    ref_app_type, text = "", content if ref_type == "1" else ""
    if ref_type == "49":
        ref_app_type, text = _quoted_app_fields(content)
    svrid = (refer.findtext("svrid") or "").strip()
    return {"title": (appmsg.findtext("title") or "").strip(),
            "name": (refer.findtext("displayname") or "").strip(),
            "text": text[:QUOTE_TEXT_MAX_CHARS],
            "ref_type": ref_type,
            "ref_app_type": ref_app_type,
            "chatusr": (refer.findtext("chatusr") or "").strip(),
            "fromusr": (refer.findtext("fromusr") or "").strip(),
            "svrid": svrid if svrid.isascii() and svrid.isdigit() and len(svrid) <= 20 else "",
            "image_md5": _quoted_image_md5(content) if ref_type in ("3", "47") else "",
            "voice_client_id": _quoted_voice_id(content) if ref_type == "34" else ""}


def _typed_at_span(text, names):
    """Match the actual original slice. Case folding may change both spelling and length."""
    if not isinstance(text,str) or "@" not in text:
        return None
    aliases = {n.casefold() for n in names if isinstance(n,str) and n}
    if not aliases:
        return None
    widest = max(map(len,aliases))
    for at in re.finditer("@",text):
        start=at.start()
        best=None
        for end in range(start+2,min(len(text),start+1+widest)+1):
            actual=text[start+1:end]
            if actual.casefold() in aliases and _label_boundary(text,start,end-start):
                best=(start,end)
        if best is not None:
            return best
    return None


def typed_at(text, names=()):
    """Return the visible spelling of a real @name, not an arbitrary case-equivalent alias."""
    match=_typed_at_span(text,names)
    return text[match[0]+1:match[1]] if match else None


def strip_typed_address(text,names):
    # Only remove the one unquoted actual addressee, at its original offsets. An
    # email address, a quoted example or the same label later in the copy is not the call.
    surface=re.sub(r"""“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|`[^`]*`""",
                   lambda m:" "*len(m[0]),text)
    match=_typed_at_span(surface,names)
    return text[:match[0]]+text[match[1]:] if match else text


def learned_aliases(room=None, *, account=None):
    """Aggregate queries are diagnostic only; routing specifies both account and room."""
    with _learned_lock:
        names={name for (acc,r),labels in _learned.items()
               if (room is None or room==r) and (account is None or account==acc) for name in labels}
        return tuple(sorted(names))


def learn_alias(label, room, *, account):
    if isinstance(label,str) and 0 < len(label) <= 24 and account:
        with _learned_lock:
            _learned.setdefault((account,room or ""),set()).add(label)


def reset_learned_aliases():
    with _learned_lock:
        _learned.clear()


def bot_names(members, room, aliases=()):
    """机器人可能被叫到的名字：微信昵称、群昵称、配置别名、本次运行学到的标签。"""
    names = [*(aliases or ()), "A姐", "A哥"]
    for getter, args in (("wechat_name", (members.account,)), ("display_name", (members.account, room))):
        try:
            name = getattr(members, getter)(*args)
        except Exception:  # 读不到昵称（或成员目录没有这个方法）不影响艾特判定
            name = None
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    names.extend(learned_aliases(room,account=members.account))
    return tuple(dict.fromkeys(names))


def at_source(message, members, aliases=()):
    """这条消息是不是在叫机器人：返回 ``structural`` / ``quote`` / ``typed``，不是则 None。

    结构化艾特时顺带学习可见标签：只有恰好一个 ``@标签`` 时才能确定那是机器人的名字。
    """
    data = message.data or {}
    account = getattr(members, "account", None)
    if not isinstance(account, str) or not account:
        return None
    if data.get("is_at_self") and account in data.get("at_members", ()):
        # Only a single recipient and a single displayed label can teach identity.
        # A group @ is never proof of which nickname is ours, regardless of order.
        if set(data["at_members"]) == {account}:
            labels = visible_at_labels(message.text)
            if len(labels) == 1:
                learn_alias(labels[0], message.chat_id, account=account)
        return "structural"
    quote = data.get("quote") or {}
    if account in (quote.get("chatusr"), quote.get("fromusr")):
        return "quote"
    if data.get("at_members") and account not in data["at_members"]:
        return None
    text = message.text or ""
    if "@" in text and typed_at(text, bot_names(members, message.chat_id, aliases)):
        return "typed"
    return None


def addressed_elsewhere(message):
    """调用方先排除叫机器人的消息；剩下的艾特与引用按对别人说处理。"""
    return bool(message.data.get("at_members") or message.data.get("quote") or
                _VISIBLE_AT.search(message.text) or message.text.lstrip().startswith("@"))
