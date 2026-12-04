"""为本地验收保留同一请求的时间、交付状态与模型用量。"""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
from time import monotonic_ns, time_ns
from uuid import uuid4


_log = logging.getLogger(__name__)
DELIVERY_PURPOSE = ContextVar("reply_delivery_purpose", default="answer")
_TOKEN_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "cached_tokens", "cache_creation_tokens", "cache_write_tokens",
    "reasoning_tokens", "promptTokenCount", "candidatesTokenCount", "cachedContentTokenCount", "thoughtsTokenCount",
)
_TOKEN_DETAILS = ("prompt_tokens_details", "input_tokens_details", "completion_tokens_details", "output_tokens_details")


def emit(kind, *, source_id=None, **fields):
    from .reply_budget import CURRENT

    if not _log.isEnabledFor(logging.INFO):
        return
    budget = CURRENT.get()
    if source_id is None and budget is not None:
        source_id = budget.source_id
    record = dict(kind=kind, mono_ns=monotonic_ns(), utc_ns=time_ns(), source_id=source_id, **fields)
    _log.info("回复性能 %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def usage_metadata(payload):
    """只取供应商读数和响应标识，避免记录正文、输入及响应扩展字段。"""
    if not isinstance(payload, dict):
        return {}
    record = {name: payload[key] for key, name in (("id", "response_id"), ("model", "response_model"))
              if isinstance(payload.get(key), str)}
    for key in ("usage", "usageMetadata"):
        values = payload.get(key)
        if not isinstance(values, dict):
            continue
        safe = {field: values[field] for field in _TOKEN_FIELDS if type(values.get(field)) is int}
        for field in _TOKEN_DETAILS:
            details = values.get(field)
            if isinstance(details, dict):
                safe[field] = {name: details[name] for name in _TOKEN_FIELDS if type(details.get(name)) is int}
        record[key] = safe
    return record


@contextmanager
def model_call(provider, model, **fields):
    from .reply_budget import CURRENT

    budget = CURRENT.get()
    start_ns = monotonic_ns()
    call_id = uuid4().hex
    details = dict(provider=provider, model=model, call_id=call_id, start_ns=start_ns,
                   purpose=budget.stage if budget is not None else None, **fields)
    result = {}
    error = None
    emit("model_start", **details)
    try:
        yield result
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        emit("model", **details, **result, error=error)
