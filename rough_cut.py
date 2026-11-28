#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rough_cut.py -- 纯本地视频粗剪器（按 JSON 时间码做物理切割 + 拼接）

特点
----
* 只依赖 ffmpeg / ffprobe 和 Python 标准库：不联网、不调用任何大模型、不识别字幕。
* 读 JSON 里的 keep / cut 片段，只把 keep 片段按顺序拼成成品。
* 能 `-c copy` 就 `-c copy`（切点都落在关键帧上时），否则一次性重编码（trim + concat 滤镜），
  重编码可自动选用 NVENC / AMF / QSV 硬件编码器。
* 执行前把完整 ffmpeg 命令打印出来（PowerShell 可直接复制的形式）。
* 严格校验：片段重叠、时间越界、end <= start、空 keep、输出覆盖原视频等，一律抛异常终止，
  且只在临时目录里写文件，成功后才原子替换成正式输出 —— 原视频永远不会被改动。

用法
----
    python rough_cut.py --json timeline.json --input "素材.mp4" --output "成品.mp4"

    # 时间码既支持 HH:MM:SS / MM:SS，也支持纯秒数（数字或字符串）
    # 常用选项：
    #   --mode auto|copy|encode   拼模式，默认 auto
    #   --encoder auto|libx264|libx265|h264_nvenc|hevc_nvenc|h264_amf|h264_qsv
    #   --dry-run                 只打印命令，不真正执行
    #   --overwrite               允许覆盖已存在的输出文件

退出码
------
    0 = 成功
    1 = ffmpeg / ffprobe 执行失败
    2 = 参数、JSON 或时间码校验失败（明确拒绝执行）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple

VERSION = "1.0.0"
IS_WINDOWS = os.name == "nt"

# 判定"重叠"的浮点容差（秒）。首尾正好相接不算重叠。
OVERLAP_EPS = 1e-3
# 关键帧对齐容差默认值（秒）
DEFAULT_ALIGN_TOLERANCE = 0.10
# 片段终点超出视频总时长时允许的容差（秒），只用于吸收容器时长的四舍五入误差
DURATION_EPS = 0.20

KEEP_WORDS = {"keep", "保留", "留", "保留片段"}
CUT_WORDS = {"cut", "删除", "删", "剪切", "去除", "删除片段"}


# --------------------------------------------------------------------------- #
# 错误与日志
# --------------------------------------------------------------------------- #
class RoughCutError(Exception):
    """可预期的、面向用户的错误；code 就是进程退出码。"""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


class Logger:
    """同时向终端与可选日志文件输出。"""

    def __init__(self, verbose: bool = False, log_path: Optional[Path] = None):
        self.verbose = verbose
        self._fh = None
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # utf-8-sig：带 BOM，Windows 记事本 / PowerShell Get-Content 都能直接正确识别
            self._fh = open(log_path, "w", encoding="utf-8-sig", errors="replace")

    def _emit(self, msg: str, stream=None) -> None:
        text = str(msg)
        print(text, file=stream or sys.stdout, flush=True)
        if self._fh:
            self._fh.write(text + "\n")
            self._fh.flush()

    def info(self, msg: str = "") -> None:
        self._emit(msg)

    def blank(self) -> None:
        self._emit("")

    def warn(self, msg: str) -> None:
        self._emit("[警告] " + msg, sys.stderr)

    def error(self, msg: str) -> None:
        self._emit("[错误] " + msg, sys.stderr)

    def cmd(self, cmd: Sequence[str]) -> None:
        self._emit("    " + format_cmd(cmd))

    def close(self) -> None:
        if self._fh:
            try:
                self._fh.close()
            finally:
                self._fh = None


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def format_cmd(cmd: Sequence[str]) -> str:
    """
    把 argv 列表渲染成"能直接粘到 PowerShell 里执行"的一行命令。

    PowerShell 里含分号/方括号的滤镜串必须整体加引号，因此这里统一用单引号包裹每个参数；
    单引号内的单引号写成两个单引号（PowerShell 的转义规则）。
    """
    parts: List[str] = []
    for i, arg in enumerate(cmd):
        quoted = "'" + str(arg).replace("'", "''") + "'"
        if i == 0:
            parts.append("& " + quoted)
        else:
            parts.append(quoted)
    return " ".join(parts)


def format_cmd_posix(cmd: Sequence[str]) -> str:
    import shlex

    return shlex.join([str(c) for c in cmd])


def fmt_timecode(seconds: float) -> str:
    """秒 -> HH:MM:SS.mmm"""
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000.0))
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def fmt_sec(seconds: float) -> str:
    """秒的简短展示，例如 485.000 -> 485s"""
    return f"{seconds:.3f}s"


def fmt_duration(seconds: float) -> str:
    """人话时长展示，例如 1小时23分45秒"""
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    if h:
        return f"{h}小时{m}分{s:05.2f}秒"
    if m:
        return f"{m}分{s:05.2f}秒"
    return f"{s:.2f}秒"


def decode_bytes(data: bytes) -> str:
    """ffmpeg/ffprobe 的输出解码：优先 UTF-8，失败再退到 GBK。"""
    if data is None:
        return ""
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def file_sha1(path: Path, limit: int = 0) -> str:
    """算文件摘要，用来证明原视频没被动过。limit=0 表示整文件。"""
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            if limit and fh.tell() >= limit:
                break
    return h.hexdigest()


def looks_like_url(value: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", value))


# --------------------------------------------------------------------------- #
# 时间码解析：兼容 HH:MM:SS / MM:SS / 纯秒数 / 1h2m3s
# --------------------------------------------------------------------------- #
_NUM = r"\d+(?:[.,]\d+)?"
_COLON_RE = re.compile(rf"^\s*({_NUM})\s*:\s*({_NUM})\s*(?::\s*({_NUM})\s*)?$")
_UNIT_RE = re.compile(
    rf"^\s*(?:({_NUM})\s*(?:h|hr|hour|小时)\s*)?"
    rf"(?:({_NUM})\s*(?:m|min|分钟|分)\s*)?"
    rf"(?:({_NUM})\s*(?:s|sec|秒)\s*)?\s*$",
    re.IGNORECASE,
)


def _to_float(text: str) -> float:
    return float(text.replace(",", "."))


def parse_time(value: Any, *, field: str = "时间") -> float:
    """
    把各种时间表示统一成秒（float）。

    支持：
        "00:00:15" / "00:08:05.250" / "1:02:03"
        "8:05"（分:秒）/ "15"（纯秒）/ 15 / 15.5
        "12.5s" / "1h2m3s" / "90秒"
    """
    if isinstance(value, bool):
        raise RoughCutError(f"{field} 不是合法时间：{value!r}")

    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise RoughCutError(f"{field} 为空字符串")
        # 去掉常见的单位/空白噪声后先尝试纯数字
        plain = text.replace(" ", "")
        if re.fullmatch(_NUM, plain):
            seconds = _to_float(plain)
        else:
            m = _COLON_RE.match(text)
            if m:
                g1, g2, g3 = m.group(1), m.group(2), m.group(3)
                if g3 is not None:  # H:M:S
                    seconds = _to_float(g1) * 3600 + _to_float(g2) * 60 + _to_float(g3)
                else:  # M:S
                    seconds = _to_float(g1) * 60 + _to_float(g2)
            else:
                m = _UNIT_RE.match(text)
                if not m or (m.group(1) is None and m.group(2) is None and m.group(3) is None):
                    raise RoughCutError(
                        f"{field} 不是合法时间：{value!r}"
                        "（支持 00:00:15、8:05、15、15.5、1h2m3s 等写法）"
                    )
                hours = _to_float(m.group(1) or 0)
                minutes = _to_float(m.group(2) or 0)
                secs = _to_float(m.group(3) or 0)
                seconds = hours * 3600 + minutes * 60 + secs
    else:
        raise RoughCutError(f"{field} 不是合法时间：{value!r}")

    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        raise RoughCutError(f"{field} 不是有限数值：{value!r}")
    if seconds < 0:
        raise RoughCutError(f"{field} 不能为负数：{value!r}")
    return round(seconds, 6)


# --------------------------------------------------------------------------- #
# 时间线数据结构与校验
# --------------------------------------------------------------------------- #
@dataclass
class Clip:
    action: str          # "keep" / "cut"
    start: float         # 秒
    end: float           # 秒
    index: int           # 在 JSON 中的序号（从 0 开始）
    raw_start: Any = None
    raw_end: Any = None

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class Timeline:
    clips: List[Clip]
    source: Optional[str] = None
    raw: Any = None


@dataclass
class MediaInfo:
    path: Path
    duration: float
    has_video: bool
    has_audio: bool
    width: int = 0
    height: int = 0
    fps: Optional[float] = None
    pix_fmt: str = ""
    vcodec: str = ""
    acodec: str = ""
    audio_count: int = 1
    rotation: int = 0
    is_vfr: bool = False
    color_space: str = ""
    color_transfer: str = ""
    color_primaries: str = ""

    @property
    def is_hdr(self) -> bool:
        return (self.color_transfer or "").lower() in ("smpte2084", "arib-std-b67")

    @property
    def is_deep_color(self) -> bool:
        pf = (self.pix_fmt or "").lower()
        return any(tag in pf for tag in ("10le", "10be", "12le", "12be", "16le", "16be", "p010", "p016"))


def read_text_auto(path: Path) -> str:
    """读文本：兼容 UTF-8(BOM) / GBK。"""
    data = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise RoughCutError(f"无法解码 JSON 文件（尝试过 UTF-8 / GBK）：{path}")


def load_timeline(json_path: Path) -> Timeline:
    """读取并解析 JSON 时间线文件，做结构层校验（不依赖视频时长）。"""
    if not json_path.exists():
        raise RoughCutError(f"找不到 JSON 文件：{json_path}")
    if not json_path.is_file():
        raise RoughCutError(f"JSON 路径不是文件：{json_path}")

    try:
        data = json.loads(read_text_auto(json_path))
    except json.JSONDecodeError as exc:
        raise RoughCutError(f"JSON 解析失败：{json_path}\n  第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}") from exc

    source: Optional[str] = None
    if isinstance(data, dict):
        clips_raw = data.get("clips")
        for key in ("source", "input", "file", "video"):
            if isinstance(data.get(key), str) and data[key].strip():
                source = data[key].strip()
                break
    elif isinstance(data, list):
        clips_raw = data
    else:
        raise RoughCutError("JSON 顶层必须是对象（形如 {\"clips\": [...]}）或数组")

    if clip_list_missing(clips_raw):
        raise RoughCutError("JSON 里没有 clips 数组（或 clips 为空）")
    assert isinstance(clips_raw, list)

    clips: List[Clip] = []
    for i, item in enumerate(clips_raw):
        if not isinstance(item, dict):
            raise RoughCutError(f"第 {i + 1} 个片段不是对象：{item!r}")
        raw_action = item.get("action", item.get("type"))
        if not isinstance(raw_action, str) or not raw_action.strip():
            raise RoughCutError(f"第 {i + 1} 个片段缺少 action 字段：{item!r}")
        action = raw_action.strip().lower()
        if action in KEEP_WORDS:
            action = "keep"
        elif action in CUT_WORDS:
            action = "cut"
        else:
            raise RoughCutError(
                f"第 {i + 1} 个片段的 action 无法识别：{raw_action!r}（只支持 keep / cut）"
            )

        if "start" not in item or "end" not in item:
            raise RoughCutError(f"第 {i + 1} 个片段缺少 start / end：{item!r}")

        start = parse_time(item["start"], field=f"第 {i + 1} 个片段的 start")
        end = parse_time(item["end"], field=f"第 {i + 1} 个片段的 end")

        if end <= start + 1e-6:
            raise RoughCutError(
                f"第 {i + 1} 个片段（{action}）的 end 必须大于 start："
                f"{item['start']!r} -> {item['end']!r}（解析为 {fmt_sec(start)} -> {fmt_sec(end)}）"
            )

        clips.append(
            Clip(action=action, start=start, end=end, index=i,
                 raw_start=item["start"], raw_end=item["end"])
        )

    return Timeline(clips=clips, source=source, raw=data)


def clip_list_missing(value: Any) -> bool:
    return value is None or not isinstance(value, list) or len(value) == 0


def find_overlaps(clips: Sequence[Clip]) -> List[Tuple[Clip, Clip, float]]:
    """返回所有区间重叠（按 start 排序后比较相邻区间）。首尾相接不算重叠。"""
    ordered = sorted(clips, key=lambda c: (c.start, c.end))
    overlaps: List[Tuple[Clip, Clip, float]] = []
    for a, b in zip(ordered, ordered[1:]):
        if b.start < a.end - OVERLAP_EPS:
            overlaps.append((a, b, min(a.end, b.end) - b.start))
    return overlaps


def validate_timeline(timeline: Timeline, duration: float, *, allow_overlap: bool, logger: Logger) -> List[Clip]:
    """对时间线做严格校验（重叠 / 越界），返回按拼接顺序排列的 keep 片段。"""
    keeps = [c for c in timeline.clips if c.action == "keep"]
    cuts = [c for c in timeline.clips if c.action == "cut"]

    if not keeps:
        raise RoughCutError("JSON 里没有任何 action=\"keep\" 的片段，没有东西可输出")

    # 1) 同类型片段之间不能重叠
    problems: List[str] = []
    for name, group in (("keep", keeps), ("cut", cuts)):
        for a, b, amount in find_overlaps(group):
            problems.append(
                f"{name} 片段重叠：第 {a.index + 1} 段 "
                f"[{fmt_sec(a.start)} - {fmt_sec(a.end)}] 与第 {b.index + 1} 段 "
                f"[{fmt_sec(b.start)} - {fmt_sec(b.end)}] 重叠了 {amount:.3f}s"
            )

    # 2) keep 与 cut 不能互相重叠（它们应当互补）
    for k in keeps:
        for c in cuts:
            lo, hi = max(k.start, c.start), min(k.end, c.end)
            if hi - lo > OVERLAP_EPS:
                problems.append(
                    f"keep 与 cut 重叠：第 {k.index + 1} 段（keep）"
                    f"[{fmt_sec(k.start)} - {fmt_sec(k.end)}] 与第 {c.index + 1} 段（cut）"
                    f"[{fmt_sec(c.start)} - {fmt_sec(c.end)}] 重叠了 {hi - lo:.3f}s"
                )

    if problems:
        detail = "\n  ".join(problems)
        if allow_overlap:
            logger.warn("检测到片段重叠，但已指定 --allow-overlap，继续执行：\n  " + detail)
        else:
            raise RoughCutError(
                "JSON 中的片段存在重叠，已终止以保护素材：\n  " + detail
                + "\n（如果确认要按重叠方式硬拼，可加 --allow-overlap）"
            )

    # 3) 时间越界校验
    if duration is None or duration <= 0:
        raise RoughCutError("无法确定视频总时长（容器里没有 duration），请用 --duration 手动指定")
    for c in timeline.clips:
        if c.start >= duration - OVERLAP_EPS:
            raise RoughCutError(
                f"第 {c.index + 1} 个片段（{c.action}）的 start={fmt_sec(c.start)} "
                f"已经超出视频总时长 {fmt_sec(duration)}，已终止"
            )
        if c.end > duration + DURATION_EPS:
            raise RoughCutError(
                f"第 {c.index + 1} 个片段（{c.action}）的 end={fmt_sec(c.end)} "
                f"超出视频总时长 {fmt_sec(duration)}（超出 {c.end - duration:.3f}s），已终止\n"
                f"（若视频末尾确实要比容器时长长一点，请用 --duration 指定准确时长）"
            )

    # 4) 终点只超出一点点（容器时长误差）时，提示会被自动截到片尾
    for c in timeline.clips:
        if c.end > duration - OVERLAP_EPS and c.end <= duration + DURATION_EPS:
            logger.warn(
                f"第 {c.index + 1} 段（{c.action}）的 end={fmt_sec(c.end)} 略超出总时长，"
                f"实际会截到 {fmt_sec(duration)}"
            )

    if not keeps:
        raise RoughCutError("没有可输出的 keep 片段")

    return keeps


def warn_if_unordered(keeps: Sequence[Clip], logger: Logger, will_sort: bool) -> None:
    starts = [c.start for c in keeps]
    if starts == sorted(starts):
        return
    if will_sort:
        logger.warn("keep 片段在 JSON 中不是按时间递增排列的，已按 --sort 重新排序")
    else:
        logger.warn(
            "keep 片段在 JSON 中不是按时间递增排列的，将按 JSON 里的顺序拼接。"
            "如果希望按时间排序，请加 --sort"
        )


# --------------------------------------------------------------------------- #
# ffprobe / ffmpeg
# --------------------------------------------------------------------------- #
class Toolchain:
    def __init__(self, ffmpeg: Optional[str], ffprobe: Optional[str],
                 ffmpeg_dir: Optional[str], logger: Logger):
        if ffmpeg_dir:
            base = Path(ffmpeg_dir)
            self.ffmpeg = str(base / ("ffmpeg.exe" if IS_WINDOWS else "ffmpeg"))
            self.ffprobe = str(base / ("ffprobe.exe" if IS_WINDOWS else "ffprobe"))
        else:
            self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
            self.ffprobe = ffprobe or shutil.which("ffprobe") or "ffprobe"

        for name, exe in (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe)):
            if not self._executable_exists(exe):
                raise RoughCutError(
                    f"找不到 {name}：{exe}\n"
                    "请确认已安装 FFmpeg 并加入 PATH，或用 --ffmpeg / --ffprobe / --ffmpeg-dir 指定。"
                )

    @staticmethod
    def _executable_exists(exe: str) -> bool:
        p = Path(exe)
        if p.is_absolute() or p.parent != Path("."):
            return p.is_file()
        return shutil.which(exe) is not None

    # -- 探测 ------------------------------------------------------------- #
    def probe_json(self, path: Path) -> dict:
        cmd = [
            self.ffprobe, "-v", "error", "-hide_banner",
            "-print_format", "json", "-show_format", "-show_streams",
            str(path),
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            err = decode_bytes(proc.stderr).strip()
            raise RoughCutError(f"ffprobe 读取媒体信息失败（退出码 {proc.returncode}）：\n{err}", code=1)
        try:
            return json.loads(decode_bytes(proc.stdout))
        except json.JSONDecodeError as exc:
            raise RoughCutError(f"ffprobe 返回的不是合法 JSON：{exc}") from exc

    def probe_media(self, path: Path, duration_override: Optional[float] = None) -> MediaInfo:
        data = self.probe_json(path)
        fmt = data.get("format") or {}
        streams = data.get("streams") or []

        video = None
        for s in streams:
            if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1:
                video = s
                break
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        audio = audio_streams[0] if audio_streams else None

        if video is None:
            raise RoughCutError(f"输入文件里没有视频流：{path}")

        duration: Optional[float] = duration_override
        if duration is None:
            for candidate in (fmt.get("duration"), video.get("duration")):
                try:
                    duration = float(candidate)
                    if duration > 0:
                        break
                except (TypeError, ValueError):
                    duration = None
        if duration is not None and duration <= 0:
            duration = None

        fps: Optional[float] = None
        rate_candidates: List[float] = []
        for key in ("avg_frame_rate", "r_frame_rate"):
            raw = video.get(key)
            if isinstance(raw, str) and "/" in raw:
                try:
                    frac = Fraction(raw)
                    if frac > 0 and frac.denominator > 0:
                        val = float(frac)
                        rate_candidates.append(val)
                        if key == "avg_frame_rate":
                            fps = val
                except (ZeroDivisionError, ValueError):
                    pass
        is_vfr = False
        if len(rate_candidates) == 2 and min(rate_candidates) > 0:
            if abs(rate_candidates[0] - rate_candidates[1]) / max(rate_candidates) > 0.001:
                is_vfr = True

        rotation = 0
        for sd in video.get("side_data_list") or []:
            if "rotation" in sd:
                try:
                    rotation = int(round(float(sd["rotation"])))
                except (TypeError, ValueError):
                    rotation = 0

        if duration is None:
            raise RoughCutError(
                "无法从容器里读出视频总时长（可能是录制中断/损坏的文件）。\n"
                "请用 --duration 手动指定视频总时长（秒），例如 --duration 3600"
            )

        return MediaInfo(
            path=path,
            duration=float(duration),
            has_video=True,
            has_audio=audio is not None,
            width=int(video.get("width") or 0),
            height=int(video.get("height") or 0),
            fps=fps,
            pix_fmt=str(video.get("pix_fmt") or ""),
            vcodec=str(video.get("codec_name") or ""),
            acodec=str((audio or {}).get("codec_name") or ""),
            audio_count=len(audio_streams),
            color_space=str(video.get("color_space") or ""),
            color_transfer=str(video.get("color_transfer") or ""),
            color_primaries=str(video.get("color_primaries") or ""),
            rotation=rotation,
            is_vfr=is_vfr,
        )

    # -- 关键帧 ----------------------------------------------------------- #
    def list_keyframes(self, path: Path) -> List[float]:
        """
        返回关键帧时间点（秒，升序）。

        用 packet 的 K 标志判断，不解码，速度快；只读取 packet pts_time + flags。
        """
        cmd = [
            self.ffprobe, "-v", "error", "-hide_banner",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,flags",
            "-of", "csv=p=0",
            str(path),
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise RoughCutError(
                f"ffprobe 读取关键帧失败（退出码 {proc.returncode}）：\n{decode_bytes(proc.stderr).strip()}",
                code=1,
            )
        frames: List[float] = []
        for line in decode_bytes(proc.stdout).splitlines():
            line = line.strip()
            if not line:
                continue
            cols = [c.strip() for c in line.split(",")]
            ts: Optional[float] = None
            flags = ""
            for col in cols:
                if ts is None:
                    try:
                        ts = float(col)
                        continue
                    except ValueError:
                        pass
                if re.fullmatch(r"[A-Za-z_]+", col or ""):
                    flags = col
            if ts is not None and "K" in flags:
                frames.append(ts)
        frames.sort()
        return frames

    # -- 执行 ------------------------------------------------------------- #
    def run(self, cmd: Sequence[str], *, dry_run: bool, logger: Logger,
            show_stats: bool = False, echo_cmd: bool = True) -> int:
        full = list(cmd)
        if show_stats and "-stats" not in full:
            full.insert(1, "-stats")
        if IS_WINDOWS:
            estimated = sum(len(str(a)) + 3 for a in full)
            if estimated > 30000:
                raise RoughCutError(
                    f"生成的 ffmpeg 命令行太长（约 {estimated} 字符），Windows 会拒绝执行。\n"
                    "片段数量太多了，建议拆成几批分别输出再合并。",
                    code=2,
                )
        if echo_cmd:
            logger.cmd(full)
        if dry_run:
            return 0
        proc = subprocess.run(list(full), stdin=subprocess.DEVNULL)
        return proc.returncode

    # -- 硬件编码器可用性 -------------------------------------------------- #
    def nvenc_available(self) -> bool:
        if getattr(self, "_nvenc_checked", False):
            return getattr(self, "_nvenc_result", False)
        self._nvenc_checked = True
        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "nullsrc=s=256x144:d=0.1",
            "-c:v", "h264_nvenc", "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  stdin=subprocess.DEVNULL, timeout=30)
            ok = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        self._nvenc_result = ok
        return ok

    def amf_available(self) -> bool:
        if getattr(self, "_amf_checked", False):
            return getattr(self, "_amf_result", False)
        self._amf_checked = True
        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "nullsrc=s=256x144:d=0.1",
            "-c:v", "h264_amf", "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  stdin=subprocess.DEVNULL, timeout=30)
            ok = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        self._amf_result = ok
        return ok

    def qsv_available(self) -> bool:
        if getattr(self, "_qsv_checked", False):
            return getattr(self, "_qsv_result", False)
        self._qsv_checked = True
        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "nullsrc=s=256x144:d=0.1",
            "-c:v", "h264_qsv", "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  stdin=subprocess.DEVNULL, timeout=30)
            ok = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        self._qsv_result = ok
        return ok


# --------------------------------------------------------------------------- #
# 模式决策
# --------------------------------------------------------------------------- #
def evaluate_copy_feasible(keeps: Sequence[Clip], keyframes: Sequence[float],
                           tolerance: float) -> List[str]:
    """检查每个 keep 片段的起点是否落在关键帧上；返回不可行原因列表（空=可行）。"""
    if not keyframes:
        return ["视频没有任何关键帧信息，无法安全地用 -c copy 切割"]

    issues: List[str] = []
    for clip in keeps:
        if clip.start <= tolerance:
            continue  # 从 0 开始，天然对齐
        prev = None
        for k in keyframes:
            if k <= clip.start + tolerance:
                prev = k
            else:
                break
        if prev is None:
            issues.append(f"第 {clip.index + 1} 段起点 {fmt_sec(clip.start)} 之前没有关键帧")
            continue
        drift = clip.start - prev
        if drift > tolerance:
            nxt = next((k for k in keyframes if k >= clip.start - tolerance), None)
            hint = f"，下一个关键帧在 {fmt_sec(nxt)}" if nxt is not None else ""
            issues.append(
                f"第 {clip.index + 1} 段起点 {fmt_sec(clip.start)} 不在关键帧上"
                f"（最近的前一个关键帧在 {fmt_sec(prev)}，相差 {drift:.3f}s{hint}）"
            )
    return issues


def choose_encoder(tool: Toolchain, media: MediaInfo, requested: str, logger: Logger) -> str:
    if requested != "auto":
        return requested
    if media.is_deep_color:
        logger.warn("源视频是 10/12bit 深层色彩，硬件编码器通常不支持，改用 libx264 并转换为 yuv420p")
        return "libx264"
    if media.is_hdr:
        logger.warn("源视频疑似 HDR（transfer=%s），重编码会丢失 HDR 效果；建议尽量走 copy 模式" % media.color_transfer)
    if tool.nvenc_available():
        logger.info("硬件编码器检测：h264_nvenc 可用 -> 使用 NVENC 快速重编码")
        return "h264_nvenc"
    if tool.amf_available():
        logger.info("硬件编码器检测：h264_amf 可用 -> 使用 AMF 快速重编码")
        return "h264_amf"
    if tool.qsv_available():
        logger.info("硬件编码器检测：h264_qsv 可用 -> 使用 QSV 快速重编码")
        return "h264_qsv"
    logger.info("硬件编码器检测：没找到可用的硬件编码器 -> 使用 libx264 软件编码")
    return "libx264"


DEFAULT_PRESETS = {
    "libx264": "veryfast",
    "libx265": "medium",
    "h264_nvenc": "p5",
    "hevc_nvenc": "p5",
    "h264_amf": "balanced",
    "h264_qsv": "medium",
}


def video_encode_args(encoder: str, crf: int, preset: Optional[str],
                      media: MediaInfo, logger: Logger) -> List[str]:
    """按编码器生成视频编码参数。"""
    preset = preset or DEFAULT_PRESETS.get(encoder, "medium")
    args: List[str] = []
    if encoder == "libx264":
        args += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
    elif encoder == "libx265":
        args += ["-c:v", "libx265", "-preset", preset, "-crf", str(crf), "-tag:v", "hvc1"]
    elif encoder == "h264_nvenc":
        args += ["-c:v", "h264_nvenc", "-preset", preset, "-rc", "vbr",
                 "-cq", str(crf), "-b:v", "0"]
    elif encoder == "hevc_nvenc":
        args += ["-c:v", "hevc_nvenc", "-preset", preset, "-rc", "vbr",
                 "-cq", str(crf), "-b:v", "0", "-tag:v", "hvc1"]
    elif encoder == "h264_amf":
        args += ["-c:v", "h264_amf", "-quality", preset,
                 "-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf)]
    elif encoder == "h264_qsv":
        args += ["-c:v", "h264_qsv", "-preset", preset, "-global_quality", str(crf)]
    else:
        raise RoughCutError(f"不支持的编码器：{encoder}")

    # 深层色彩 + H.264 编码器 -> 强制 8bit 输出，避免编码失败
    if media.is_deep_color and encoder in ("libx264", "h264_nvenc", "h264_amf", "h264_qsv"):
        args += ["-pix_fmt", "yuv420p"]
        logger.warn("源视频是深层色彩，已强制输出 yuv420p（会有轻微画质损失）")
    return args


# --------------------------------------------------------------------------- #
# 计划（要执行的 ffmpeg 命令集合）
# --------------------------------------------------------------------------- #
@dataclass
class SegmentStep:
    index: int
    clip: Clip
    cmd: List[str]


@dataclass
class Plan:
    mode: str                     # "copy" / "encode"
    reason: str
    keep_clips: List[Clip]
    expected_duration: float
    temp_dir: Path
    final_temp_output: Path
    steps: List[SegmentStep] = field(default_factory=list)
    concat_cmd: Optional[List[str]] = None
    concat_list_path: Optional[Path] = None
    encode_cmd: Optional[List[str]] = None
    encoder: str = ""


def build_copy_plan(tool: Toolchain, media: MediaInfo, keeps: Sequence[Clip],
                    temp_dir: Path, output: Path, *, encoder_hint: str,
                    logger: Logger) -> Plan:
    segments: List[SegmentStep] = []
    for i, clip in enumerate(keeps):
        seg_path = temp_dir / f"seg_{i:04d}.ts"
        cmd = [
            tool.ffmpeg, "-hide_banner", "-nostdin",
            "-loglevel", "error", "-y",
            "-ss", f"{clip.start:.6f}",
            "-i", str(media.path),
            "-t", f"{clip.duration:.6f}",
        ]
        # 关键：copy 模式下 -t 是按 DTS 截断的，遇到 B 帧重排时尾部会多出 1~3 帧（PTS 超出），
        # 多段累计后总时长会明显偏长。用 -frames:v 把每段的视频帧数钉死在 round(时长 x 帧率)，
        # 才能真正做到"切多少就是多少"。
        frame_count = int(round(clip.duration * media.fps)) if media.fps else 0
        if frame_count > 0:
            cmd += ["-frames:v", str(frame_count)]
        else:
            logger.warn(
                f"读不到源视频帧率，第 {i + 1} 段无法精确锁定帧数，copy 出来的时长可能略微偏长"
            )
        cmd += [
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-muxdelay", "0", "-muxpreload", "0",
            "-f", "mpegts", str(seg_path),
        ]
        segments.append(SegmentStep(index=i, clip=clip, cmd=cmd))

    return Plan(
        mode="copy",
        reason="所有 keep 片段起点都落在关键帧上，可以无损 -c copy",
        keep_clips=list(keeps),
        expected_duration=sum(c.duration for c in keeps),
        temp_dir=temp_dir,
        final_temp_output=temp_dir / f"out{output.suffix or '.mp4'}",
        steps=segments,
        encoder=encoder_hint,
    )


def ffconcat_quote(path: Path) -> str:
    """concat 清单里的路径：统一正斜杠、单引号转义。"""
    text = path.resolve().as_posix()
    return "'" + text.replace("'", "'\\''") + "'"


def build_concat_cmd(tool: Toolchain, list_path: Path, output: Path,
                     media: MediaInfo) -> List[str]:
    cmd = [
        tool.ffmpeg, "-hide_banner", "-nostdin",
        "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(list_path),
        "-map", "0",
        "-c", "copy",
    ]
    if media.acodec == "aac":
        # ts -> mp4 时 AAC 需要 ADTS -> ASC 的 bitstream filter（老版本 ffmpeg 不会自动插）
        cmd += ["-bsf:a", "aac_adtstoasc"]
    if output.suffix.lower() in (".mp4", ".m4v", ".mov"):
        cmd += ["-movflags", "+faststart"]
    cmd += [str(output)]
    return cmd


def build_encode_cmd(tool: Toolchain, media: MediaInfo, keeps: Sequence[Clip],
                     temp_dir: Path, output: Path, *, encoder: str, crf: int,
                     preset: Optional[str], audio_bitrate: str, logger: Logger) -> List[str]:
    cmd = [tool.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]

    # 每段单独 -ss 输入：只解码需要的部分，长视频也不至于从头解到尾
    for clip in keeps:
        cmd += ["-ss", f"{clip.start:.6f}", "-i", str(media.path)]

    graph_parts: List[str] = []
    n = len(keeps)
    for i, clip in enumerate(keeps):
        d = clip.duration
        graph_parts.append(
            f"[{i}:v:0]trim=start=0:end={d:.6f},setpts=PTS-STARTPTS[v{i}]"
        )
        if media.has_audio:
            graph_parts.append(
                f"[{i}:a:0]atrim=start=0:end={d:.6f},asetpts=PTS-STARTPTS,"
                f"apad=whole_dur={d:.6f}[a{i}]"
            )

    if media.has_audio:
        pairs = "".join(f"[v{i}][a{i}]" for i in range(n))
        graph_parts.append(f"{pairs}concat=n={n}:v=1:a=1[outv][outa]")
    else:
        pairs = "".join(f"[v{i}]" for i in range(n))
        graph_parts.append(f"{pairs}concat=n={n}:v=1:a=0[outv]")

    cmd += ["-filter_complex", ";".join(graph_parts)]
    cmd += ["-map", "[outv]"]
    if media.has_audio:
        cmd += ["-map", "[outa]"]

    cmd += video_encode_args(encoder, crf, preset, media, logger)
    if media.has_audio:
        cmd += ["-c:a", "aac", "-b:a", audio_bitrate]
    if output.suffix.lower() in (".mp4", ".m4v", ".mov"):
        cmd += ["-movflags", "+faststart"]

    cmd += [str(temp_dir / f"out{output.suffix or '.mp4'}")]
    return cmd


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #
def execute_copy_plan(tool: Toolchain, plan: Plan, logger: Logger, dry_run: bool) -> None:
    total = len(plan.steps)
    for step in plan.steps:
        logger.info(
            f"  [{step.index + 1}/{total}] 切割 {fmt_timecode(step.clip.start)} - "
            f"{fmt_timecode(step.clip.end)}（{fmt_duration(step.clip.duration)}）"
        )
        rc = tool.run(step.cmd, dry_run=dry_run, logger=logger,
                      echo_cmd=logger.verbose)
        if rc != 0:
            raise RoughCutError(
                f"第 {step.index + 1} 段切割失败（ffmpeg 退出码 {rc}）。临时目录保留在：{plan.temp_dir}",
                code=1,
            )

    if plan.concat_list_path is None or plan.concat_cmd is None:
        raise RoughCutError("内部错误：concat 计划不完整")

    if not dry_run:
        lines = ["ffconcat version 1.0"]
        for step in plan.steps:
            seg = plan.temp_dir / f"seg_{step.index:04d}.ts"
            lines.append(f"file {ffconcat_quote(seg)}")
            # 显式声明每段时长：concat demuxer 会据此校正各段的时间戳，
            # 否则 B 帧导致的尾部多帧会在拼接时累积成明显的时长漂移。
            lines.append(f"duration {step.clip.duration:.6f}")
        plan.concat_list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    logger.info(f"  拼接 {total} 个片段 -> 最终文件")
    rc = tool.run(plan.concat_cmd, dry_run=dry_run, logger=logger,
                  echo_cmd=logger.verbose)
    if rc != 0:
        raise RoughCutError(f"拼接失败（ffmpeg 退出码 {rc}）。临时目录保留在：{plan.temp_dir}", code=1)


def execute_encode_plan(tool: Toolchain, plan: Plan, logger: Logger, dry_run: bool) -> None:
    if plan.encode_cmd is None:
        raise RoughCutError("内部错误：encode 计划不完整")
    logger.info(f"  一次编码 {len(plan.steps)} 个片段并拼接（{plan.encoder}）")
    rc = tool.run(plan.encode_cmd, dry_run=dry_run, logger=logger,
                  show_stats=True, echo_cmd=logger.verbose)
    if rc != 0:
        raise RoughCutError(
            f"重编码失败（ffmpeg 退出码 {rc}）。\n"
            f"临时目录保留在：{plan.temp_dir}\n"
            f"可以试试 --encoder libx264 换个编码器排查。",
            code=1,
        )


def verify_output(tool: Toolchain, path: Path, expected_duration: float,
                  segment_count: int, logger: Logger) -> MediaInfo:
    if not path.exists():
        raise RoughCutError("ffmpeg 报告成功，但输出文件不存在，已终止（未覆盖任何文件）", code=1)
    if path.stat().st_size <= 0:
        raise RoughCutError("输出文件大小为 0，已终止", code=1)
    info = tool.probe_media(path)
    delta = info.duration - expected_duration
    logger.info(
        f"  输出校验：时长 {fmt_duration(info.duration)}（预期 {fmt_duration(expected_duration)}，"
        f"偏差 {delta:+.3f}s），分辨率 {info.width}x{info.height}，音轨：{'有' if info.has_audio else '无'}"
    )
    # 每段末尾最多差一个音频帧，段数越多允许的累计误差越大
    tolerance = max(0.30, 0.03 * max(1, segment_count))
    if abs(delta) > tolerance:
        logger.warn(
            f"输出时长与预期相差 {delta:+.3f}s（超过容差 {tolerance:.2f}s），请播放检查一下衔接处"
        )
    return info


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="rough_cut.py",
        description="纯本地视频粗剪：按 JSON 时间码切割 keep 片段并拼接（无需联网、不调用大模型）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python rough_cut.py -j timeline.json -i \"素材.mp4\" -o \"成品.mp4\"\n"
            "  python rough_cut.py -j timeline.json --mode copy --overwrite\n"
            "  python rough_cut.py -j timeline.json --dry-run\n"
        ),
    )
    parser.add_argument("-j", "--json", required=True, metavar="FILE",
                        help="时间线 JSON 文件（{\"clips\": [...]}）")
    parser.add_argument("-i", "--input", metavar="FILE",
                        help="源视频路径（可省略，此时读 JSON 顶层 source 字段）")
    parser.add_argument("-o", "--output", metavar="FILE",
                        help="输出视频路径（默认：源视频名_roughcut.mp4）")
    parser.add_argument("-m", "--mode", choices=("auto", "copy", "encode"), default="auto",
                        help="拼接模式：auto=能 copy 就 copy（默认）；copy=强制无损切割；encode=强制重编码")
    parser.add_argument("-e", "--encoder", default="auto",
                        choices=("auto", "libx264", "libx265", "h264_nvenc", "hevc_nvenc",
                                 "h264_amf", "h264_qsv"),
                        help="重编码用的编码器（默认 auto：有 NVENC/AMF/QSV 用硬件，否则 libx264）")
    parser.add_argument("--crf", type=int, default=18,
                        help="质量参数：x264/x265 的 CRF，NVENC 的 CQ（默认 18，越小越清晰）")
    parser.add_argument("--preset", default=None,
                        help="编码预设（默认按编码器自动选：x264=veryfast，NVENC=p5 ...）")
    parser.add_argument("--audio-bitrate", default="192k",
                        help="重编码时的音频码率（默认 192k）")
    parser.add_argument("--tolerance", type=float, default=DEFAULT_ALIGN_TOLERANCE,
                        help=f"关键帧对齐容差（秒，默认 {DEFAULT_ALIGN_TOLERANCE}）")
    parser.add_argument("--sort", action="store_true",
                        help="按时间先后对 keep 片段排序（默认保持 JSON 中的顺序）")
    parser.add_argument("--overwrite", action="store_true",
                        help="允许覆盖已存在的输出文件（原文件仍然只在成功后才会被替换）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只做校验并打印将要执行的完整命令，不真正执行 ffmpeg")
    parser.add_argument("--keep-temp", action="store_true",
                        help="保留临时目录（含中间 ts 片段）便于排查")
    parser.add_argument("--allow-overlap", action="store_true",
                        help="片段重叠时只警告不终止（默认直接终止）")
    parser.add_argument("--duration", type=float, default=None,
                        help="手动指定源视频总时长（秒），用于容器里读不出 duration 的文件")
    parser.add_argument("--ffmpeg", default=None, help="ffmpeg 可执行文件路径")
    parser.add_argument("--ffprobe", default=None, help="ffprobe 可执行文件路径")
    parser.add_argument("--ffmpeg-dir", default=None, help="ffmpeg/ffprobe 所在目录")
    parser.add_argument("--log", default=None, metavar="FILE", help="把终端输出同时写入日志文件")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出更多细节")
    parser.add_argument("--version", action="version", version=f"rough_cut.py {VERSION}")
    return parser.parse_args(argv)


def resolve_input(args: argparse.Namespace, timeline: Timeline, json_path: Path) -> Path:
    raw = args.input or timeline.source
    if not raw:
        raise RoughCutError(
            "没有指定源视频：请用 --input 指定，或在 JSON 顶层加 \"source\": \"视频路径\""
        )
    if looks_like_url(raw):
        raise RoughCutError("本工具只处理本地文件，不支持网络 URL")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        # 命令行给的相对路径基于当前目录；JSON 里的相对路径基于 JSON 所在目录
        if args.input:
            path = Path.cwd() / path
        else:
            path = json_path.parent / path
    path = path.resolve()
    if not path.exists():
        raise RoughCutError(f"找不到源视频：{path}")
    if not path.is_file():
        raise RoughCutError(f"源视频路径不是文件：{path}")
    return path


def resolve_output(args: argparse.Namespace, input_path: Path) -> Path:
    if args.output:
        out = Path(args.output).expanduser()
        if not out.is_absolute():
            out = Path.cwd() / out
    else:
        out = input_path.with_name(input_path.stem + "_roughcut" + (input_path.suffix or ".mp4"))
    return out.resolve()


def check_output_safety(input_path: Path, output: Path, overwrite: bool) -> None:
    if output == input_path:
        raise RoughCutError("输出路径与源视频相同，拒绝执行（会毁掉原视频）")
    try:
        if output.exists() and input_path.exists() and output.samefile(input_path):
            raise RoughCutError("输出路径与源视频指向同一个文件，拒绝执行（会毁掉原视频）")
    except OSError:
        pass
    if output.exists() and not output.is_file():
        raise RoughCutError(f"输出路径已存在但不是普通文件：{output}")
    if output.exists() and not overwrite:
        raise RoughCutError(
            f"输出文件已存在：{output}\n"
            "如果确认要覆盖，请加 --overwrite（只有全部成功后才替换旧文件，失败不会破坏旧文件）"
        )
    parent = output.parent
    if parent.exists() and not parent.is_dir():
        raise RoughCutError(f"输出路径的父级不是目录：{parent}")
    if len(str(output)) > 240 and IS_WINDOWS:
        print(
            f"[警告] 输出路径长度 {len(str(output))} 超过 240 字符，Windows 上可能触发路径长度限制",
            file=sys.stderr,
        )


def decide_mode(tool: Toolchain, media: MediaInfo, keeps: Sequence[Clip],
                mode: str, tolerance: float, logger: Logger) -> Tuple[str, str, List[str]]:
    """返回 (最终模式, 原因, copy 不可行原因列表)。"""
    if mode == "encode":
        return "encode", "命令行强制 --mode encode", []
    if mode == "copy":
        return "copy", "命令行强制 --mode copy（若切点不在关键帧上，画面会从最近的关键帧开始）", []

    # auto
    logger.info("  正在读取关键帧列表（用于判断能否无损切割）...")
    try:
        keyframes = tool.list_keyframes(media.path)
    except RoughCutError as exc:
        logger.warn(f"读取关键帧失败，改用重编码模式：{exc}")
        return "encode", "无法读取关键帧信息，改用重编码", []

    if not keyframes:
        return "encode", "视频没有关键帧信息，改用重编码", ["没有关键帧"]

    issues = evaluate_copy_feasible(keeps, keyframes, tolerance)
    if issues:
        return "encode", "", issues
    return "copy", "所有 keep 片段起点都落在关键帧上，可以无损 -c copy", []


def make_plan(tool: Toolchain, media: MediaInfo, keeps: Sequence[Clip], mode: str,
              temp_dir: Path, output: Path, args: argparse.Namespace,
              logger: Logger) -> Plan:
    if mode == "copy":
        plan = build_copy_plan(tool, media, keeps, temp_dir, output,
                               encoder_hint="copy", logger=logger)
        list_path = temp_dir / "concat.txt"
        plan.concat_list_path = list_path
        plan.concat_cmd = build_concat_cmd(tool, list_path, plan.final_temp_output, media)
        return plan

    encoder = choose_encoder(tool, media, args.encoder, logger)
    encode_cmd = build_encode_cmd(
        tool, media, keeps, temp_dir, output,
        encoder=encoder, crf=args.crf, preset=args.preset,
        audio_bitrate=args.audio_bitrate, logger=logger,
    )
    return Plan(
        mode="encode",
        reason="",
        keep_clips=list(keeps),
        expected_duration=sum(c.duration for c in keeps),
        temp_dir=temp_dir,
        final_temp_output=temp_dir / f"out{output.suffix or '.mp4'}",
        steps=[SegmentStep(index=i, clip=c, cmd=[]) for i, c in enumerate(keeps)],
        encode_cmd=encode_cmd,
        encoder=encoder,
    )


def print_summary(media: MediaInfo, keeps: Sequence[Clip], plan: Plan,
                  reason: str, copy_issues: Sequence[str],
                  output: Path, logger: Logger) -> None:
    mode = plan.mode
    logger.blank()
    logger.info("=" * 78)
    logger.info(f"rough_cut.py v{VERSION}  -  纯本地视频粗剪")
    logger.info("=" * 78)
    logger.info(f"源视频  : {media.path}")
    fps_text = f" | 帧率 {media.fps:.3f}" if media.fps else ""
    if media.is_vfr:
        fps_text += "（可变帧率）"
    logger.info(
        f"          {fmt_duration(media.duration)} | {media.width}x{media.height}"
        f" | {media.vcodec}/{media.pix_fmt}{fps_text}"
    )
    audio_text = "无"
    if media.has_audio:
        audio_text = media.acodec
        if media.audio_count > 1:
            audio_text += f"（共 {media.audio_count} 路，只用第一路）"
    rotate_text = f" | 旋转：{media.rotation}°" if media.rotation else ""
    logger.info(f"          音轨：{audio_text}{rotate_text}")
    logger.info(f"输出    : {output}")
    logger.blank()

    logger.info(f"保留片段（共 {len(keeps)} 段，合计 {fmt_duration(sum(c.duration for c in keeps))}）：")
    logger.info("  #  原时间码(JSON)                起点        终点        时长")
    logger.info("  -  ----------------------------  ----------  ----------  ----------")
    for i, c in enumerate(keeps):
        raw = f"{c.raw_start} -> {c.raw_end}"
        logger.info(
            f"  {i + 1:<2} {raw:<28}  {fmt_timecode(c.start)}  {fmt_timecode(c.end)}  "
            f"{fmt_duration(c.duration)}"
        )
    logger.blank()

    if mode == "copy":
        logger.info(f"模式    : copy（-c copy 无损物理切割）")
        logger.info(f"说明    : {reason}")
    else:
        logger.info(f"模式    : encode（重编码，编码器={plan.encoder}）")
        if copy_issues:
            logger.info("为什么不能直接 copy：")
            for issue in copy_issues[:10]:
                logger.info(f"  - {issue}")
            if len(copy_issues) > 10:
                logger.info(f"  - ...（还有 {len(copy_issues) - 10} 条）")
            logger.info("  提示：如果这些切点本来就在关键帧上，可以用 --tolerance 放宽判断；")
            logger.info("        想保持零画质损失的话，也可以先按关键帧重新规划时间码。")
    logger.blank()


def run(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    logger = Logger(verbose=args.verbose,
                    log_path=Path(args.log).expanduser() if args.log else None)
    temp_dir: Optional[Path] = None
    success = False

    try:
        tool = Toolchain(args.ffmpeg, args.ffprobe, args.ffmpeg_dir, logger)
        if args.verbose:
            logger.info(f"ffmpeg  : {tool.ffmpeg}")
            logger.info(f"ffprobe : {tool.ffprobe}")

        json_path = Path(args.json).expanduser().resolve()
        timeline = load_timeline(json_path)
        input_path = resolve_input(args, timeline, json_path)
        output_path = resolve_output(args, input_path)

        check_output_safety(input_path, output_path, args.overwrite)

        logger.info(f"读取时间线：{json_path}")
        logger.info(f"探测源视频：{input_path}")
        media = tool.probe_media(input_path, duration_override=args.duration)
        if media.has_audio and media.audio_count > 1:
            logger.warn(
                f"源视频有 {media.audio_count} 路音轨，本工具只处理第一路（其余会被丢弃）"
            )
        if media.is_vfr:
            logger.warn(
                "源视频疑似可变帧率（VFR，手机录屏常见）：copy 模式的帧数控制可能不完全精确，"
                "如果对拼接时长很敏感，建议加 --mode encode"
            )

        keeps = validate_timeline(timeline, media.duration,
                                  allow_overlap=args.allow_overlap, logger=logger)
        warn_if_unordered(keeps, logger, will_sort=args.sort)
        if args.sort:
            keeps = sorted(keeps, key=lambda c: c.start)

        # 输入文件指纹：结束时用来证明原视频没被动过
        input_stat = input_path.stat()

        logger.info("分析拼接方案...")
        if args.mode == "auto":
            mode, reason, copy_issues = decide_mode(tool, media, keeps, "auto",
                                                    args.tolerance, logger)
        elif args.mode == "copy":
            mode = "copy"
            reason = "命令行强制 --mode copy（若某段起点不在关键帧上，画面会从最近的关键帧开始）"
            copy_issues = []
            # 强制 copy 时也检查一下切点，对不上就提醒（不阻止执行）
            try:
                kfs = tool.list_keyframes(media.path)
                drift_issues = evaluate_copy_feasible(keeps, kfs, args.tolerance)
                if drift_issues:
                    logger.warn(
                        "强制 copy，但以下切点不在关键帧上，这些片段的画面会从前面最近的关键帧开始，"
                        "导致开头多出一小段内容："
                    )
                    for issue in drift_issues:
                        logger.info("    - " + issue)
            except RoughCutError:
                logger.warn("读取关键帧失败，无法提前预判 copy 的切割精度")
        else:
            mode = "encode"
            reason = "命令行强制 --mode encode（全部重编码）"
            copy_issues = []

        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="_roughcut_tmp_", dir=str(output_path.parent)))

        plan = make_plan(tool, media, keeps, mode, temp_dir, output_path, args, logger)

        print_summary(media, keeps, plan, reason, copy_issues, output_path, logger)

        logger.info("即将执行的 ffmpeg 命令（PowerShell 可直接复制）：")
        logger.info("")
        if plan.mode == "copy":
            logger.info(f"  # 1) 逐段无损切割（共 {len(plan.steps)} 段）")
            for step in plan.steps:
                logger.cmd(step.cmd)
            logger.info("")
            logger.info("  # 2) 按清单拼接")
            logger.cmd(plan.concat_cmd or [])
        else:
            logger.cmd(plan.encode_cmd or [])
        logger.info("")

        if args.dry_run:
            logger.info("--dry-run：只做了校验与命令预览，没有执行任何 ffmpeg。")
            success = True
            return 0

        logger.info("开始执行 ...")
        t0 = time.time()
        if plan.mode == "copy":
            execute_copy_plan(tool, plan, logger, dry_run=False)
        else:
            execute_encode_plan(tool, plan, logger, dry_run=False)

        out_temp = plan.final_temp_output
        result = verify_output(tool, out_temp, plan.expected_duration,
                               len(plan.steps), logger)

        # 原子替换：只有全部成功后才动正式输出
        try:
            os.replace(str(out_temp), str(output_path))
        except PermissionError as exc:
            raise RoughCutError(
                f"输出文件无法写入（可能正被其他程序打开）：{output_path}\n"
                f"请关掉正在播放/编辑该文件的程序后重试。原始视频未受影响。\n{exc}",
                code=1,
            ) from exc

        # 校验原视频未被改动
        after = input_path.stat()
        if (after.st_size != input_stat.st_size
                or int(after.st_mtime) != int(input_stat.st_mtime)):
            logger.warn("源视频的大小/修改时间与执行前不一致，请自行确认原文件安全")

        elapsed = time.time() - t0
        logger.blank()
        logger.info("=" * 78)
        logger.info("完成！")
        logger.info(f"  输出文件：{output_path}")
        logger.info(
            f"  时长 {fmt_duration(result.duration)}，大小 {output_path.stat().st_size / 1024 / 1024:.2f} MB，"
            f"耗时 {elapsed:.1f}s"
        )
        logger.info("=" * 78)
        success = True
        return 0

    except RoughCutError as exc:
        logger.blank()
        logger.error(str(exc))
        return exc.code
    except KeyboardInterrupt:
        logger.error("用户中断")
        return 130
    except Exception as exc:  # noqa: BLE001 - 兜底，避免把 traceback 丢给普通用户
        logger.error(f"未预期的错误：{exc.__class__.__name__}: {exc}")
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1
    finally:
        if temp_dir is not None:
            keep = (not success) or args.keep_temp
            if not keep:
                shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                logger.info(f"[临时目录保留] {temp_dir}")
        logger.close()


def main() -> None:
    setup_console_encoding()
    sys.exit(run())


def setup_console_encoding() -> None:
    """
    让中文在 Windows 控制台里正常显示：
    stdout/stderr 统一用 UTF-8，控制台代码页也切到 65001。
    """
    if not IS_WINDOWS:
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    try:
        if sys.stdout.isatty():
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
    except Exception:
        pass


if __name__ == "__main__":
    main()
