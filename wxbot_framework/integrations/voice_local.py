"""在独立的 Python 3.12 进程中运行本地 GPT-SoVITS 音色。"""
from io import BytesIO
import json
import logging
from pathlib import Path
from queue import Empty, Queue
import re
import struct
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic

_LENGTH = struct.Struct("<I")
_READY = b"READY\n"
_WARMUP_TIMEOUT = 180
_SYNTHESIS_TIMEOUT = 50
_RUNTIME = Path(__file__).resolve().parents[2] / ".runtime/voice-xuanshen"
_SPEAKERS = {"阿梓": "Azusa", "炫神": "XuanShen", "星瞳": "XingTong", "七海": "Nana7mi",
             "东雪莲": "Azuma", "永雏塔菲": "Taffy", "电棍": "otto", "孙笑川": "sun",
             "张顺飞": "ZhangShunFei"}
_PYTHON = _RUNTIME / "venv/Scripts/python.exe"
_log = logging.getLogger(__name__)


class LocalVoice:
    def __init__(self, voice):
        self._lock = Lock()
        self._responses = Queue()
        self._ready = Event()
        self._initialized = False
        self._started = monotonic()
        self._response_deadline = None
        self._pending_request = None
        self._worker_event = None
        self._process = subprocess.Popen(
            [str(_PYTHON), "-u", "-X", "utf8", __file__, voice],
            cwd=_RUNTIME, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        Thread(target=self._read_responses, name="LocalVoice", daemon=True).start()
        self._diagnostics = Thread(target=self._read_diagnostics, name="LocalVoice.log", daemon=True)
        self._diagnostics.start()

    @staticmethod
    def available_voices():
        if not _PYTHON.is_file():
            return ()
        return tuple(name for name, folder in _SPEAKERS.items() if all(
            (_RUNTIME / "speakers" / folder / file).is_file()
            for file in ("config.json", "ref.wav", "gpt.ckpt", "sovits.pth")))

    def _read_responses(self):
        try:
            with self._process.stdout as wire:
                ready = wire.read(len(_READY))
                self._initialized = ready == _READY
                self._ready.set()
                if not self._initialized:
                    _log.warning("语音进程握手失败 launcher_pid=%s returncode=%s prefix=%r",
                                 self._process.pid, self._process.poll(), ready)
                    return
                while header := wire.read(_LENGTH.size):
                    size, = _LENGTH.unpack(header)
                    self._responses.put(wire.read(size))
        finally:
            self._ready.set()
            self._responses.put(None)

    def _read_diagnostics(self):
        from .voice_trace import WORKER_LOG, log_voice_record

        with self._process.stderr as pipe:
            for raw in pipe:
                line = raw.decode("utf-8", "replace").rstrip()
                if line.startswith(WORKER_LOG):
                    try:
                        record = json.loads(line[len(WORKER_LOG):])
                    except ValueError:
                        _log.warning("语音进程日志不完整 pid=%s", self._process.pid)
                        continue
                    self._worker_event = record
                    log_voice_record(_log, record)
                elif line:
                    last = self._worker_event or {}
                    _log.info("语音进程 pid=%s 请求=%s 阶段=%s %s",
                              last.get("pid", self._process.pid), last.get("request"), last.get("stage"), line)

    @property
    def ready(self):
        return self._ready.is_set() and self._initialized

    @property
    def warming_up(self):
        return not self._ready.is_set() and monotonic() - self._started < _WARMUP_TIMEOUT

    def wait_ready(self):
        """等待启动预热完成；这段等待不占单句合成的 50 秒预算。"""
        from .reply_budget import remaining, ReplyExpired
        warmup_left = max(0, self._started + _WARMUP_TIMEOUT - monotonic())
        wait = remaining(warmup_left)
        if not self._ready.wait(timeout=wait):
            if wait < warmup_left:
                raise ReplyExpired("本轮等候预热的时间已用完")
            self.close()
            raise TimeoutError("本地音色预热超时")
        if not self._initialized:
            raise OSError("本地音色在预热完成前退出")

    def synthesize(self, voice, text):
        from .voice_trace import ACTIVE_VOICE, parent_trace

        trace = ACTIVE_VOICE.get() or parent_trace(_log)
        with trace.phase("本地合成", voice=voice, chars=len(text), launcher_pid=self._process.pid):
            with self._lock:
                with trace.phase("子进程预热等待"):
                    self.wait_ready()
                if self._response_deadline is not None:
                    # 管道按顺序返回，先取走已回退请求的迟到音频。
                    with trace.phase("回收上次音频", previous_request=self._pending_request):
                        self._receive(trace)
                self._process.stdin.write(f"{voice}|{trace.request_id}\t{text}\n".encode("utf-8"))
                self._process.stdin.flush()
                self._pending_request = trace.request_id
                self._response_deadline = monotonic() + _SYNTHESIS_TIMEOUT
                with trace.phase("等待合成进程返回"):
                    return self._receive(trace)

    def _receive(self, trace):
        from .reply_budget import remaining, ReplyExpired
        synthesis_left = max(0, self._response_deadline - monotonic())
        wait = remaining(synthesis_left)
        try:
            audio = self._responses.get(timeout=wait)
        except Empty:
            trace.event("合成等待届满", launcher_pid=self._process.pid, pending_request=self._pending_request,
                        worker_last=self._worker_event, timeout="回复预算" if wait < synthesis_left else "合成")
            if wait < synthesis_left:
                raise ReplyExpired("本轮等候语音的时间已用完") from None
            self.close()
            raise TimeoutError("本地语音合成超时") from None
        self._response_deadline = None
        self._pending_request = None
        if audio is None:
            raise OSError("本地语音合成没有返回音频")
        return audio or None

    def close(self):
        if self._process.poll() is None:
            self._process.terminate()
        self._process.wait()
        self._process.stdin.close()
        self._diagnostics.join(timeout=1)


_KANA = re.compile(r"[ぁ-ゖァ-ヺーｦ-ﾟ]")
_SCRIPT = re.compile(r"(?P<english>[A-Za-z]+)|[㐀-鿿々ぁ-ヺーｦ-ﾟ]+")
_EN_PUNCTUATION = str.maketrans("，。！？；：、’", ",.!?;:,'")


def _xingtong_passages(text):
    """按标点判断汉字读音。带假名的短句里，汉字随假名按日语读。"""
    passages = []
    language = None
    offset = start = 0
    for clause in re.split(r"(?<=[，,。.!！?？；;：:、\n「」『』])", text):
        cjk = "ja" if _KANA.search(clause) else "zh"
        for index, match in enumerate(_SCRIPT.finditer(clause)):
            current = "en" if match.lastgroup == "english" else cjk
            if language and current != language:
                boundary = offset + (match.start() if index else 0)
                passages.append((language, text[start:boundary]))
                start = boundary
            language = current
        offset += len(clause)
    if text:
        passages.append((language or "zh", text[start:]))
    return passages


def _voice_samples(model, voice, text):
    import numpy as np
    import torch

    passages = _xingtong_passages(text) if voice == "星瞳" else [("zh", text)]
    max_seconds = 2 + len(text) / 4
    rate = model.sampling_rate
    for attempt in range(2):
        chunks = []
        for language, fragment in passages:
            fragment = fragment.strip()
            seeds = (7, 11)
            if language == "en":
                fragment = fragment.translate(_EN_PUNCTUATION)
                seeds = (11, 42)
            torch.manual_seed(seeds[attempt])
            # 星瞳起音前可有约 9.7 秒静音。解码器每秒 25 个 token，上限配置按 50 换算。
            decode_seconds = 2 + len(fragment) / 4 + 10
            model.t2s_max_sec = decode_seconds / 2
            samples = model.predict(fragment, text_language=language, top_k=5)
            if len(samples) > decode_seconds * rate:
                break  # 达到解码上限的片段可能没念完，整句重试。
            chunks.append(_trim_leading_silence(samples, rate))
        else:
            if chunks and sum(map(len, chunks)) <= max_seconds * rate:
                return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)


class _DecodeLimitReached(Exception):
    pass


def _xingtong_samples(model, text, trace):
    import numpy as np

    max_samples = int((2 + len(text) / 4) * model.sampling_rate)
    chunks = []
    alternatives = []
    for segment, (language, fragment) in enumerate(_xingtong_passages(text), 1):
        fragment = fragment.strip()
        if language == "en":
            fragment = fragment.translate(_EN_PUNCTUATION)
        if not fragment:
            continue
        candidates = _xingtong_candidates(model, fragment, language, segment, trace)
        audio = next(candidates, None)
        if audio is None:
            trace.event("片段合成失败", segment=segment)
            return None
        chunks.append(audio)
        alternatives.append(candidates)
    total = sum(map(len, chunks))
    if total > max_samples:
        trace.event("成品超长", samples=total, limit_samples=max_samples)
        for index in sorted(range(len(chunks)), key=lambda i: len(chunks[i]), reverse=True):
            for audio in alternatives[index]:
                saved = len(chunks[index]) - len(audio)
                if saved > 0:
                    chunks[index] = audio
                    total -= saved
                    if total <= max_samples:
                        break
            if total <= max_samples:
                break
    if chunks and total <= max_samples:
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
    return None


def _xingtong_candidates(model, text, language, segment, trace):
    seeds = (11, 42) if language == "en" else (7, 11)
    seconds = 2 + len(text) / 4
    longer = []
    for seed in seeds:
        audio, hit_limit = _xingtong_attempt(model, text, language, segment, seed, seconds, trace)
        if hit_limit:
            longer.append(seed)
        elif len(audio):
            yield audio
    # 只延长触及令牌上限的采样。星瞳确有接近十秒的有效前导静音。
    for seed in longer:
        audio, hit_limit = _xingtong_attempt(model, text, language, segment, seed, seconds + 10, trace)
        if not hit_limit and len(audio):
            yield audio


def _xingtong_attempt(model, text, language, segment, seed, seconds, trace):
    import torch

    details = dict(segment=segment, language=language, chars=len(text), seed=seed, token_limit=int(seconds * 25))
    try:
        with trace.phase("星瞳片段尝试", **details):
            torch.manual_seed(seed)
            model.t2s_max_sec = seconds / 2
            audio = model.predict(text, text_language=language, top_k=5)
            trimmed = _trim_leading_silence(audio, model.sampling_rate)
            trace.event("片段音频", raw_samples=len(audio), audible_samples=len(trimmed), **details)
            return trimmed, False
    except _DecodeLimitReached:
        trace.event("重试片段", reason="没有自然结束", **details)
        return None, True


def _instrument_model(model, *, xingtong, phase, event):
    _measure_call(model, "get_cleaned_text_final", "文本转音素", phase)
    _measure_call(model, "get_bert_final", "文本特征", phase)
    _measure_call(model.ssl_model.model, "forward", "参考语音特征", phase)
    _measure_call(model.vq_model, "extract_latent", "参考音色编码", phase)
    _measure_call(model.vq_model, "decode", "生成波形", phase)
    decoder = model.t2s_model
    original = decoder.infer_panel

    def decode(*args, **options):
        from time import process_time, thread_time

        limit = options["early_stop_num"]
        last_log = monotonic()
        last_cpu = process_time()
        last_thread_cpu = thread_time()
        step_start = last_log
        slowest = 0.0
        iterations = 0

        def progress(_, __):
            nonlocal iterations, last_log, last_cpu, last_thread_cpu, step_start, slowest
            now = monotonic()
            slowest = max(slowest, now - step_start)
            step_start = now
            iterations += 1
            if now - last_log >= 2:
                cpu = process_time()
                thread_cpu = thread_time()
                event("令牌进度", stage="生成语音令牌", step=iterations, longest_step_ms=int(slowest * 1000),
                      window_ms=int((now - last_log) * 1000), cpu_ms=int((cpu - last_cpu) * 1000),
                      thread_cpu_ms=int((thread_cpu - last_thread_cpu) * 1000))
                last_log, last_cpu, last_thread_cpu, slowest = now, cpu, thread_cpu, 0.0

        with phase("生成语音令牌", token_limit=int(limit)):
            hook = decoder.h.register_forward_pre_hook(progress)
            try:
                tokens, steps = original(*args, **options)
            finally:
                hook.remove()
            hit_limit = steps > limit >= 0 or steps >= 1499
            event("令牌结束", stage="生成语音令牌", steps=steps, token_limit=int(limit),
                  stop="上限" if hit_limit else "自然结束")
            if xingtong and hit_limit:
                # 被硬截断的令牌序列可能漏读。让采样控制重试，别花时间把它合成为波形。
                raise _DecodeLimitReached
            return tokens, steps

    decoder.infer_panel = decode


def _measure_call(owner, name, stage, phase):
    original = getattr(owner, name)

    def measured(*args, **options):
        with phase(stage):
            return original(*args, **options)

    setattr(owner, name, measured)


def _trim_leading_silence(samples, rate):
    import numpy as np

    frame = rate // 50
    blocks = samples[:len(samples) // frame * frame].reshape(-1, frame)
    rms = np.sqrt(np.square(blocks).mean(axis=1))
    onset = np.flatnonzero(rms >= max(0.001, rms.max(initial=0) * 0.02))
    # 开头保留 80 毫秒，避免弱起音紧贴切口。
    return samples[max(0, int(onset[0]) - 4) * frame:] if len(onset) else samples


def _worker():
    import os
    from voice_trace import voice_event, voice_phase, worker_trace

    root = Path.cwd()
    sys.path[:0] = [str(root / "deps-zh"), str(root / "parrots-src")]
    os.environ["NLTK_DATA"] = str(root / "nltk-data")
    os.environ["NUMBA_CACHE_DIR"] = str(root / "numba-cache")
    wire = sys.stdout.buffer
    sys.stdout = sys.stderr
    started = monotonic()
    with worker_trace(f"warmup-{os.getpid()}") as trace, trace.phase("子进程启动", voice=sys.argv[1]):
        with trace.phase("导入音频库"):
            import soundfile
            from scipy.signal import resample_poly
        with trace.phase("导入 PyTorch"):
            import torch
        with trace.phase("导入合成库"):
            from parrots import TextToSpeech, set_log_level, tts as library
        set_log_level("WARNING")
        _measure_call(library.librosa, "load", "读取参考音频", voice_phase)
        _measure_call(library, "get_spepc", "参考频谱", voice_phase)

        def load_voice(voice):
            with voice_phase("加载模型", voice=voice):
                loaded = TextToSpeech(
                    bert_model_path=str(root / "parrots-chinese-roberta-wwm-ext-large"),
                    hubert_model_path=str(root / "parrots-chinese-hubert-base"),
                    speaker_model_path=str(root / "speakers"), speaker_name=_SPEAKERS[voice],
                    device="cuda", half=True, ensure_nltk=False,
                )
                _instrument_model(loaded, xingtong=voice == "星瞳", phase=voice_phase, event=voice_event)
                return loaded

        def render(model, voice, text, trace):
            with torch.inference_mode():
                if voice == "星瞳":
                    return _xingtong_samples(model, text, trace)
                return _voice_samples(model, voice, text)

        current = sys.argv[1]
        model = load_voice(current)
        with trace.phase("运行预热句"):
            render(model, current, "大家好。", trace)
        trace.event("本地音色已就绪", voice=current)
        print(f"本地音色已预热：{current}，{monotonic() - started:.2f} 秒", file=sys.stderr, flush=True)
        wire.write(_READY)
        wire.flush()
    for line in sys.stdin.buffer:
        header, text = line.decode("utf-8").split("\t", 1)
        voice, _, request = header.partition("|")
        text = text.strip()
        with worker_trace(request or f"worker-{os.getpid()}") as trace, trace.phase(
            "子进程合成", voice=voice, chars=len(text),
        ):
            if voice != current:
                model = None
                model = load_voice(voice)
                current = voice
            samples = render(model, voice, text, trace)
            if samples is None:
                trace.event("合成结果", outcome="没有完整音频", wav_bytes=0)
                wire.write(_LENGTH.pack(0))
                wire.flush()
                continue
            with trace.phase("写入 WAV"):
                wav = BytesIO()
                samples = resample_poly(samples, 16000, model.sampling_rate)
                soundfile.write(wav, samples, 16000, format="WAV", subtype="PCM_16")
                data = wav.getbuffer()
            with trace.phase("返回 WAV", wav_bytes=len(data), audio_ms=len(samples) * 1000 // 16000):
                wire.write(_LENGTH.pack(len(data)))
                wire.write(data)
                wire.flush()


if __name__ == "__main__":
    _worker()
