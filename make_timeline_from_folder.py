#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_timeline_from_folder.py —— 把「整条时间轴上的绝对时间码」转换成「按素材文件切分的多源 JSON」

适用场景
--------
素材是一堆分段视频（例如无人机导出的一批 DJI_xxx.MP4），你用剪映/播放器看的是
「所有素材按文件名顺序拼成一条长片」后的总时间轴，然后在上面标了 keep/cut 时间码。
本脚本会：
    1. 按文件名排序所有素材，算出每段素材在总时间轴上的起止位置；
    2. 把每个 keep/cut 片段换算成「落在哪个文件 + 文件内从第几秒到第几秒」；
    3. 跨文件的片段自动拆成多段；
    4. 产出 make_jianying_draft.py 能直接吃的多源 JSON。

用法
----
    python make_timeline_from_folder.py --dir "G:\\素材\\xxx\\mp4" --json 绝对时间线.json -o 多源.json

    --dir       素材目录（默认只收 mp4/mov/m4v/mkv/avi）
    --json      你手写的、包含绝对时间码的时间线 JSON
    -o          输出的多源 JSON
    --sort      name（默认，按文件名排序）/ time（按修改时间排序）
    --csv       可选：同时导出一份「片段清单.csv」，方便在 Excel 里核对

依赖：pymediainfo（安装 pyJianYingDraft 时已自动装好）
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

try:
    import pymediainfo
except ImportError:
    sys.stderr.write("[错误] 缺少 pymediainfo，请先 pip install pymediainfo\n")
    sys.exit(2)

MICRO = 1_000_000
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts"}


# ---------------------------------------------------------------------------
# 时间解析（和主脚本一致）
# ---------------------------------------------------------------------------
_NUM = r"\d+(?:[.,]\d+)?"
_COLON_RE = re.compile(rf"^\s*({_NUM})\s*:\s*({_NUM})\s*(?::\s*({_NUM})\s*)?$")
_UNIT_RE = re.compile(
    rf"^\s*(?:({_NUM})\s*(?:h|hr|hour|小时)\s*)?"
    rf"(?:({_NUM})\s*(?:m|min|分钟|分)\s*)?"
    rf"(?:({_NUM})\s*(?:s|sec|秒)\s*)?\s*$",
    re.IGNORECASE,
)


def timecode_to_us(value: Any, *, field: str = "时间") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} 不是合法时间：{value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} 为空")
        plain = text.replace(" ", "")
        if re.fullmatch(_NUM, plain):
            seconds = float(plain.replace(",", "."))
        else:
            m = _COLON_RE.match(text)
            if m:
                g1, g2, g3 = m.group(1), m.group(2), m.group(3)
                if g3 is not None:
                    seconds = float(g1.replace(",", ".")) * 3600 + float(g2.replace(",", ".")) * 60 + float(g3.replace(",", "."))
                else:
                    seconds = float(g1.replace(",", ".")) * 60 + float(g2.replace(",", "."))
            else:
                m = _UNIT_RE.match(text)
                if not m or (m.group(1) is None and m.group(2) is None and m.group(3) is None):
                    raise ValueError(f"{field} 不是合法时间：{value!r}")
                seconds = (float(m.group(1) or 0) * 3600 + float(m.group(2) or 0) * 60
                           + float(m.group(3) or 0))
    else:
        raise ValueError(f"{field} 不是合法时间：{value!r}")
    if seconds < 0:
        raise ValueError(f"{field} 不能为负数")
    return int(round(seconds * MICRO))


def fmt_timecode(us: int) -> str:
    us = max(0, int(us))
    total_ms = int(round(us / 1000.0))
    h, rem = divmod(total_ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def fmt_duration(us: int) -> str:
    sec = max(0.0, us / MICRO)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    if h:
        return f"{h}小时{m}分{s:05.2f}秒"
    if m:
        return f"{m}分{s:05.2f}秒"
    return f"{s:.2f}秒"


# ---------------------------------------------------------------------------
# 素材探测
# ---------------------------------------------------------------------------
def probe_duration_us(path: Path) -> int:
    info = pymediainfo.MediaInfo.parse(str(path))
    if not info.video_tracks:
        raise ValueError(f"没有视频轨道：{path.name}")
    duration_ms = info.video_tracks[0].duration
    if duration_ms is None:
        general = info.general_tracks[0] if info.general_tracks else None
        duration_ms = general.duration if general is not None else None
    if duration_ms is None:
        raise ValueError(f"读不到时长：{path.name}")
    return int(round(float(duration_ms) * 1000))


class MediaFile:
    __slots__ = ("index", "path", "name", "duration_us", "start_us", "end_us")

    def __init__(self, index: int, path: Path, duration_us: int, start_us: int):
        self.index = index
        self.path = path
        self.name = path.name
        self.duration_us = duration_us
        self.start_us = start_us
        self.end_us = start_us + duration_us


def collect_media(folder: Path, sort_mode: str) -> List[MediaFile]:
    if not folder.is_dir():
        raise SystemExit(f"[错误] 素材目录不存在：{folder}")
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    if not files:
        raise SystemExit(f"[错误] 目录里没有视频文件：{folder}")
    if sort_mode == "time":
        files.sort(key=lambda p: (p.stat().st_mtime, p.name.lower()))
    else:
        files.sort(key=lambda p: p.name.lower())

    media: List[MediaFile] = []
    cursor = 0
    for i, path in enumerate(files):
        try:
            dur = probe_duration_us(path)
        except Exception as exc:
            print(f"  [跳过] {path.name}: {exc}")
            continue
        media.append(MediaFile(i, path, dur, cursor))
        cursor += dur
    if not media:
        raise SystemExit("[错误] 没有可用的视频文件")
    return media


def split_interval(start_us: int, end_us: int,
                   media: Sequence[MediaFile]) -> List[Tuple[MediaFile, int, int]]:
    """把总时间轴上的一个区间切成若干「文件内区间」。"""
    result: List[Tuple[MediaFile, int, int]] = []
    cur = start_us
    # 定位起点所在文件（跳过完全在起点之前结束的文件）
    idx = 0
    while idx < len(media) and media[idx].end_us <= start_us:
        idx += 1
    while idx < len(media) and cur < end_us - 1:
        m = media[idx]
        seg_end = min(end_us, m.end_us)
        if seg_end > cur:
            result.append((m, cur - m.start_us, seg_end - m.start_us))
        cur = seg_end
        idx += 1
    return result


def load_source_json(path: Path) -> Tuple[List[dict], Optional[str], Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    source = None
    if isinstance(data, dict):
        clips = data.get("clips")
        for key in ("source", "input", "file", "video"):
            if isinstance(data.get(key), str) and data[key].strip():
                source = data[key].strip()
                break
    elif isinstance(data, list):
        clips = data
    else:
        raise SystemExit("[错误] JSON 顶层必须是对象或数组")
    if not isinstance(clips, list) or not clips:
        raise SystemExit("[错误] JSON 里没有 clips")
    return clips, source, data


KEEP_WORDS = {"keep", "保留", "留", "保留片段"}
CUT_WORDS = {"cut", "删除", "删", "剪切", "去除", "删除片段"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="把整条时间轴上的绝对时间码，转换成按素材文件切分的多源 JSON",
    )
    parser.add_argument("--dir", required=True, help="素材目录")
    parser.add_argument("--json", required=True, help="含绝对时间码的时间线 JSON")
    parser.add_argument("-o", "--output", required=True, help="输出的多源 JSON")
    parser.add_argument("--sort", choices=("name", "time"), default="name",
                        help="素材排序方式：name=按文件名（默认），time=按修改时间")
    parser.add_argument("--csv", action="store_true", help="同时导出片段清单 CSV")
    args = parser.parse_args(argv)

    folder = Path(args.dir).expanduser()
    src_json = Path(args.json).expanduser()
    out_json = Path(args.output).expanduser()

    if not src_json.is_file():
        raise SystemExit(f"[错误] 找不到时间线 JSON：{src_json}")

    print(f"扫描素材目录：{folder}")
    media = collect_media(folder, args.sort)
    total = media[-1].end_us
    print(f"  {len(media)} 个视频，总时长 {total / MICRO:.3f}s = {fmt_duration(total)}")
    print()

    raw_clips, _, _ = load_source_json(src_json)

    out_clips: List[dict] = []
    csv_rows: List[list] = []
    keep_count = 0
    keep_total = 0
    split_count = 0

    for i, item in enumerate(raw_clips):
        if not isinstance(item, dict):
            raise SystemExit(f"[错误] 第 {i + 1} 个片段不是对象")
        raw_action = item.get("action", item.get("type", "")).strip().lower()
        if raw_action in KEEP_WORDS:
            action = "keep"
        elif raw_action in CUT_WORDS:
            action = "cut"
        else:
            raise SystemExit(f"[错误] 第 {i + 1} 个片段的 action 无法识别：{item.get('action')!r}")
        start_us = timecode_to_us(item["start"], field=f"第 {i + 1} 段 start")
        end_us = timecode_to_us(item["end"], field=f"第 {i + 1} 段 end")
        if end_us <= start_us:
            raise SystemExit(f"[错误] 第 {i + 1} 段 end <= start")
        if start_us >= total:
            raise SystemExit(
                f"[错误] 第 {i + 1} 段 start={fmt_timecode(start_us)} 超出素材总时长 {fmt_timecode(total)}"
            )
        if end_us > total + 200_000:
            raise SystemExit(
                f"[错误] 第 {i + 1} 段 end={fmt_timecode(end_us)} 超出素材总时长 {fmt_timecode(total)}"
            )
        end_us = min(end_us, total)

        pieces = split_interval(start_us, end_us, media)
        if len(pieces) > 1:
            split_count += 1
        if action == "keep":
            keep_count += 1
            keep_total += end_us - start_us

        for m, seg_start, seg_end in pieces:
            out_clips.append({
                "action": action,
                "source": str(m.path),
                "start": fmt_timecode(seg_start),
                "end": fmt_timecode(seg_end),
            })
            csv_rows.append([
                i + 1, action, fmt_timecode(start_us), fmt_timecode(end_us),
                m.name, fmt_timecode(seg_start), fmt_timecode(seg_end),
                round((seg_end - seg_start) / MICRO, 3),
            ])

    out_data = {"clips": out_clips}
    out_json.write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"原始片段：{len(raw_clips)} 个（keep {keep_count} 个）")
    print(f"转换后  ：{len(out_clips)} 个片段（跨文件拆分 {split_count} 个）")
    print(f"keep 总时长：{fmt_duration(keep_total)}")
    print(f"输出：{out_json}")

    if args.csv:
        csv_path = out_json.with_name(out_json.stem + "_清单.csv")
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["序号", "动作", "总时间轴起点", "总时间轴终点",
                             "素材文件", "文件内起点", "文件内终点", "时长秒"])
            writer.writerows(csv_rows)
        print(f"清单：{csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
