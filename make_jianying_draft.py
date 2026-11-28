#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_jianying_draft.py —— 根据 JSON 时间码，自动生成一个「剪映草稿工程」

生成结果不是渲染好的 MP4，而是一个可以双击打开的剪映草稿：
你在剪映里打开它，就能看到已经按 keep 片段切好、拼好的时间轴，然后继续精剪。

================================================================================
一、依赖安装（第一次使用必须先执行）
================================================================================

    pip install pyJianYingDraft

如果 pip 卡住，可以用国内镜像：

    pip install pyJianYingDraft -i https://pypi.tuna.tsinghua.edu.cn/simple

================================================================================
二、版本警告（非常重要，一定要看）
================================================================================

    此脚本基于 pyJianYingDraft 生成草稿，如果你的剪映版本过高（如剪映7及以上），
    可能会导致草稿无法打开或报错。建议使用剪映6及以下版本。

原因：剪映官方经常暗改草稿底层的 JSON 结构，高版本还会对
draft_content.json 做加密，第三方库生成出来的明文草稿不一定被识别。
本脚本会在终端再次打印这条警告，并且会探测你机器上安装的剪映版本，
如果检测到 7 及以上，会额外提醒。

================================================================================
三、用法
================================================================================

    python make_jianying_draft.py --json timeline.json --input "素材.mp4"
    python make_jianying_draft.py -j timeline.json -i "素材.mp4" --draft-dir "D:\\剪映草稿"
    python make_jianying_draft.py -j timeline.json -i "素材.mp4" --dry-run

    # 常用参数
    #   --draft-dir     剪映草稿文件夹（默认自动探测本机剪映的草稿目录）
    #   --draft-name    自定义草稿名（默认「粗剪_视频文件名」）
    #   --width/--height 画布分辨率（默认 1080P，按素材方向自动横/竖屏）
    #   --fps           草稿帧率（默认 30）
    #   --dry-run       只打印计划，不创建草稿

================================================================================
四、读取已有工程（只读，不会修改）
================================================================================

    # 列出草稿目录里所有草稿，标注明文 / 加密
    python make_jianying_draft.py --list-drafts

    # 读取某个已有草稿的结构：轨道、片段、素材路径、总时长
    python make_jianying_draft.py --inspect-draft "10月27日"

    # 指定草稿目录（自动探测不到时）
    python make_jianying_draft.py --draft-dir "D:\\剪映草稿" --list-drafts

⚠ 加密草稿的限制（务必知道）：
    剪映 6.0 起会把草稿主文件加密，第三方库默认读不了「明文」。
    维护版 fork（aoguai/pyJianYingDraft）提供 JianyingDraftCryptoCodec，
    通过调用本机剪映的 videoeditor.dll 解密，但它目前只验证到剪映 10.3 ~ 10.6.5。
    实测剪映 11.7 解密会返回空内容（ok_flag=True, output_len=0），即高版本算法已变。
    想读加密草稿：装剪映 6 及以下（草稿为明文），或换到 10.3~10.6.5 的环境。

================================================================================
五、安全约定（为什么不担心破坏你原有的草稿）
================================================================================

    * 「绝不覆盖」：如果草稿目录里已存在同名草稿，自动在名字后面追加时间戳再生成，
      绝不使用 pyJianYingDraft 的 allow_replace 覆盖模式。
    * 只往草稿目录里**新增**一个文件夹，不删除、不修改任何已有草稿。
    * 中途失败会清理掉本次刚创建的那个文件夹（只删自己创建的）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VERSION = "1.0.0"
IS_WINDOWS = os.name == "nt"

# ---------------------------------------------------------------------------
# 依赖检查（放在最前面，缺库时给出明确的安装提示，而不是一堆 traceback）
# ---------------------------------------------------------------------------
try:
    import pyJianYingDraft
    from pyJianYingDraft import (
        DraftFolder,
        TrackSpec,
        TrackType,
        VideoMaterial,
        VideoSegment,
        trange,
    )
except ImportError as exc:  # pragma: no cover - 环境相关
    sys.stderr.write(
        "\n[错误] 缺少依赖 pyJianYingDraft。\n"
        "       请先执行：pip install pyJianYingDraft\n"
        "       如果下载很慢，可以加国内镜像：\n"
        "       pip install pyJianYingDraft -i https://pypi.tuna.tsinghua.edu.cn/simple\n"
        f"\n       原始错误：{exc}\n"
    )
    sys.exit(2)

# 读加密草稿需要「维护版 fork」提供的 codec（原版 PyPI 包没有这个类）。
# 没有也不影响生成草稿，只是读不了加密草稿。
try:
    from pyJianYingDraft import DraftCryptoConfig, JianyingDraftCryptoCodec

    HAS_CRYPTO_CODEC = True
except ImportError:  # 原版 pyJianYingDraft
    DraftCryptoConfig = None  # type: ignore[assignment]
    JianyingDraftCryptoCodec = None  # type: ignore[assignment]
    HAS_CRYPTO_CODEC = False


# ---------------------------------------------------------------------------
# 版本警告文案（终端与注释共用）
# ---------------------------------------------------------------------------
VERSION_WARNING = (
    "此脚本基于 pyJianYingDraft 生成草稿，如果你的剪映版本过高（如剪映7及以上），"
    "可能会导致草稿无法打开或报错。建议使用剪映6及以下版本。"
)

MICRO = 1_000_000  # 1 秒 = 1,000,000 微秒

KEEP_WORDS = {"keep", "保留", "留", "保留片段"}
CUT_WORDS = {"cut", "删除", "删", "剪切", "去除", "删除片段"}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
class DraftError(Exception):
    """可预期的、面向用户的错误。"""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def setup_console_encoding() -> None:
    """让中文在 Windows 控制台里正常显示。"""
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


def fmt_seconds(us: int) -> str:
    """微秒 -> 秒的展示字符串"""
    return f"{us / MICRO:.3f}s"


def fmt_timecode(us: int) -> str:
    """微秒 -> HH:MM:SS.mmm（负数按 0 处理）"""
    us = max(0, int(us))
    total_ms = int(round(us / 1000.0))
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def fmt_duration(us: int) -> str:
    """微秒 -> 人话时长，例如 1小时23分45秒"""
    seconds = max(0.0, us / MICRO)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    if h:
        return f"{h}小时{m}分{s:05.2f}秒"
    if m:
        return f"{m}分{s:05.2f}秒"
    return f"{s:.2f}秒"


# ---------------------------------------------------------------------------
# 时间解析：全部统一转成「微秒」(us)
# ---------------------------------------------------------------------------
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


def timecode_to_us(value: Any, *, field: str = "时间") -> int:
    """
    把各种写法的的时间码统一转换成「微秒」(int)。

    支持：
        "00:00:15" / "00:08:05.250" / "1:02:03"   -> HH:MM:SS（也接受 MM:SS）
        "8:05"（分:秒）  / "15"（纯秒） / 15 / 15.5（纯秒数）
        "12.5s" / "1h2m3s" / "90秒"

    为什么是微秒：剪映草稿底层所有时间都是微秒（us），1 秒 = 1_000_000 us。
    """
    if isinstance(value, bool):
        raise DraftError(f"{field} 不是合法时间：{value!r}")

    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise DraftError(f"{field} 为空字符串")
        plain = text.replace(" ", "")
        if re.fullmatch(_NUM, plain):
            seconds = _to_float(plain)
        else:
            match = _COLON_RE.match(text)
            if match:
                g1, g2, g3 = match.group(1), match.group(2), match.group(3)
                if g3 is not None:  # H:M:S
                    seconds = _to_float(g1) * 3600 + _to_float(g2) * 60 + _to_float(g3)
                else:  # M:S
                    seconds = _to_float(g1) * 60 + _to_float(g2)
            else:
                match = _UNIT_RE.match(text)
                if not match or (match.group(1) is None
                                 and match.group(2) is None
                                 and match.group(3) is None):
                    raise DraftError(
                        f"{field} 不是合法时间：{value!r}"
                        "（支持 00:00:15、8:05、15、15.5、1h2m3s 等写法）"
                    )
                hours = _to_float(match.group(1) or 0)
                minutes = _to_float(match.group(2) or 0)
                secs = _to_float(match.group(3) or 0)
                seconds = hours * 3600 + minutes * 60 + secs
    else:
        raise DraftError(f"{field} 不是合法时间：{value!r}")

    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        raise DraftError(f"{field} 不是有限数值：{value!r}")
    if seconds < 0:
        raise DraftError(f"{field} 不能为负数：{value!r}")
    return int(round(seconds * MICRO))


# ---------------------------------------------------------------------------
# 剪映草稿目录探测
# ---------------------------------------------------------------------------
def _env_dir(name: str) -> Optional[Path]:
    raw = os.environ.get(name)
    return Path(raw) if raw else None


def detect_draft_dir() -> Optional[Path]:
    """
    自动探测剪映的草稿文件夹。

    常见位置（Windows）：
        %LOCALAPPDATA%\\JianyingPro\\User Data\\Projects\\com.lveditor.draft
        %APPDATA%\\JianyingPro\\User Data\\Projects\\com.lveditor.draft
        %LOCALAPPDATA%\\CapCut\\User Data\\Projects\\com.lveditor.draft   （国际版）
    """
    candidates: List[Path] = []
    local = _env_dir("LOCALAPPDATA")
    roaming = _env_dir("APPDATA")
    userprofile = _env_dir("USERPROFILE")

    for base in (local, roaming):
        if base is None:
            continue
        candidates += [
            base / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft",
            base / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft",
        ]
    if local is not None:
        # 部分版本直接放在 Projects 下
        candidates += [
            local / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft",
            local / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft",
        ]
    if userprofile is not None:
        candidates += [
            userprofile / "AppData" / "Local" / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft",
        ]

    seen = set()
    for cand in candidates:
        try:
            key = str(cand).lower()
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        if cand.is_dir():
            return cand
    return None


def detect_jianying_version() -> Optional[str]:
    """探测本机安装的剪映版本（读 %LOCALAPPDATA%\\JianyingPro\\Apps 下的版本目录名）。"""
    local = _env_dir("LOCALAPPDATA")
    if local is None:
        return None
    apps = local / "JianyingPro" / "Apps"
    if not apps.is_dir():
        return None
    versions: List[str] = []
    try:
        for item in apps.iterdir():
            if item.is_dir() and re.match(r"^\d+\.", item.name):
                versions.append(item.name)
    except OSError:
        return None
    if not versions:
        return None

    def sort_key(name: str) -> Tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", name))

    try:
        return sorted(versions, key=sort_key)[-1]
    except Exception:
        return versions[-1]


def version_major(version: Optional[str]) -> Optional[int]:
    if not version:
        return None
    match = re.match(r"^(\d+)", version)
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# 读取已有剪映工程（明文草稿直接读；加密草稿尝试用剪映 DLL 解密）
# ---------------------------------------------------------------------------
def detect_jy_install_dir() -> Optional[Path]:
    """
    找剪映的安装目录（需要其中带 videoeditor.dll，维护版 fork 靠它解密草稿）。
    返回版本号最高的那个目录。
    """
    local = _env_dir("LOCALAPPDATA")
    if local is None:
        return None
    apps = local / "JianyingPro" / "Apps"
    if not apps.is_dir():
        return None

    found: List[Path] = []
    try:
        for item in apps.iterdir():
            if item.is_dir() and (item / "videoeditor.dll").is_file():
                found.append(item)
    except OSError:
        return None
    if not found:
        return None

    def sort_key(path: Path) -> Tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", path.name))

    try:
        return sorted(found, key=sort_key)[-1]
    except Exception:
        return found[-1]


def build_crypto_codec(logger, jy_install_dir: Optional[str] = None):
    """构造维护版的加密草稿 codec；原版库或找不到 DLL 时返回 None。"""
    if not HAS_CRYPTO_CODEC:
        logger("（当前安装的是原版 pyJianYingDraft，不支持加密草稿解码）")
        return None
    install_dir = Path(jy_install_dir) if jy_install_dir else detect_jy_install_dir()
    if install_dir is None or not (install_dir / "videoeditor.dll").is_file():
        logger("（没找到带 videoeditor.dll 的剪映安装目录，无法解密）")
        return None
    logger(f"用于解密的剪映目录：{install_dir}")
    try:
        return JianyingDraftCryptoCodec(
            DraftCryptoConfig(jy_install_dir=str(install_dir))
        )
    except Exception as exc:  # codec 构造失败不应让整个脚本挂掉
        logger(f"（构造解密 codec 失败：{exc}）")
        return None


def make_draft_folder(draft_dir: Path, codec) -> DraftFolder:
    """兼容原版（只有 fallback_loader）/ 维护版（content_codec）的 DraftFolder 构造。"""
    if codec is not None:
        try:
            return DraftFolder(str(draft_dir), content_codec=codec)
        except TypeError:
            pass
    return DraftFolder(str(draft_dir))


def draft_content_kind(draft_path: Path) -> str:
    """判断草稿主文件是明文 JSON 还是加密：返回 json / encrypted / missing"""
    for name in ("draft_content.json", "draft_info.json"):
        path = draft_path / name
        if not path.is_file():
            continue
        try:
            with open(path, "rb") as fh:
                head = fh.read(16).lstrip(b"\xef\xbb\xbf \r\n\t")
        except OSError:
            return "missing"
        return "json" if head.startswith(b"{") else "encrypted"
    return "missing"


def list_drafts_in(draft_dir: Path, logger) -> int:
    """列出草稿目录下所有草稿，并标注主文件是明文还是加密。"""
    entries = []
    try:
        for item in sorted(draft_dir.iterdir(), key=lambda p: p.name):
            if not item.is_dir() or item.name.startswith("."):
                continue
            content_path = None
            for name in ("draft_content.json", "draft_info.json"):
                candidate = item / name
                if candidate.is_file():
                    content_path = candidate
                    break
            if content_path is None:
                continue
            stat = content_path.stat()
            entries.append({
                "name": item.name,
                "size": stat.st_size,
                "kind": draft_content_kind(item),
                "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    except OSError as exc:
        raise DraftError(f"无法读取草稿目录：{exc}") from exc

    if not entries:
        logger(f"草稿目录里没有找到任何草稿：{draft_dir}")
        return 0

    encrypted = sum(1 for e in entries if e["kind"] == "encrypted")
    logger("=" * 96)
    logger(f"草稿目录：{draft_dir}")
    logger(f"共 {len(entries)} 个草稿，其中 {len(entries) - encrypted} 个明文、{encrypted} 个加密")
    logger("=" * 96)
    logger(f"{'状态':<6} {'主文件大小':>14}  {'修改时间':<17} 草稿名")
    logger("-" * 96)
    for entry in entries:
        flag = {"json": "明文", "encrypted": "加密", "missing": "缺失"}.get(entry["kind"], "?")
        logger(f"{flag:<6} {entry['size']:>14,}  {entry['mtime']:<17} {entry['name']}")
    logger("-" * 96)
    logger("说明：明文草稿可以被本脚本读取（--inspect-draft）；加密草稿需要剪映 10.3~10.6.5")
    logger("      配合维护版 pyJianYingDraft 的 codec 才可能读出，版本更高时通常会解密失败。")
    return 0


def inspect_draft_in(draft_dir: Path, name: str, logger,
                     jy_install_dir: Optional[str]) -> int:
    """读取并打印一个已有草稿的结构（轨道 / 片段 / 素材）。只读，不修改草稿。"""
    draft_path = draft_dir / name
    if not draft_path.is_dir():
        raise DraftError(f"草稿不存在：{draft_path}")

    kind = draft_content_kind(draft_path)
    logger(f"草稿：{name}")
    logger(f"路径：{draft_path}")
    kind_text = {"json": "明文 JSON", "encrypted": "加密（剪映新版本格式）"}.get(kind, "缺失")
    logger(f"主文件状态：{kind_text}")
    if kind == "missing":
        raise DraftError("这个草稿目录里没有 draft_content.json / draft_info.json，可能不是合法草稿")

    codec = None
    if kind == "encrypted":
        logger("")
        logger("检测到加密草稿，尝试用剪映自带的 videoeditor.dll 解密 ...")
        codec = build_crypto_codec(logger, jy_install_dir)
        if codec is None:
            raise DraftError(
                "这个草稿是加密的，当前环境无法解密。\n"
                "  可行的条件：剪映 10.3 ~ 10.6.5 + 维护版 fork（aoguai/pyJianYingDraft）\n"
                "  你机器上的剪映是 10.7 / 11.7，实测解密返回空内容（高版本算法已变）。\n"
                "  替代方案：装剪映 6 及以下版本（草稿是明文），或改用 rough_cut.py 直接出片。",
                code=3,
            )

    folder = make_draft_folder(draft_dir, codec)
    try:
        script = folder.load_template(name)
    except Exception as exc:
        if kind == "encrypted":
            version = detect_jianying_version() or "未知"
            raise DraftError(
                "读取加密草稿失败：当前剪映版本的加密算法不被支持。\n"
                f"  你的剪映版本：{version}\n"
                "  已实测：剪映 11.7 调用 videoeditor.dll 解密返回空内容"
                "（ok_flag=True, output_len=0），属于高版本算法变更。\n"
                "  维护版 codec 的验证范围：剪映 10.3.0 ~ 10.6.5。\n"
                "\n"
                "  替代方案：\n"
                "    1) 装一个剪映 6 及以下版本（草稿是明文），再用 --inspect-draft 读取；\n"
                "    2) 不经过剪映，直接用 rough_cut.py 按时间码切出 MP4；\n"
                "    3) 若必须用剪映高版本，只能手工在剪映里操作。\n"
                f"\n  原始错误：{type(exc).__name__}: {exc}",
                code=3,
            ) from exc
        raise DraftError(
            f"读取草稿失败：{type(exc).__name__}: {exc}", code=3
        ) from exc

    tracks = script.content.get("tracks", [])
    materials = script.content.get("materials", {})
    logger("")
    logger("=" * 78)
    logger(f"画布：{script.width} x {script.height} @ {script.fps}fps")
    logger(f"总时长：{script.duration / MICRO:.3f}s")
    logger(f"轨道数：{len(tracks)}")
    logger("")
    video_segments = 0
    for index, track in enumerate(tracks):
        segs = track.get("segments", [])
        logger(f"  轨道[{index}] type={track.get('type')}  片段数={len(segs)}")
        if track.get("type") == "video":
            video_segments += len(segs)
        for seg in segs[:5]:
            src = seg.get("source_timerange") or {}
            tgt = seg.get("target_timerange") or {}
            logger(
                f"      素材 {int(src.get('start', 0)) / MICRO:8.3f}s"
                f" +{int(src.get('duration', 0)) / MICRO:7.3f}s"
                f"  ->  轨道 {int(tgt.get('start', 0)) / MICRO:8.3f}s"
                f" +{int(tgt.get('duration', 0)) / MICRO:7.3f}s"
            )
        if len(segs) > 5:
            logger(f"      ...（还有 {len(segs) - 5} 个片段）")

    logger("")
    logger("素材统计：")
    for key, value in materials.items():
        if isinstance(value, list) and value:
            logger(f"  {key}: {len(value)}")
    videos = materials.get("videos") or materials.get("video") or []
    if videos:
        logger("")
        logger("视频素材路径（前 20 个）：")
        for item in videos[:20]:
            logger(f"  - {item.get('path') or item.get('material_name')}")

    logger("")
    logger(f"结论：这个草稿{'可读' if kind == 'json' else '已成功解密'}，"
           f"共有 {video_segments} 个视频片段。")
    logger("注意：本功能只读，不会修改原草稿。")
    return 0


# ---------------------------------------------------------------------------
# 时间线读取与校验
# ---------------------------------------------------------------------------
class Clip:
    __slots__ = ("action", "start_us", "end_us", "index", "raw_start", "raw_end", "source")

    def __init__(self, action: str, start_us: int, end_us: int, index: int,
                 raw_start: Any = None, raw_end: Any = None,
                 source: Optional[str] = None):
        self.action = action
        self.start_us = start_us
        self.end_us = end_us
        self.index = index
        self.raw_start = raw_start
        self.raw_end = raw_end
        # 该片段来自哪个源视频（绝对路径）；None 表示用 JSON 顶层 / 命令行给的默认源
        self.source = source

    @property
    def duration_us(self) -> int:
        return self.end_us - self.start_us


class Timeline:
    __slots__ = ("clips", "source")

    def __init__(self, clips: List[Clip], source: Optional[str] = None):
        self.clips = clips
        self.source = source


def read_text_auto(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise DraftError(f"无法解码 JSON 文件（尝试过 UTF-8 / GBK）：{path}")


def load_timeline(json_path: Path) -> Timeline:
    if not json_path.exists():
        raise DraftError(f"找不到 JSON 文件：{json_path}")
    if not json_path.is_file():
        raise DraftError(f"JSON 路径不是文件：{json_path}")

    try:
        data = json.loads(read_text_auto(json_path))
    except json.JSONDecodeError as exc:
        raise DraftError(
            f"JSON 解析失败：{json_path}\n  第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}"
        ) from exc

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
        raise DraftError('JSON 顶层必须是对象（形如 {"clips": [...]}）或数组')

    if not isinstance(clips_raw, list) or not clips_raw:
        raise DraftError("JSON 里没有 clips 数组（或 clips 为空）")

    clips: List[Clip] = []
    for i, item in enumerate(clips_raw):
        if not isinstance(item, dict):
            raise DraftError(f"第 {i + 1} 个片段不是对象：{item!r}")
        raw_action = item.get("action", item.get("type"))
        if not isinstance(raw_action, str) or not raw_action.strip():
            raise DraftError(f"第 {i + 1} 个片段缺少 action 字段：{item!r}")
        action = raw_action.strip().lower()
        if action in KEEP_WORDS:
            action = "keep"
        elif action in CUT_WORDS:
            action = "cut"
        else:
            raise DraftError(
                f"第 {i + 1} 个片段的 action 无法识别：{raw_action!r}（只支持 keep / cut）"
            )

        if "start" not in item or "end" not in item:
            raise DraftError(f"第 {i + 1} 个片段缺少 start / end：{item!r}")

        start_us = timecode_to_us(item["start"], field=f"第 {i + 1} 个片段的 start")
        end_us = timecode_to_us(item["end"], field=f"第 {i + 1} 个片段的 end")
        if end_us <= start_us:
            raise DraftError(
                f"第 {i + 1} 个片段（{action}）的 end 必须大于 start："
                f"{item['start']!r} -> {item['end']!r}"
            )

        # 单个片段可以自带 source（多素材场景），相对路径按 JSON 所在目录解析
        clip_source: Optional[str] = None
        for key in ("source", "input", "file", "video"):
            raw_value = item.get(key)
            if isinstance(raw_value, str) and raw_value.strip():
                p = Path(raw_value.strip()).expanduser()
                if not p.is_absolute():
                    p = json_path.parent / p
                clip_source = str(p)
                break
            if raw_value is not None and not isinstance(raw_value, str):
                raise DraftError(
                    f"第 {i + 1} 个片段的 source 必须是字符串路径：{raw_value!r}"
                )

        clips.append(Clip(action, start_us, end_us, i, item["start"], item["end"],
                          source=clip_source))

    return Timeline(clips=clips, source=source)


def find_overlaps(clips: Sequence[Clip]) -> List[Tuple[Clip, Clip, int]]:
    ordered = sorted(clips, key=lambda c: (c.start_us, c.end_us))
    overlaps: List[Tuple[Clip, Clip, int]] = []
    for a, b in zip(ordered, ordered[1:]):
        if b.start_us < a.end_us:
            overlaps.append((a, b, min(a.end_us, b.end_us) - b.start_us))
    return overlaps


def validate_clips(timeline: Timeline, materials: Dict[str, VideoMaterial],
                   allow_overlap: bool = False) -> List[Clip]:
    """
    校验 keep/cut 片段，返回按顺序要放进轨道的 keep 片段列表。

    支持多素材：重叠只在「同一个源视频」的片段之间检查，不同视频互不影响；
    每个片段的越界校验对照它自己那个源视频的时长。
    """
    keeps = [c for c in timeline.clips if c.action == "keep"]
    cuts = [c for c in timeline.clips if c.action == "cut"]

    if not keeps:
        raise DraftError('JSON 里没有任何 action="keep" 的片段，没有东西可以剪')

    # 按源分组（同一个视频里的片段才需要比较时间区间）
    groups: Dict[str, List[Clip]] = {}
    for clip in timeline.clips:
        groups.setdefault(clip.source or "", []).append(clip)

    problems: List[str] = []
    for src, group_clips in groups.items():
        label = f"（源：{Path(src).name}）" if src else ""
        g_keeps = [c for c in group_clips if c.action == "keep"]
        g_cuts = [c for c in group_clips if c.action == "cut"]
        for name, grp in (("keep", g_keeps), ("cut", g_cuts)):
            for a, b, amount in find_overlaps(grp):
                problems.append(
                    f"{name} 片段重叠{label}：第 {a.index + 1} 段 "
                    f"[{fmt_timecode(a.start_us)} - {fmt_timecode(a.end_us)}] 与第 {b.index + 1} 段 "
                    f"[{fmt_timecode(b.start_us)} - {fmt_timecode(b.end_us)}] 重叠了 {fmt_seconds(amount)}"
                )
        for k in g_keeps:
            for c in g_cuts:
                overlap = min(k.end_us, c.end_us) - max(k.start_us, c.start_us)
                if overlap > 0:
                    problems.append(
                        f"keep 与 cut 重叠{label}：第 {k.index + 1} 段（keep）"
                        f"[{fmt_timecode(k.start_us)} - {fmt_timecode(k.end_us)}] 与第 {c.index + 1} 段（cut）"
                        f"[{fmt_timecode(c.start_us)} - {fmt_timecode(c.end_us)}] 重叠了 {fmt_seconds(overlap)}"
                    )

    if problems:
        detail = "\n  ".join(problems)
        if allow_overlap:
            print(f"[警告] 检测到片段重叠，但已指定 --allow-overlap，继续生成：\n  {detail}")
        else:
            raise DraftError(
                "JSON 中的片段存在重叠，已终止：\n  " + detail
                + "\n（如果确认要按重叠方式硬拼，可加 --allow-overlap）"
            )

    # 越界校验：素材时长来自 pymediainfo，允许 50ms 的容器误差
    tolerance_us = 50_000
    for c in timeline.clips:
        material = materials.get(c.source or "")
        if material is None:
            raise DraftError(f"第 {c.index + 1} 个片段的源视频没有加载：{c.source}")
        media_duration_us = material.duration
        src_name = Path(c.source or "").name
        if c.start_us >= media_duration_us + tolerance_us:
            raise DraftError(
                f"第 {c.index + 1} 个片段（{c.action}，源 {src_name}）的 "
                f"start={fmt_timecode(c.start_us)} 已超出该视频总时长 "
                f"{fmt_timecode(media_duration_us)}，已终止"
            )
        if c.end_us > media_duration_us + tolerance_us:
            raise DraftError(
                f"第 {c.index + 1} 个片段（{c.action}，源 {src_name}）的 "
                f"end={fmt_timecode(c.end_us)} 超出该视频总时长 "
                f"{fmt_timecode(media_duration_us)}（超出 {fmt_seconds(c.end_us - media_duration_us)}），已终止"
            )

    # 只超出一点点（容器时长误差）时，截到素材末尾
    for c in keeps:
        material = materials.get(c.source or "")
        if material is None:
            continue
        if c.end_us > material.duration:
            print(
                f"[提示] 第 {c.index + 1} 段终点 {fmt_timecode(c.end_us)} 略超出素材时长，"
                f"已自动截到 {fmt_timecode(material.duration)}"
            )
            c.end_us = material.duration
        if c.duration_us <= 0:
            raise DraftError(f"第 {c.index + 1} 段截断后长度为 0，请检查时间码")

    return keeps


# ---------------------------------------------------------------------------
# 草稿名处理（绝不覆盖）
# ---------------------------------------------------------------------------
_ILLEGAL_NAME_CHARS = r'\/:*?"<>|'


def sanitize_draft_name(name: str) -> str:
    cleaned = "".join("_" if ch in _ILLEGAL_NAME_CHARS else ch for ch in name).strip()
    cleaned = cleaned.strip(". ")
    return cleaned or "粗剪草稿"


def pick_draft_name(folder: DraftFolder, base_name: str) -> str:
    """
    选一个一定不存在的草稿名。

    规则：优先用 base_name；若已存在则追加时间戳；若还冲突就再加序号。
    绝不覆盖用户已有草稿。
    """
    base = sanitize_draft_name(base_name)
    if not folder.has_draft(base):
        return base
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = f"{base}_{stamp}"
    if not folder.has_draft(candidate):
        return candidate
    index = 1
    while folder.has_draft(f"{candidate}_{index}"):
        index += 1
    return f"{candidate}_{index}"


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="make_jianying_draft.py",
        description=(
            "根据 JSON 时间码生成剪映草稿工程（不是渲染 MP4），"
            "生成后可在剪映里继续精剪。依赖：pip install pyJianYingDraft"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  # 生成草稿\n"
            "  python make_jianying_draft.py -j timeline.json -i \"素材.mp4\"\n"
            "  python make_jianying_draft.py -j timeline.json -i \"素材.mp4\" --draft-dir \"D:\\剪映草稿\"\n"
            "  python make_jianying_draft.py -j timeline.json -i \"素材.mp4\" --dry-run\n"
            "\n"
            "  # 读取已有工程（只读，不会修改）\n"
            "  python make_jianying_draft.py --list-drafts\n"
            "  python make_jianying_draft.py --inspect-draft \"10月27日\"\n"
        ),
    )
    parser.add_argument("-j", "--json", metavar="FILE",
                        help="时间线 JSON（{\"clips\": [...]}），生成草稿时必填")
    parser.add_argument("-i", "--input", metavar="FILE",
                        help="源视频路径（可省略，此时读 JSON 顶层 source 字段）")
    parser.add_argument("--list-drafts", action="store_true",
                        help="列出草稿目录里的所有草稿，并标注明文/加密（只读）")
    parser.add_argument("--inspect-draft", metavar="NAME",
                        help="读取并打印一个已有草稿的结构（只读，不会修改）")
    parser.add_argument("--jy-install-dir", metavar="DIR",
                        help="剪映安装目录（解密加密草稿时用，默认自动探测）")
    parser.add_argument("--draft-dir", metavar="DIR",
                        help="剪映草稿文件夹（默认自动探测）")
    parser.add_argument("--draft-name", metavar="NAME",
                        help="草稿名（默认「粗剪_视频文件名」）")
    parser.add_argument("--width", type=int, default=0,
                        help="画布宽度，默认按素材方向自动选 1920（横屏）或 1080（竖屏）")
    parser.add_argument("--height", type=int, default=0,
                        help="画布高度，默认按素材方向自动选 1080（横屏）或 1920（竖屏）")
    parser.add_argument("--resolution", choices=("1080p", "2k", "4k"), default=None,
                        help="画布分辨率预设：1080p=1920x1080、2k=2560x1440、4k=3840x2160"
                             "（竖屏素材自动交换宽高；优先级低于 --width/--height）")
    parser.add_argument("--fps", type=int, default=30, help="草稿帧率（默认 30）")
    parser.add_argument("--allow-overlap", action="store_true",
                        help="片段重叠时只警告不终止（默认终止）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印将要做的事，不创建草稿")
    parser.add_argument("--log", metavar="FILE", help="把终端输出同时写入日志文件")
    parser.add_argument("--version", action="version", version=f"make_jianying_draft.py {VERSION}")
    return parser.parse_args(argv)


class Logger:
    def __init__(self, path: Optional[Path] = None):
        self._fh = None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(path, "w", encoding="utf-8-sig", errors="replace")

    def __call__(self, message: str = "") -> None:
        print(message, flush=True)
        if self._fh:
            self._fh.write(message + "\n")
            self._fh.flush()

    def close(self) -> None:
        if self._fh:
            try:
                self._fh.close()
            finally:
                self._fh = None


def resolve_default_source(args: argparse.Namespace, timeline: Timeline,
                           json_path: Path) -> Optional[Path]:
    """
    解析「默认源视频」：命令行 -i 优先，其次 JSON 顶层 source。

    多素材场景下，片段可以各自带 source；默认源只是给没写 source 的片段兜底，
    所以这里允许返回 None（没人用默认源时不算错）。
    """
    raw = args.input or timeline.source
    if not raw:
        return None
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", raw):
        raise DraftError("本工具只处理本地文件，不支持网络 URL")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if args.input:
            path = Path.cwd() / path
        else:
            path = json_path.parent / path
    return path.resolve()


def attach_sources(timeline: Timeline, default_source: Optional[Path]) -> List[str]:
    """
    给每个片段确定最终源视频路径，返回去重后的源列表（按首次出现顺序）。

    规则：片段自己的 source 优先；否则用默认源；两者都没有就报错。
    """
    sources: List[str] = []
    seen = set()
    for clip in timeline.clips:
        if clip.source is None:
            if default_source is None:
                raise DraftError(
                    f"第 {clip.index + 1} 个片段没有指定 source，也没有全局默认源。\n"
                    "请在 JSON 顶层加 \"source\": \"视频路径\"，或给该片段加 "
                    "\"source\": \"视频路径\"，或用 -i 指定默认视频。"
                )
            clip.source = str(default_source)
        path = Path(clip.source)
        if not path.is_file():
            raise DraftError(f"第 {clip.index + 1} 个片段的源视频不存在：{path}")
        if clip.source not in seen:
            seen.add(clip.source)
            sources.append(clip.source)
    return sources


def resolve_draft_dir(args: argparse.Namespace, logger: Logger) -> Path:
    if args.draft_dir:
        path = Path(args.draft_dir).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.exists():
            logger(f"指定的草稿文件夹不存在，自动创建：{path}")
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise DraftError(f"无法创建草稿文件夹：{path}\n{exc}") from exc
        if not path.is_dir():
            raise DraftError(f"指定的草稿路径不是文件夹：{path}")
        return path

    # 环境变量 JY_DRAFT_DIR：不传 --draft-dir 时的显式覆盖（也方便脚本化调用）
    env_value = os.environ.get("JY_DRAFT_DIR", "").strip()
    if env_value:
        path = Path(env_value).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DraftError(f"无法创建 JY_DRAFT_DIR 指定的草稿文件夹：{path}\n{exc}") from exc
        logger(f"使用环境变量 JY_DRAFT_DIR 指定的草稿文件夹：{path}")
        return path

    detected = detect_draft_dir()
    if detected is not None:
        logger(f"自动探测到剪映草稿文件夹：{detected}")
        # 剪映的 JianyingPro 目录常是指向别的盘的 Junction/软链，
        # 这里把实际位置也提示一下，避免用户以为草稿跑丢了。
        try:
            real = detected.resolve()
            if str(real).lower() != str(detected).lower():
                logger(f"  （这个路径是符号链接/junction，实际指向：{real}）")
                logger("  （通过上面的原始路径读写即可，剪映自己就认这个路径）")
        except OSError:
            pass
        return detected

    raise DraftError(
        "没能自动找到剪映的草稿文件夹。\n"
        "请用 --draft-dir 手动指定，Windows 上常见位置是：\n"
        "  C:\\Users\\你的用户名\\AppData\\Local\\JianyingPro\\User Data\\Projects\\com.lveditor.draft\n"
        "（如果没装剪映，可以先随便建一个空文件夹传给 --draft-dir，草稿就生成在那里）"
    )


RESOLUTION_PRESETS = {
    "1080p": (1920, 1080),
    "2k": (2560, 1440),
    "4k": (3840, 2160),
}


def resolution_tag(width: int, height: int) -> str:
    """给草稿名用的分辨率标签，例如 4K / 2K / 1080P。"""
    for tag, (w, h) in RESOLUTION_PRESETS.items():
        if (width, height) in ((w, h), (h, w)):
            return tag.upper()
    return f"{width}x{height}"


def resolve_canvas(args: argparse.Namespace, material: VideoMaterial) -> Tuple[int, int]:
    """决定画布分辨率：--width/--height > --resolution 预设 > 默认 1080P（方向跟随素材）。"""
    width, height = args.width, args.height
    preset = getattr(args, "resolution", None)

    if width <= 0 and height <= 0 and preset:
        base_w, base_h = RESOLUTION_PRESETS[preset]
        if material.height > material.width:
            return base_h, base_w  # 竖屏素材交换宽高
        return base_w, base_h

    if width <= 0 and height <= 0:
        if material.height > material.width:
            return 1080, 1920  # 竖屏素材
        return 1920, 1080      # 横屏素材
    if width <= 0:
        # 只给了高度，按素材宽高比推算
        rate = (material.width / material.height) if material.height else (16 / 9)
        width = int(round(height * rate))
    if height <= 0:
        rate = (material.height / material.width) if material.width else (9 / 16)
        height = int(round(width * rate))
    if width <= 0 or height <= 0:
        raise DraftError(f"画布分辨率不合法：{width}x{height}")
    return width, height


def print_plan(keeps: Sequence[Clip], materials: Dict[str, VideoMaterial],
               draft_dir: Path, draft_name: str, width: int, height: int, fps: int,
               logger: Logger) -> None:
    logger("=" * 78)
    logger(f"make_jianying_draft.py v{VERSION} —— 生成剪映草稿工程")
    logger("=" * 78)

    # 按首次出现顺序列出用到的源视频
    used_sources: List[str] = []
    for clip in keeps:
        if clip.source not in used_sources:
            used_sources.append(clip.source)
    multi = len(used_sources) > 1
    logger(f"源视频  : 共 {len(used_sources)} 个" if multi else f"源视频  : {used_sources[0]}")
    for src in used_sources:
        m = materials[src]
        mark = "  -" if multi else "          "
        logger(f"{mark} {src}")
        logger(f"{mark}   {fmt_duration(m.duration)} | {m.width}x{m.height}")
    logger(f"草稿目录: {draft_dir}")
    logger(f"草稿名  : {draft_name}")
    logger(f"画布    : {width}x{height} @ {fps}fps")
    logger("")
    logger(f"保留片段（共 {len(keeps)} 段，合计 {fmt_duration(sum(c.duration_us for c in keeps))}）：")
    if multi:
        logger("  #   源视频              原时间码(JSON)        素材区间                    ->  草稿时间轴")
        logger("  --  ------------------  --------------------  --------------------------  --------------------------")
    else:
        logger("  #   原时间码(JSON)                 素材区间                    ->  草稿时间轴")
        logger("  --  -----------------------------  --------------------------  --------------------------")
    cursor = 0
    for i, clip in enumerate(keeps):
        raw = f"{clip.raw_start} -> {clip.raw_end}"
        if multi:
            src_name = Path(clip.source).name
            if len(src_name) > 18:
                src_name = src_name[:15] + "..."
            logger(
                f"  {i + 1:<2}  {src_name:<18}    {raw:<20}"
                f"  {fmt_timecode(clip.start_us)} - {fmt_timecode(clip.end_us)}"
                f"  ->  {fmt_timecode(cursor)} - {fmt_timecode(cursor + clip.duration_us)}"
            )
        else:
            logger(
                f"  {i + 1:<2}  {raw:<30}"
                f"  {fmt_timecode(clip.start_us)} - {fmt_timecode(clip.end_us)}"
                f"  ->  {fmt_timecode(cursor)} - {fmt_timecode(cursor + clip.duration_us)}"
            )
        cursor += clip.duration_us
    logger("")


def build_draft(keeps: Sequence[Clip], materials: Dict[str, VideoMaterial],
                folder: DraftFolder, draft_name: str, width: int, height: int, fps: int,
                logger: Logger) -> Tuple[Any, Path]:
    """
    创建草稿、加视频轨道、按顺序把 keep 片段追加进去。

    时间轴规则：
        * 所有 keep 片段依次首尾相接（cursor 累加），cut 掉的部分不会出现在草稿里；
        * 每个片段用 source_timerange 指定它在「自己那个源视频」里的区间；
        * 支持多素材：不同片段可以来自不同视频文件，会拼到同一条轨道上。
    """
    script = folder.create_draft(draft_name, width, height, fps)
    track = script.append_track(TrackSpec(TrackType.video))

    added_sources: List[str] = []
    cursor = 0  # 草稿时间轴上的游标（微秒）
    for i, clip in enumerate(keeps):
        material = materials[clip.source]
        if clip.source not in added_sources:
            script.add_material(material)
            added_sources.append(clip.source)

        duration = clip.duration_us
        segment = VideoSegment(
            material,
            trange(cursor, duration),                           # 在草稿时间轴上的位置
            source_timerange=trange(clip.start_us, duration),   # 在该源素材里的区间
        )
        try:
            script.add_segment(segment, track)
        except Exception as exc:  # 兜底：给出带段号的错误信息
            raise DraftError(
                f"第 {i + 1} 段加入轨道失败：{exc}\n"
                f"  源：{clip.source}\n"
                f"  素材区间 [{fmt_timecode(clip.start_us)} - {fmt_timecode(clip.end_us)}]"
                f"（{fmt_seconds(duration)}）",
                code=1,
            ) from exc
        src_name = Path(clip.source).name if len(added_sources) > 1 else ""
        prefix = f"[{src_name}] " if src_name else ""
        logger(
            f"  [{i + 1}/{len(keeps)}] {prefix}{fmt_timecode(clip.start_us)} - "
            f"{fmt_timecode(clip.end_us)}（{fmt_seconds(duration)}）"
            f" -> 草稿 {fmt_timecode(cursor)}"
        )
        cursor += duration

    script.save()
    draft_path = Path(folder.folder_path) / draft_name
    return script, draft_path


def verify_draft(draft_path: Path, expected_segments: int,
                 expected_duration_us: int, logger) -> None:
    """生成后自检：草稿主文件存在、片段数正确、总时长正确。

    兼容两种主文件名：剪映 6+ 的 draft_info.json / 旧版的 draft_content.json。
    """
    content_path: Optional[Path] = None
    for name in ("draft_info.json", "draft_content.json"):
        candidate = draft_path / name
        if candidate.is_file():
            content_path = candidate
            break
    meta_path = draft_path / "draft_meta_info.json"

    if content_path is None:
        raise DraftError(
            f"草稿主文件没有生成成功（draft_info.json / draft_content.json 都不存在）：{draft_path}",
            code=1,
        )
    if not meta_path.is_file():
        raise DraftError(f"草稿元信息文件没有生成成功：{meta_path}", code=1)

    try:
        content = json.loads(content_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DraftError(f"生成的 {content_path.name} 读取失败：{exc}", code=1) from exc

    segments_total = 0
    for track in content.get("tracks", []):
        segments_total += len(track.get("segments", []))
    duration = int(content.get("duration") or 0)

    logger("")
    logger("生成结果自检：")
    logger(f"  {content_path.name:<20}: {content_path.stat().st_size:,} 字节")
    logger(f"  draft_meta_info.json : {meta_path.stat().st_size:,} 字节")
    logger(f"  轨道片段数           : {segments_total}（预期 {expected_segments}）")
    logger(f"  草稿总时长           : {duration / MICRO:.3f}s（预期 {expected_duration_us / MICRO:.3f}s）")

    if segments_total != expected_segments:
        raise DraftError(
            f"片段数不对：实际 {segments_total}，预期 {expected_segments}", code=1
        )
    if abs(duration - expected_duration_us) > 100_000:
        raise DraftError(
            f"草稿总时长不对：实际 {duration / MICRO:.3f}s，"
            f"预期 {expected_duration_us / MICRO:.3f}s",
            code=1,
        )


def run(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    setup_console_encoding()
    logger = Logger(Path(args.log).expanduser() if args.log else None)
    created_path: Optional[Path] = None
    success = False

    try:
        logger("")
        logger("!" * 78)
        logger("[版本警告] " + VERSION_WARNING)
        logger("!" * 78)
        logger("")

        version = detect_jianying_version()
        if version:
            major = version_major(version)
            logger(f"检测到本机剪映版本：{version}")
            if major is not None and major >= 7:
                logger("")
                logger("[额外警告] 你的剪映是 7 或更高版本，生成的草稿很可能无法被识别！")
                logger("           如果剪映里看不到这个草稿，请换用剪映 6 及以下版本，")
                logger("           或者先用 --dry-run 检查计划、再考虑其他方案。")
        else:
            logger("没能检测到本机剪映版本（不影响生成，但请留意上面的版本警告）")
        logger("")

        draft_dir = resolve_draft_dir(args, logger)

        # ---- 只读模式：列出草稿 / 读取已有工程 ----
        if args.list_drafts:
            return list_drafts_in(draft_dir, logger)

        if args.inspect_draft:
            return inspect_draft_in(draft_dir, args.inspect_draft, logger,
                                    args.jy_install_dir)

        if not args.json:
            raise DraftError(
                "生成草稿需要 -j/--json 指定时间线文件。\n"
                "如果你只是想看草稿目录或读取已有工程，用：\n"
                "  --list-drafts           列出草稿\n"
                "  --inspect-draft 草稿名  读取某个草稿的结构\n"
            )

        json_path = Path(args.json).expanduser().resolve()
        timeline = load_timeline(json_path)
        default_source = resolve_default_source(args, timeline, json_path)
        source_list = attach_sources(timeline, default_source)

        logger(f"读取时间线：{json_path}")
        logger(f"片段总数  ：{len(timeline.clips)} 段"
               f"（keep {sum(1 for c in timeline.clips if c.action == 'keep')} 段）")
        logger(f"源视频    ：{len(source_list)} 个")

        materials: Dict[str, VideoMaterial] = {}
        for src in source_list:
            logger(f"  读取素材：{src}")
            try:
                materials[src] = VideoMaterial(src)
            except Exception as exc:
                raise DraftError(
                    f"素材读取失败：{src}\n  原因：{exc}\n"
                    "常见原因：文件损坏、格式不被 pymediainfo 支持、或文件正被其他程序占用。",
                    code=1,
                ) from exc
            m = materials[src]
            logger(f"    {m.width}x{m.height}，时长 {m.duration / MICRO:.3f}s")

        keeps = validate_clips(timeline, materials,
                               allow_overlap=args.allow_overlap)
        if not keeps:
            raise DraftError("没有可用的 keep 片段")

        width, height = resolve_canvas(args, materials[keeps[0].source])
        res_tag = resolution_tag(width, height)
        folder = DraftFolder(str(draft_dir))
        if args.draft_name:
            base_name = args.draft_name
        elif len(source_list) > 1:
            base_name = f"粗剪_{res_tag}_多段{len(keeps)}_{Path(source_list[0]).stem}"
        else:
            base_name = f"粗剪_{res_tag}_{Path(source_list[0]).stem}"
        draft_name = pick_draft_name(folder, base_name)

        if draft_name != sanitize_draft_name(base_name):
            logger("")
            logger(f"[防覆盖] 已存在同名草稿，本次自动改名为：{draft_name}")

        print_plan(keeps, materials, draft_dir, draft_name,
                   width, height, args.fps, logger)

        total_duration = sum(c.duration_us for c in keeps)

        if args.dry_run:
            logger("--dry-run：以上只是计划，没有创建任何草稿文件。")
            success = True
            return 0

        draft_path = draft_dir / draft_name
        preexisting = draft_path.exists()  # 理论上一定是 False（pick_draft_name 已保证）
        created_path = draft_path

        logger("开始生成草稿 ...")
        try:
            script, draft_path = build_draft(keeps, materials, folder, draft_name,
                                             width, height, args.fps, logger)
        except Exception:
            # 失败时只清理"本次刚创建"的目录，绝不碰已有草稿
            if created_path is not None and not preexisting and created_path.exists():
                shutil.rmtree(created_path, ignore_errors=True)
                logger(f"[清理] 已移除本次创建的半成品草稿目录：{created_path}")
            created_path = None
            raise

        verify_draft(draft_path, len(keeps), total_duration, logger)

        logger("")
        logger("=" * 78)
        logger("草稿已生成，请打开剪映查看")
        logger(f"  草稿名称：{draft_name}")
        logger(f"  草稿路径：{draft_path}")
        logger(f"  画布/帧率：{width}x{height} @ {args.fps}fps")
        logger(f"  时间轴：{len(keeps)} 个片段，总时长 {fmt_duration(total_duration)}")
        logger("=" * 78)
        logger("")
        logger("提示：打开剪映 → 草稿列表里找「" + draft_name + "」；")
        logger("      如果列表里没有，重启一次剪映再看。")
        logger("      请务必留意上面的版本警告：剪映 7 及以上可能打不开。")

        success = True
        return 0

    except DraftError as exc:
        logger("")
        logger(f"[错误] {exc}")
        return exc.code
    except KeyboardInterrupt:
        logger("[错误] 用户中断")
        return 130
    except Exception as exc:  # noqa: BLE001
        logger("")
        logger(f"[错误] 未预期的错误：{exc.__class__.__name__}: {exc}")
        return 1
    finally:
        if not success and created_path is not None and created_path.exists():
            # 极端情况下（异常没被内层捕获）也清理自己刚建的目录
            try:
                shutil.rmtree(created_path, ignore_errors=True)
                logger(f"[清理] 已移除本次创建的半成品草稿目录：{created_path}")
            except Exception:
                pass
        logger.close()


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
