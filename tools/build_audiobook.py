#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IndexTTS 2.5 有声书分段合成脚本

服务端（desktop_webui.py）本身已经解决了「按标点智能分段 + 段间停顿 + 长文本处理」，
但它一次请求只能用一个音色，且没有断点续跑、内容幂等和时间轴输出。
本脚本负责这四件事：多角色调度、幂等续跑、失败重试、拼接与 SRT 时间轴。

剧本格式（与 WebUI 的「多角色 / 批量」完全一致）：
    角色|台词|语言|时长系数|情感
    旁白|春江潮水连海平。|ZH|1.0
    林黛玉|这诗稿，我留着还有什么用？|ZH|1.15
后三个字段可省略，省略时用默认值。以 # 开头的行是注释，空行忽略。
也接受纯文本（不含 | 的行整体作为默认角色的台词）。

用法示例：
    # 只检查剧本解析结果和音色是否齐备，不生成
    python build_audiobook.py chapter_01.txt --check

    # 正式合成（自动跳过已完成片段，中断后重跑即为续跑）
    python build_audiobook.py chapter_01.txt -o outputs/chapter_01

    # 全部重新生成
    python build_audiobook.py chapter_01.txt -o outputs/chapter_01 --force
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from array import array
from dataclasses import dataclass, field
from pathlib import Path

SCRIPT_VERSION = 2
DEFAULT_API = "http://127.0.0.1:7860"
DEFAULT_KEY = os.environ.get("T8STAR_INDEXTTS_API_KEY", "")
SUPPORTED_LANGS = {"ZH", "EN", "JA", "ES", "AR"}

# 让进度行与错误行按真实顺序输出（否则 stdout 缓冲会让 ERROR 跑到最前面）
try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass

# 影响产出音频的参数。任何一项变化都会让旧片段失效、触发重新生成。
# 改动合成参数后请同步提升 SCRIPT_VERSION，避免复用到不适配的旧音频。
AUDIO_PARAMS = {
    "seed_base": 0,
    "temperature": 0.8,
    "top_p": 0.8,
    "top_k": 30,
    "num_beams": 3,
    "repetition_penalty": 10.0,
    "diffusion_steps": 25,
    "max_mel_tokens": 1500,
    "max_text_tokens": 120,
    "text_normalization": True,
    "postprocess_preset": "off",
    "postprocess_strength": 1.0,
    "emotion_strength": 0.65,
}

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".flv", ".webm"}


# ----------------------------------------------------------------------------- 剧本解析


PAUSE_MARKER_RE = re.compile(
    r"(?:<|\[)\s*(?:pause|停顿)\s*(?:=|:)\s*[^>\]]*(?:>|\])", re.IGNORECASE
)

# IndexTTS 2.5 的八维情感顺序（与 context_emotion.EMOTION_ORDER 一致）
EMOTION_ORDER = ("happy", "angry", "sad", "afraid",
                 "disgusted", "melancholic", "surprised", "calm")
EMOTION_ALIASES = {
    "喜": 0, "高兴": 0, "happy": 0,
    "怒": 1, "愤怒": 1, "angry": 1,
    "哀": 2, "悲伤": 2, "sad": 2,
    "惧": 3, "恐惧": 3, "afraid": 3,
    "厌恶": 4, "反感": 4, "disgusted": 4,
    "低落": 5, "melancholic": 5,
    "惊喜": 6, "惊讶": 6, "surprised": 6,
    "平静": 7, "自然": 7, "calm": 7,
}


def parse_emotion_field(raw: str, where: str) -> list[float] | None:
    """把情感字段解析成八维向量。

    支持两种写法：
        关键词： 哀0.8;低落0.6        （未写数值则记为 1.0）
        向量：   [0,0,0.8,0,0,0.6,0,0.1]
    返回 None 表示不指定，交给服务端沿用参考音频的情感。
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("["):
        try:
            values = json.loads(text)
        except json.JSONDecodeError:
            raise ScriptError(f"{where}：情感向量不是合法 JSON：{text}") from None
        if not isinstance(values, list) or len(values) != 8:
            raise ScriptError(f"{where}：情感向量必须正好 8 个数值")
        return [max(0.0, min(1.0, float(v))) for v in values]

    vector = [0.0] * 8
    for part in re.split(r"[;；,，]+", text):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^([^\d\.\s]+)\s*([\d.]*)$", part)
        if not match:
            raise ScriptError(f"{where}：无法识别的写法 {part!r}，应为 哀0.8 这样的形式")
        name, value = match.group(1).strip(), match.group(2)
        index = EMOTION_ALIASES.get(name.lower()) if name.isascii() else EMOTION_ALIASES.get(name)
        if index is None:
            raise ScriptError(
                f"{where}：未知情感 {name!r}，可用 {'/'.join(['喜','怒','哀','惧','厌恶','低落','惊喜','平静'])}"
            )
        strength = float(value) if value else 1.0
        if not 0.0 <= strength <= 1.0:
            raise ScriptError(f"{where}：情感强度必须在 0–1 之间，收到 {strength}")
        vector[index] = max(vector[index], strength)
    return vector if any(v > 0 for v in vector) else None


def strip_pause_markers(text: str) -> str:
    """去掉服务端的停顿标记，用于字幕与时间轴展示。

    标记本身要保留在发给 API 的文本里，由服务端解释成真实静音。
    """
    cleaned = PAUSE_MARKER_RE.sub("", text or "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


@dataclass
class Line:
    index: int                 # 原始行号（用于报错定位）
    role: str
    text: str
    language: str = "ZH"
    duration_factor: float = 1.0
    emotion: str = ""
    vector: list[float] | None = None   # 八维情感向量
    split_of: int | None = None   # 若由超长行切分而来，指向原始行号

    @property
    def speech_text(self) -> str:
        """送给 API 的文本：保留 [pause:1.2s] 等停顿标记。"""
        return self.text

    @property
    def display_text(self) -> str:
        """写进 SRT 的文本：去掉停顿标记（服务端支持 [pause:1s] 与 <pause=800ms>）。"""
        return strip_pause_markers(self.text)


class ScriptError(Exception):
    pass


def _as_factor(raw: str, where: str) -> float:
    if not raw:
        return 1.0
    try:
        value = float(raw)
    except ValueError:
        raise ScriptError(f"{where}：时长系数必须是数字，收到 {raw!r}") from None
    if not 0.5 <= value <= 2.0:
        raise ScriptError(f"{where}：时长系数必须在 0.5–2.0 之间，收到 {value}")
    return value


def _split_fields(line: str) -> list[str]:
    """按 | 切分（同时接受全角 ｜），支持 \\| 转义。"""
    parts, buffer, escaped = [], [], False
    for char in line:
        if escaped:
            buffer.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char in "|｜":
            parts.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
    parts.append("".join(buffer).strip())
    return parts


def _split_long_text(text: str, budget: int) -> list[str]:
    """把超长台词切开，避免一口气读完（排比句被赶着念）与 SRT 条目过长。

    两级切分：先按句末标点（。！？；），仍超长再按句内标点（，、：），
    最后才退化为硬切。旧的实现只在句末切，遇到「206 字一段」这种整段
    旁白会原样保留，排比句没有任何换气点。
    """
    if len(text) <= budget:
        return [text]

    sentences = re.findall(r"[^。！？!?；;\n]+[。！？!?；;]*", text)
    # 超长的句子再按逗号/顿号细分，标点保留在前一段末尾
    units: list[str] = []
    for s in sentences:
        if len(s) <= budget:
            units.append(s)
        else:
            units.extend(re.split(r"(?<=[，、,：:])", s))

    chunks: list[str] = []
    buffer = ""
    for u in units:
        if not u:
            continue
        if buffer and len(buffer) + len(u) > budget:
            chunks.append(buffer)
            buffer = u
        else:
            buffer += u
    if buffer.strip():
        chunks.append(buffer)

    result: list[str] = []
    for chunk in chunks:
        while len(chunk) > budget:      # 单句无标点，只能硬切
            result.append(chunk[:budget])
            chunk = chunk[budget:]
        if chunk.strip():
            result.append(chunk)
    return [c.strip() for c in result if c.strip()]


def _split_enumeration(text: str, items_per_chunk: int = 3, threshold: int = 5) -> list[str]:
    """把顿号列举句按项分组，给排比/列举留出换气点。

    「他看见森林、群星、动物、云朵、彩虹、岩石、野草、花团、小溪与河流。」
    一口气念完会显得赶，切成每组 3 项、组间停顿后就有列举的节奏。
    """
    if text.count("、") < threshold - 1:
        return [text]
    parts = text.split("、")
    chunks, buf = [], ""
    for i, part in enumerate(parts):
        piece = part + ("、" if i < len(parts) - 1 else "")
        buf += piece
        if (i + 1) % items_per_chunk == 0 and i < len(parts) - 1:
            chunks.append(buf)
            buf = ""
    if buf.strip():
        chunks.append(buf)
    return [c.strip() for c in chunks if c.strip()]


def parse_script(
    content: str,
    default_role: str = "旁白",
    default_language: str = "ZH",
    max_line_chars: int = 800,
) -> tuple[list[Line], list[str]]:
    raw = content.lstrip("\ufeff")
    lines: list[Line] = []
    warnings: list[str] = []

    for lineno, source in enumerate(raw.splitlines(), 1):
        stripped = source.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("//"):
            continue

        where = f"第 {lineno} 行"
        fields = _split_fields(stripped)

        if len(fields) >= 2:
            role, text = fields[0] or default_role, fields[1]
            language = (fields[2] if len(fields) >= 3 and fields[2] else default_language).upper()
            factor = _as_factor(fields[3] if len(fields) >= 4 else "", where)
            emotion = fields[4] if len(fields) >= 5 else ""
            vector = parse_emotion_field(emotion, where)
        else:
            role, text = default_role, stripped
            language, factor, emotion, vector = default_language.upper(), 1.0, "", None

        if not text.strip():
            warnings.append(f"{where}：台词为空，已跳过")
            continue
        if language not in SUPPORTED_LANGS:
            raise ScriptError(
                f"{where}：不支持的语言 {language}，可选 {'/'.join(sorted(SUPPORTED_LANGS))}"
            )

        pieces = _split_long_text(text, max_line_chars)
        # 列举/排比句（顿号多的）再按项分组，给每一项留换气，否则会被一口气念完
        pieces = [p for piece in pieces for p in _split_enumeration(piece)]
        if len(pieces) > 1:
            warnings.append(f"{where}：台词 {len(text)} 字，已切分为 {len(pieces)} 段")
        for piece in pieces:
            lines.append(
                Line(
                    index=lineno,
                    role=role,
                    text=piece,
                    language=language,
                    duration_factor=factor,
                    emotion=emotion,
                    vector=vector,
                    split_of=lineno if len(pieces) > 1 else None,
                )
            )

    if not lines:
        raise ScriptError("剧本为空：没有任何可合成的台词。")
    return lines, warnings


# ----------------------------------------------------------------------------- 幂等哈希


def line_fingerprint(line: Line, params: dict) -> str:
    """片段指纹。同样的台詞 + 音色 + 参数必然得到同一个值。"""
    payload = {
        "v": SCRIPT_VERSION,
        "role": line.role,
        "text": line.speech_text,
        "lang": line.language,
        "factor": round(line.duration_factor, 4),
        "emotion": [round(v, 3) for v in line.vector] if line.vector else None,
        **{k: params[k] for k in sorted(params)},
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------------------- API 调用


class ApiClient:
    def __init__(self, base: str, key: str, timeout: float = 600.0):
        self.base = base.rstrip("/")
        self.key = key
        self.timeout = timeout

    def _request(self, path: str, payload: dict | None = None, method: str = "POST",
                 timeout: float | None = None) -> tuple[int, bytes, dict]:
        url = f"{self.base}{path}"
        data = None
        headers = {"Authorization": f"Bearer {self.key}"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers or {})

    def health(self) -> dict:
        status, body, _ = self._request("/health", method="GET", timeout=10)
        if status != 200:
            raise RuntimeError(f"健康检查失败，HTTP {status}")
        return json.loads(body.decode("utf-8"))

    def voices(self) -> list[str]:
        status, body, _ = self._request("/v1/audio/voices", method="GET", timeout=20)
        if status != 200:
            raise RuntimeError(f"读取音色库失败，HTTP {status}")
        data = json.loads(body.decode("utf-8"))
        names = []
        for item in data.get("data") or []:
            if isinstance(item, dict):
                name = item.get("name") or item.get("id") or ""
            else:
                name = str(item)
            if name:
                names.append(name)
        return names

    def speech(self, payload: dict) -> tuple[bytes, float | None]:
        status, body, headers = self._request("/api/v1/speech", payload=payload)
        if status != 200:
            detail = body.decode("utf-8", "replace")[:400]
            raise ApiError(status, detail)
        duration = None
        raw_duration = headers.get("X-T8-Duration-Seconds")
        if raw_duration:
            try:
                duration = float(raw_duration)
            except ValueError:
                duration = None
        return body, duration


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


# ----------------------------------------------------------------------------- 音频处理


def wav_info(data: bytes) -> tuple[int, int, int]:
    """返回 (采样率, 声道数, 位深)，不依赖外部库。"""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("返回内容不是合法的 WAV")
    pos = 12
    channels = rate = bits = 0
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        if chunk_id == b"fmt ":
            channels = int.from_bytes(data[pos + 10:pos + 12], "little")
            rate = int.from_bytes(data[pos + 12:pos + 16], "little")
            bits = int.from_bytes(data[pos + 22:pos + 24], "little")
        if chunk_id == b"data":
            break
        pos += 8 + size + (size & 1)
    if not rate:
        raise ValueError("WAV 缺少 fmt 块")
    return rate, channels or 1, bits or 16


def wav_pcm(data: bytes) -> array:
    """取出 data 块的 PCM 样本（16 bit 小端）。"""
    if len(data) < 44:
        raise ValueError("WAV 过短")
    pos, size = 12, 0
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        chunk_size = int.from_bytes(data[pos + 4:pos + 8], "little")
        if chunk_id == b"data":
            size = chunk_size
            pos += 8
            break
        pos += 8 + chunk_size + (chunk_size & 1)
    samples = array("h")
    samples.frombytes(data[pos:pos + size - (size % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def write_wav(path: Path, samples: array, rate: int, channels: int) -> None:
    import wave

    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())


def srt_timestamp(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


# ----------------------------------------------------------------------------- 主流程


@dataclass
class Stats:
    total: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    audio_seconds: float = 0.0
    elapsed: float = 0.0
    failures: list[dict] = field(default_factory=list)


def load_manifest(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"segments": {}}


def save_manifest(path: Path, manifest: dict) -> None:
    manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def build_payload(line: Line, params: dict) -> dict:
    payload = {
        "model": "tts-1",
        "input": line.speech_text,
        "voice": line.role,
        "language": line.language,
        "response_format": "wav",
        "duration_factor": line.duration_factor,
        "text_normalization": params["text_normalization"],
        "postprocess_preset": params["postprocess_preset"],
        "postprocess_strength": params["postprocess_strength"],
        "temperature": params["temperature"],
        "top_p": params["top_p"],
        "top_k": params["top_k"],
        "num_beams": params["num_beams"],
        "repetition_penalty": params["repetition_penalty"],
        "diffusion_steps": params["diffusion_steps"],
        "max_mel_tokens": params["max_mel_tokens"],
        "max_text_tokens": params["max_text_tokens"],
        "emotion_mode": "inherit",
    }
    if line.vector:
        # 八维向量不需要 Qwen 情绪模型，8 GB 显存下也能用
        payload["emotion_mode"] = "vector"
        payload["emotion_vector"] = line.vector
        payload["emotion_strength"] = params["emotion_strength"]
    return payload


def run(args: argparse.Namespace) -> int:
    script_path = Path(args.input)
    if not script_path.exists():
        print(f"[ERROR] 找不到剧本文件：{script_path}", file=sys.stderr)
        return 2

    try:
        content = script_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        content = script_path.read_text(encoding="gb18030")

    try:
        lines, warnings = parse_script(
            content,
            default_role=args.default_role,
            default_language=args.default_language,
            max_line_chars=args.max_line_chars,
        )
    except ScriptError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    params = dict(AUDIO_PARAMS, seed_base=args.seed,
                  emotion_strength=args.emotion_strength)
    if args.postprocess_preset:
        params["postprocess_preset"] = args.postprocess_preset
    if args.num_beams:
        params["num_beams"] = args.num_beams
    if args.diffusion_steps:
        params["diffusion_steps"] = args.diffusion_steps

    out_dir = Path(args.output_dir) if args.output_dir else script_path.with_suffix("")
    seg_dir = out_dir / "segments"

    roles = sorted({line.role for line in lines})
    print(f"剧本：{script_path.name}")
    print(f"台词：{len(lines)} 段 | 角色：{len(roles)} 个（{'、'.join(roles)}）")
    for warning in warnings:
        print(f"  [WARN] {warning}")

    api = ApiClient(args.api, args.key, timeout=args.timeout)

    # ---- 连通性与音色校验
    if not args.offline_check:
        try:
            health = api.health()
        except Exception as exc:
            print(f"[ERROR] 连不上 API 服务（{args.api}）：{exc}", file=sys.stderr)
            print("        请先双击 start-indextts.cmd 启动服务。", file=sys.stderr)
            return 3
        model = health.get("model") or {}
        print(f"服务：{health.get('status')} | 模型已加载：{model.get('loaded')} "
              f"| 音色数：{health.get('voice_count')}")
        if not model.get("loaded"):
            print("[WARN] 模型尚未加载完成，首次生成会很慢。")

        try:
            available = set(api.voices())
        except Exception as exc:
            print(f"[ERROR] 读取音色库失败：{exc}", file=sys.stderr)
            return 3
        missing = [role for role in roles if role not in available]
        if missing:
            print(f"\n[ERROR] 音色库缺少以下角色：{'、'.join(missing)}", file=sys.stderr)
            print("        请先在 WebUI 的「角色音色库」里为这些角色保存参考音频。", file=sys.stderr)
            return 4
        print(f"音色：全部 {len(roles)} 个角色均已映射")

    if args.check:
        print("\n[检查模式] 剧本解析正常，未生成音频。")
        for line in lines[:5]:
            preview = line.display_text[:40]
            print(f"  {line.role:>8} | {line.language} | x{line.duration_factor} | {preview}")
        if len(lines) > 5:
            print(f"  ... 其余 {len(lines) - 5} 段")
        return 0

    # ---- 生成
    out_dir.mkdir(parents=True, exist_ok=True)
    seg_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest = load_manifest(manifest_path)
    records = manifest.setdefault("segments", {})

    if args.force:
        for key in list(records):
            records.pop(key, None)

    stats = Stats(total=len(lines))
    started = time.time()

    for position, line in enumerate(lines, 1):
        digest = line_fingerprint(line, params)
        key = f"{position:05d}-{digest}"
        target = seg_dir / f"{key}.wav"
        record = records.get(key)

        # 幂等跳过：指纹一致且文件仍有效
        if (record and record.get("status") == "done" and target.exists()
                and target.stat().st_size > 1024 and record.get("duration")):
            stats.skipped += 1
            stats.audio_seconds += float(record["duration"])
            print(f"[{position}/{len(lines)}] 跳过（已完成） {line.role} | {line.display_text[:22]}")
            continue

        payload = build_payload(line, params)
        payload["seed"] = (params["seed_base"] + position) & 0xFFFFFFFF

        attempt, error, duration = 0, "", None
        while attempt < args.retry:
            attempt += 1
            try:
                audio, duration = api.speech(payload)
                rate, channels, bits = wav_info(audio)
                if rate not in (22050, 24000, 44100, 48000):
                    print(f"  [WARN] 非常规采样率 {rate} Hz")
                target.write_bytes(audio)
                if duration is None:
                    duration = len(wav_pcm(audio)) / channels / rate
                records[key] = {
                    "index": position,
                    "source_line": line.index,
                    "role": line.role,
                    "text": line.text,
                    "language": line.language,
                    "duration_factor": line.duration_factor,
                    "emotion": line.emotion,
                    "fingerprint": digest,
                    "file": str(target.relative_to(out_dir)).replace("\\", "/"),
                    "duration": round(float(duration), 3),
                    "sample_rate": rate,
                    "channels": channels,
                    "status": "done",
                    "attempts": attempt,
                    "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                stats.done += 1
                stats.audio_seconds += float(duration)
                print(f"[{position}/{len(lines)}] 完成 {float(duration):5.2f}s  "
                      f"{line.role} | {line.display_text[:22]}")
                error = ""
                break
            except ApiError as exc:
                error = str(exc)
                fatal = 400 <= exc.status < 500 and exc.status not in (408, 429)
                if fatal and "emotion" in exc.detail.lower():
                    # 情绪向量不被接受时退回跟随参考音频，不让整段失败
                    payload["emotion_mode"] = "inherit"
                    payload.pop("emotion_vector", None)
                    payload.pop("emotion_strength", None)
                    print(f"  [WARN] 情感向量被拒，{line.role} 改用跟随音色模式重试")
                    continue
                if fatal:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                error = f"连接错误：{exc}"
            except ValueError as exc:
                error = f"音频无效：{exc}"

            if attempt < args.retry:
                wait = min(30, 2 ** attempt)
                print(f"  [重试 {attempt}/{args.retry - 1}] {error[:100]}（{wait}s 后）")
                time.sleep(wait)
                try:
                    api.health()
                except Exception:
                    print("[ERROR] 服务已不可达，中止。请检查 start-indextts.cmd 窗口。",
                          file=sys.stderr)
                    save_manifest(manifest_path, manifest)
                    return 5

        if error:
            stats.failed += 1
            stats.failures.append({"index": position, "role": line.role,
                                   "text": line.display_text[:60], "error": error[:200]})
            records[key] = {"index": position, "role": line.role, "fingerprint": digest,
                            "status": "failed", "error": error[:500], "attempts": attempt}
            print(f"[{position}/{len(lines)}] 失败 {line.role} | {error[:120]}")

        if position % 10 == 0 or position == len(lines):
            save_manifest(manifest_path, manifest)

    save_manifest(manifest_path, manifest)
    stats.elapsed = time.time() - started

    # ---- 拼接
    ready = []
    for position in range(1, len(lines) + 1):
        for key, record in records.items():
            if record.get("index") == position and record.get("status") == "done":
                path = out_dir / record["file"]
                if path.exists():
                    ready.append((position, record, path))
                break

    if not ready:
        print("\n[ERROR] 没有任何可用片段，未生成成品。", file=sys.stderr)
        return 6

    print(f"\n正在拼接 {len(ready)} 段音频…")
    rate = channels = None
    merged = array("h")
    timeline: list[dict] = []
    cursor = 0.0
    interval = args.interval_ms / 1000.0
    silence_cache: dict[tuple[int, int], array] = {}

    for position, record, path in ready:
        data = path.read_bytes()
        seg_rate, seg_channels, _ = wav_info(data)
        if rate is None:
            rate, channels = seg_rate, seg_channels
        elif (seg_rate, seg_channels) != (rate, channels):
            print(f"[ERROR] 片段采样格式不一致（{seg_rate}Hz/{seg_channels}ch vs "
                  f"{rate}Hz/{channels}ch），请用 --force 重新生成。", file=sys.stderr)
            return 7
        samples = wav_pcm(data)
        merged.extend(samples)
        duration = float(record.get("duration") or (len(samples) / channels / rate))
        timeline.append({
            "index": position,
            "role": record.get("role", ""),
            "text": strip_pause_markers(record.get("text", "")),
            "start": cursor,
            "end": cursor + duration,
        })
        cursor += duration
        if position != ready[-1][0] and interval > 0:
            gap_key = (int(rate), int(interval * 1000))
            gap = silence_cache.get(gap_key)
            if gap is None:
                gap = array("h", [0] * int(rate * interval) * channels)
                silence_cache[gap_key] = gap
            merged.extend(gap)
            cursor += interval

    audio_path = out_dir / f"{out_dir.name}.wav"
    write_wav(audio_path, merged, rate, channels)

    srt_lines = []
    for order, item in enumerate(timeline, 1):
        text = item["text"]
        if item["role"] and item["role"] != args.default_role:
            text = f"【{item['role']}】{text}"
        srt_lines.append(
            f"{order}\n{srt_timestamp(item['start'])} --> {srt_timestamp(item['end'])}\n{text}\n"
        )
    srt_path = out_dir / f"{out_dir.name}.srt"
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    timeline_path = out_dir / f"{out_dir.name}.timeline.json"
    timeline_path.write_text(json.dumps({
        "script": script_path.name,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "audio": audio_path.name,
        "sample_rate": rate,
        "channels": channels,
        "duration": round(cursor, 3),
        "interval_ms": args.interval_ms,
        "lines": timeline,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 汇总
    minutes, seconds = divmod(int(stats.audio_seconds), 60)
    print("\n" + "=" * 60)
    print(f"片段：{stats.total} 段 | 新生成 {stats.done} | 跳过 {stats.skipped} | 失败 {stats.failed}")
    print(f"音频：{minutes} 分 {seconds} 秒 | 耗时 {stats.elapsed / 60:.1f} 分钟 "
          f"| 速度 {stats.audio_seconds / max(stats.elapsed, 1):.2f}x 实时")
    print(f"成品：{audio_path}")
    print(f"字幕：{srt_path}")
    print(f"时间轴：{timeline_path}")
    print(f"清单：{manifest_path}")
    if stats.failures:
        print(f"\n失败 {len(stats.failures)} 段，重跑同一命令会只重试这些：")
        for item in stats.failures[:8]:
            print(f"  #{item['index']} {item['role']} | {item['text']} | {item['error'][:80]}")
        return 1
    print("全部完成。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="IndexTTS 2.5 有声书分段合成（多角色 / 幂等续跑 / SRT 时间轴）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="剧本格式：角色|台词|语言|时长系数|情感（后三项可省略）",
    )
    parser.add_argument("input", help="剧本文件（.txt，UTF-8）")
    parser.add_argument("-o", "--output-dir", help="输出目录，默认与剧本同名")
    parser.add_argument("--api", default=DEFAULT_API, help=f"API 地址，默认 {DEFAULT_API}")
    parser.add_argument("--key", default=DEFAULT_KEY,
                        help="API Key，默认读环境变量 T8STAR_INDEXTTS_API_KEY")
    parser.add_argument("--default-role", default="旁白", help="未标注角色时的默认音色名")
    parser.add_argument("--default-language", default="ZH", help="默认语言，默认 ZH")
    parser.add_argument("--interval-ms", type=int, default=400,
                        help="段落之间的静音毫秒数，默认 400")
    parser.add_argument("--max-line-chars", type=int, default=800,
                        help="单行台词超长时自动切分，默认 800 字")
    parser.add_argument("--retry", type=int, default=3, help="每段最大尝试次数，默认 3")
    parser.add_argument("--timeout", type=float, default=600.0, help="单次请求超时秒数")
    parser.add_argument("--seed", type=int, default=0, help="随机种子起点，默认 0")
    parser.add_argument("--emotion-strength", type=float, default=0.65,
                        help="情感向量强度 0–1，默认 0.65，越大情绪越明显")
    parser.add_argument("--num-beams", type=int, default=0, help="覆盖 num_beams（越大越稳越慢）")
    parser.add_argument("--diffusion-steps", type=int, default=0, help="覆盖扩散步数")
    parser.add_argument("--postprocess-preset", default="",
                        choices=["", "voice_clarity", "clear_narration", "deharsh",
                                 "warm", "normalize"],
                        help="后处理预设，有声书推荐 clear_narration")
    parser.add_argument("--check", action="store_true", help="只检查剧本与音色，不生成")
    parser.add_argument("--offline-check", action="store_true", help="检查模式下跳过 API 校验")
    parser.add_argument("--force", action="store_true", help="忽略已完成记录，全部重新生成")
    args = parser.parse_args()

    if not args.key:
        args.key = "local-dev-key-t8star-indextts-2-5"

    try:
        return run(args)
    except KeyboardInterrupt:
        print("\n[中断] 已保存进度，重跑同一命令即为续跑。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
