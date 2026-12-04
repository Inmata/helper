"""TypeSafe Jev 判断接口：批量提交 noul 题目或单道 choice 题取概率，不记录密钥或题目正文。"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from .deadline_http import build_deadline_opener
from .reply_measure import model_call, usage_metadata

DEFAULT_MODEL = "typesafe/jev-latest"
MAX_QUESTIONS = 64
CHOICE_SUM_TOLERANCE = 0.05
MAX_RESPONSE_BYTES = 1024 * 1024
CHUNK_SIZE = 64 * 1024


_opener = build_deadline_opener()


def urlopen(request, timeout):
    """模块内的 ``urlopen``：整次请求受 timeout 硬截止、不跟随重定向；便于测试替换。"""
    return _opener.open(request, timeout=timeout)


def _read_within(response, deadline):
    """按总截止时间分块读响应体。

    ``urlopen`` 的 timeout 只约束单次 socket 读，服务端小口慢发时会不断重置；
    每读一块前把套接字读超时收窄到剩余时间，超过截止时间抛 ``TimeoutError``。
    """
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    read = getattr(response, "read1", None) or response.read
    raw = bytearray()
    while len(raw) <= MAX_RESPONSE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Jev 读取超时")
        if sock is not None:
            try:
                sock.settimeout(remaining)
            except (OSError, ValueError):
                pass
        chunk = read(CHUNK_SIZE)
        if not chunk:
            break
        raw.extend(chunk)
    return bytes(raw)


class JevError(RuntimeError):
    pass


class JevAuthError(JevError):
    """密钥或模型配置问题：重试没有意义。"""


class JevFormatError(JevError):
    """响应不符合约定结构。"""


class JevClient:
    """独立可复用的 Jev 客户端；配置缺省时复用主模型的 base_url 与 api_key。"""

    def __init__(self, options, *, fallback=None):
        if not isinstance(options, dict):
            raise ValueError("Jev 配置必须是 JSON 对象")
        fallback = fallback if isinstance(fallback, dict) else {}
        base_url = options.get("base_url", fallback.get("base_url", ""))
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("Jev base_url 不能为空")
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Jev base_url 应为不含认证信息的 HTTP(S) 地址")
        if parsed.scheme == "http" and (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("非本机地址的 Jev base_url 必须使用 HTTPS")
        self.model = options.get("model", DEFAULT_MODEL)
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Jev model 不能为空")
        self._api_key = options.get("api_key", fallback.get("api_key", ""))
        if not isinstance(self._api_key, str) or not self._api_key.strip():
            raise ValueError("Jev 缺少 api_key")
        self.timeout = options.get("timeout_seconds", 30)
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or not 1 <= self.timeout <= 120:
            raise ValueError("Jev timeout_seconds 应为 1–120 秒")

    @classmethod
    def from_file(cls, path):
        """从大模型配置文件读取：可选的 "jev" 段优先，缺省项取主模型配置。"""
        options = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(options, dict):
            raise ValueError("大模型配置必须是 JSON 对象")
        section = options.get("jev", {})
        return cls(section if isinstance(section, dict) else {}, fallback=options)

    def noul(self, state, questions, *, timeout=None):
        """questions 为 [{"instructions", "true", "false"}]；按顺序返回每题为真的概率。

        ``timeout`` 是调用方剩余的时间，只能缩短配置的超时。
        """
        if not isinstance(state, dict):
            raise ValueError("Jev state 必须是对象")
        if not isinstance(questions, (list, tuple)) or not 1 <= len(questions) <= MAX_QUESTIONS:
            raise ValueError(f"Jev 题目数量应为 1–{MAX_QUESTIONS}")
        payload = {}
        for index, question in enumerate(questions):
            if not all(isinstance(question.get(key), str) and question[key].strip()
                       for key in ("instructions", "true", "false")):
                raise ValueError("Jev 题目需要 instructions 与 true/false 判据")
            payload[f"q{index}"] = {"type": "noul", "instructions": question["instructions"],
                                    "criteria": {"true": question["true"], "false": question["false"]}}
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Jev timeout 应为正数秒")
        answers = self._post({"model": self.model, "state": state, "questions": payload},
                             timeout=self.timeout if timeout is None else min(self.timeout, timeout))
        result = []
        for index in range(len(questions)):
            try:
                value = answers[f"q{index}"]["noul"]
            except (KeyError, TypeError):
                raise JevFormatError("Jev 响应缺少题目结果") from None
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise JevFormatError("Jev 返回的概率无效")
            result.append(float(value))
        return result

    def choice(self, state, instructions, criteria, *, timeout=None):
        """单道 choice 题：criteria 为 {选项 id: 判据}；返回 {选项 id: 概率}，只含已声明的选项。

        已声明的选项必须全部给出且概率之和约为 1，否则视为格式错误。
        """
        return self.choices(state, {"q0": (instructions, criteria)}, timeout=timeout)["q0"]

    def choices(self, state, questions, *, timeout=None):
        """在同一份事实上一并判断多个对象，保留每题的候选分布。"""
        if not isinstance(state, dict):
            raise ValueError("Jev state 必须是对象")
        if not 1 <= len(questions) <= MAX_QUESTIONS:
            raise ValueError("Jev choice 题数超出范围")
        payload = {}
        for key, (instructions, criteria) in questions.items():
            if not isinstance(instructions, str) or not instructions.strip():
                raise ValueError("Jev choice 需要 instructions")
            if (not isinstance(criteria, dict) or not 2 <= len(criteria) <= MAX_QUESTIONS or
                    not all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                            for k, v in criteria.items())):
                raise ValueError(f"Jev choice 选项应为 2–{MAX_QUESTIONS} 个非空判据")
            payload[key] = {"type": "choice", "instructions": instructions, "criteria": criteria}
        answers = self._post({"model": self.model, "state": state, "questions": payload}, timeout=timeout)
        return {key: self._choice_result(answers, key, q["criteria"]) for key, q in payload.items()}

    @staticmethod
    def _choice_result(answers, key, criteria):
        try:
            probabilities = answers[key]["probabilities"]
        except (KeyError, TypeError):
            raise JevFormatError("Jev 响应缺少选项概率") from None
        if not isinstance(probabilities, dict):
            raise JevFormatError("Jev 返回的选项概率无效")
        result = {}
        for key in criteria:
            value = probabilities.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise JevFormatError("Jev 返回的概率无效或缺少选项")
            result[key] = float(value)
        if abs(sum(result.values()) - 1) > CHOICE_SUM_TOLERANCE:
            raise JevFormatError("Jev 返回的选项概率之和不为 1")
        return result

    def _post(self, payload, *, timeout=None):
        timeout = self.timeout if timeout is None else timeout
        from .reply_budget import remaining
        timeout = remaining(timeout, kind="jev")
        with model_call(urlsplit(self.base_url).hostname, payload.get("model", DEFAULT_MODEL),
                        format="jev", timeout_ms=round(timeout * 1000)) as evidence:
            return self._request(payload, timeout, evidence)

    def _request(self, payload, timeout, evidence):
        deadline = time.monotonic() + timeout
        request = Request(self.base_url + "/systemone",
                          data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Authorization": "Bearer " + self._api_key,
                                   "Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = _read_within(response, deadline)
        except HTTPError as error:
            # 不输出响应正文或请求头，避免服务器错误回显密钥。
            if error.code in (401, 403):
                raise JevAuthError(f"Jev 接口 HTTP {error.code}；请核对密钥与模型配置") from None
            raise JevError(f"Jev 接口 HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError):
            raise JevError("Jev 连接失败或超时") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise JevError("Jev 响应过大")
        try:
            result = json.loads(raw)
            evidence.update(usage_metadata(result))
            answers = result["answers"]
        except (ValueError, KeyError, TypeError):
            raise JevFormatError("Jev 响应不是约定的 JSON") from None
        if not isinstance(answers, dict):
            raise JevFormatError("Jev 响应缺少 answers")
        return answers
