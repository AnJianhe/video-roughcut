"""CLI pipeline for the desktop GUI; emits one JSON event per line.

Protocol:
  {"type":"progress","stage":str,"fraction":float|null,"eta_seconds":float|null,"message":str}
  {"type":"log","message":str}
  {"type":"result","timeline":str,"task_dir":str,"clips":int,"target_seconds":float,"actual_seconds":float}

支持多个视频（可来自不同文件夹）：按命令行顺序拼成一条“虚拟时间线”，
识别与选段都在绝对时间上进行，最后拆回各自的源文件，输出多源 JSON
（每个片段带 source），可直接交给 make_jianying_draft.py。
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

from selection import SelectionError, load_subtitles, select_candidates

ROOT = Path(__file__).resolve().parent.parent


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}, ensure_ascii=False, allow_nan=False), flush=True)


def progress(stage, fraction=None, eta=None, message=""):
    emit("progress", stage=stage, fraction=fraction, eta_seconds=eta, message=message)


def log(message):
    emit("log", message=message)


def probe_duration(path: Path) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=120, check=True,
        )
        duration = float(result.stdout.strip())
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid duration")
        return duration
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"无法读取时长：{path}") from exc


def natural_key(name: str):
    """文件名自然排序：DJI_2 在 DJI_10 之前；数字段与文本段分开比较，避免类型错误。"""
    import re
    parts = re.split(r"(\d+)", name.lower())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts]


def unique_task_dir(parent: Path) -> Path:
    for _ in range(10):
        name = "roughcut_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        path = parent / name
        try:
            path.mkdir()
            return path
        except FileExistsError:
            continue
    raise RuntimeError("无法创建独立输出目录")


def _ts(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues, path: Path) -> None:
    lines = []
    for i, cue in enumerate(cues, 1):
        lines += [str(i), f"{_ts(cue['start'])} --> {_ts(cue['end'])}", cue["text"], ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def normalize_cues(cues, duration):
    """夹取到素材时长内，去掉空文本与重叠（ASR 输出可能轻微重叠）。"""
    out = []
    for cue in sorted(cues, key=lambda c: c["start"]):
        text = (cue.get("text") or "").strip()
        if not text:
            continue
        start = max(0.0, float(cue["start"]))
        end = min(float(duration), float(cue["end"]))
        if out and start < out[-1]["end"]:
            start = out[-1]["end"]
        if end - start < 0.05 or start >= duration:
            continue
        out.append({"start": start, "end": end, "text": text})
    return out


def load_subtitles_tolerant(path: Path, duration: float):
    """剪映导出的 SRT 结尾常比容器时长多几十毫秒，容忍并夹取。"""
    try:
        return load_subtitles(path, duration)
    except SelectionError:
        bigger = duration + max(5.0, duration * 0.02)
        cues = load_subtitles(path, bigger)
        clamped = normalize_cues(cues, duration)
        if not clamped:
            raise SelectionError("字幕全部超出视频时长，请确认字幕与素材是否匹配。")
        return clamped


AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus")


def find_audio(video: Path):
    """同名音频文件视为本机收音备份（如 DJI_0001.wav 配 DJI_0001.mp4）。"""
    for ext in AUDIO_EXTS:
        candidate = video.with_suffix(ext)
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def transcribe_videos(videos, durations, task_dir, use_audio=True):
    """逐个识别，返回绝对时间轴上的字幕（已加上每个视频的偏移）。"""
    from local_asr import check_dependencies, transcribe

    problems = check_dependencies()
    if problems:
        raise RuntimeError("本地识别环境不完整：\n" + "\n".join(problems))

    total = sum(durations)
    finished = 0.0
    started = time.monotonic()
    last_emit = [0.0]
    all_cues = []
    log(f"本地识别：{len(videos)} 个视频，合计 {total / 60:.1f} 分钟")

    for idx, (video, duration) in enumerate(zip(videos, durations), 1):
        base = finished
        srt_path = task_dir / f"识别字幕_{idx}_{video.stem}.srt"
        if srt_path.is_file() and srt_path.stat().st_size > 0:
            try:
                cues = normalize_cues(load_subtitles_tolerant(srt_path, duration), duration)
                log(f"复用已有字幕：{srt_path.name}（{len(cues)} 条，跳过识别）")
                for cue in cues:
                    all_cues.append({"start": cue["start"] + base,
                                     "end": cue["end"] + base,
                                     "text": cue["text"]})
                finished += duration
                continue
            except Exception as exc:
                log(f"已有字幕不可用，重新识别 {video.name}：{exc}")

        audio = find_audio(video) if use_audio else None
        source = audio or video
        if audio:
            log(f"使用本机收音备份：{audio.name}（对应 {video.name}）")

        def on_progress(processed, _total, base=base, duration=duration, idx=idx, video=video):
            now = time.monotonic()
            if now - last_emit[0] < 0.7:
                return
            last_emit[0] = now
            frac = min(1.0, (base + min(processed, duration)) / total) if total else 0.0
            elapsed = now - started
            eta = elapsed / frac - elapsed if frac > 0.02 else None
            progress("本地语音识别", frac, eta,
                     f"{idx}/{len(videos)} {source.name}：{processed:.0f}/{duration:.0f} 秒")

        cues = normalize_cues(transcribe(source, progress=on_progress), duration)
        if cues:
            write_srt(cues, srt_path)
        else:
            log(f"警告：{video.name} 没有识别出语音，已跳过。")
        for cue in cues:
            all_cues.append({"start": cue["start"] + base,
                             "end": cue["end"] + base,
                             "text": cue["text"]})
        finished += duration
    return all_cues


def split_clip(start, end, sources):
    """把绝对区间拆成每个源文件里的本地区间。"""
    out = []
    for s in sources:
        a = max(start, s["start"])
        b = min(end, s["end"])
        if b - a > 0.05:
            out.append({"source": str(s["path"]),
                        "start": round(a - s["start"], 3),
                        "end": round(b - s["start"], 3)})
    return out


def merge_videos(videos, task_dir: Path, durations):
    """按顺序无损拼接成一个文件；失败则报错说明。"""
    import shutil as _shutil

    ffmpeg = _shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("找不到 ffmpeg，无法合并多视频。")
    total_size = sum(p.stat().st_size for p in videos)
    free = _shutil.disk_usage(str(task_dir)).free
    if free < total_size * 1.05:
        raise RuntimeError(
            f"磁盘剩余 {free / 2**30:.1f} GB，不足以合并（约需 {total_size * 1.05 / 2**30:.1f} GB）。"
            "请清理输出盘或改输出目录。")

    out = task_dir / "合并素材.mp4"
    list_file = task_dir / "concat.txt"
    lines = []
    for p in videos:
        lines.append("file '" + str(p).replace("'", "'\\''") + "'")
    list_file.write_text("\n".join(lines), encoding="utf-8")

    total = sum(durations)
    cmd = [ffmpeg, "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
           "-f", "concat", "-safe", "0", "-i", str(list_file),
           "-c", "copy", "-movflags", "+faststart", str(out)]
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    last = [0.0]
    for line in proc.stdout:
        if line.startswith("out_time_us="):
            try:
                done = int(line.split("=", 1)[1].strip()) / 1_000_000
            except ValueError:
                continue
            now = time.monotonic()
            if now - last[0] < 0.5:
                continue
            last[0] = now
            frac = min(1.0, done / total) if total else 0.0
            elapsed = now - started
            eta = elapsed / frac - elapsed if frac > 0.02 else None
            progress("合并素材", frac, eta, f"{done:.0f}/{total:.0f} 秒")
    code = proc.wait()
    err = (proc.stderr.read() or "").strip()
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError(
            "合并失败（多段素材的编码/分辨率/帧率可能不一致）。\n"
            "建议先用剪映或 ffmpeg 统一导出后再放进列表。\n"
            + err[:400])
    return out


def run(args):
    raw_videos = args.video if isinstance(args.video, list) else [args.video]
    videos = []
    seen = set()
    for item in raw_videos:
        path = Path(item).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"不是文件：{path}")
        if str(path) not in seen:
            seen.add(str(path))
            videos.append(path)
    if not videos:
        raise ValueError("至少需要一个视频文件")
    # 统一按文件名自然排序（不同文件夹混选也一致），同名再按完整路径
    videos.sort(key=lambda p: (natural_key(p.stem), str(p).lower()))

    parent = Path(args.output_dir).expanduser().resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("输出目录不存在")
    if not math.isfinite(args.target_minutes) or args.target_minutes <= 0:
        raise ValueError("目标时长必须是大于 0 的有限数字")

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key and not args.asr_only:
        raise ValueError("缺少 DeepSeek API Key；本工具不会用假选段兜底。")

    progress("读取视频信息", 0.0, None, f"探测 {len(videos)} 个素材的时长")
    durations = [probe_duration(v) for v in videos]
    total_all = sum(durations)
    target = args.target_minutes * 60
    if target > total_all:
        raise ValueError(f"目标 {args.target_minutes:g} 分钟超过素材总长 {total_all / 60:.1f} 分钟。")

    resume_dir = getattr(args, "task_dir", None)
    if resume_dir:
        task_dir = Path(resume_dir).expanduser().resolve(strict=True)
        if not task_dir.is_dir():
            raise ValueError("补充识别的任务目录不存在")
        log(f"补充识别：复用任务目录 {task_dir}（已有字幕会跳过）")
    else:
        task_dir = unique_task_dir(parent)
    log(f"本次任务目录：{task_dir}")
    log(f"素材顺序（即拼接顺序）：" + " → ".join(v.name for v in videos))

    # 先记下合并前的素材与偏移，供“每个素材一份字幕”使用
    orig_sources = []
    offset = 0.0
    for video, duration in zip(videos, durations):
        orig_sources.append({"path": video, "start": offset, "end": offset + duration})
        offset += duration

    if len(videos) > 1 and not getattr(args, "no_merge", False):
        progress("合并素材", 0.0, None, f"{len(videos)} 个视频合成一个（无损拼接）")
        merged = merge_videos(videos, task_dir, durations)
        merged_duration = probe_duration(merged)
        log(f"合并完成：{merged}（{merged_duration / 60:.1f} 分钟）")
        videos = [merged]
        durations = [merged_duration]
        total_all = merged_duration
        sources = [{"path": videos[0], "start": 0.0, "end": durations[0]}]
    else:
        if len(videos) > 1:
            log("不合并：按虚拟时间线处理，输出多源 JSON（省磁盘，不生成合并文件）。")
        sources = orig_sources

    subs = args.subtitle or []
    if isinstance(subs, str):
        subs = [subs]
    subs = [Path(s).expanduser().resolve(strict=True) for s in subs]

    if args.asr_mode == "subtitle":
        if not subs:
            raise ValueError("已选“已有字幕”，但没有提供字幕文件。")
        progress("读取字幕", 0.3, None, "校时间轴")
        if len(subs) == 1:
            # 一份整片字幕：对应合并后的时间轴
            cues = load_subtitles_tolerant(subs[0], total_all)
            log(f"字幕读取完成：{len(cues)} 条（{subs[0].name}，按合并后时间轴）")
        else:
            # 每个素材一份：按文件名匹配，再平移到合并时间轴
            if len(subs) != len(orig_sources):
                raise ValueError(
                    f"给了 {len(subs)} 份字幕，但有 {len(orig_sources)} 个视频；数量必须一致"
                    "（或只给一份整片字幕）。")
            cues = []
            unmatched = []
            for src in orig_sources:
                matched = [s for s in subs if src["path"].stem in s.stem or s.stem in src["path"].stem]
                if not matched:
                    unmatched.append(src["path"].name)
                    continue
                # 多个命中时优先完全相等
                matched.sort(key=lambda s: 0 if s.stem == src["path"].stem else 1)
                local = load_subtitles_tolerant(matched[0], src["end"] - src["start"])
                for cue in local:
                    cues.append({"start": cue["start"] + src["start"],
                                 "end": cue["end"] + src["start"],
                                 "text": cue["text"]})
                log(f"字幕匹配：{src['path'].name} ← {matched[0].name}（{len(local)} 条）")
            if unmatched:
                raise ValueError("这些视频没找到对应字幕（文件名需能互相包含）：" + "、".join(unmatched))
            cues.sort(key=lambda c: c["start"])
            log(f"逐片字幕合并完成：{len(cues)} 条")
    else:
        cues = transcribe_videos(videos, durations, task_dir,
                                 use_audio=not getattr(args, "no_audio", False))
        if not cues:
            raise RuntimeError("所有视频都没有识别出语音；请改用剪映识别并导出字幕。")

    if args.asr_only:
        if args.asr_mode == "subtitle":
            write_srt(cues, task_dir / "识别字幕.srt")
        progress("完成", 1.0, 0, "仅识别字幕，未调用 DeepSeek")
        emit("result", srt=str(task_dir / "识别字幕.srt"), task_dir=str(task_dir),
             clips=0, asr_only=True, videos=len(videos))
        return

    log("即将把字幕文本发送到 DeepSeek 官方 API 进行选段（按 token 计费）。")
    started = time.monotonic()

    def on_block(info):
        done, total = info["completed_blocks"], info["total_blocks"]
        elapsed = time.monotonic() - started
        eta = elapsed / done * (total - done) if done else None
        progress("DeepSeek 选段", done / total, eta,
                 f"已完成 {done}/{total} 块，累计选出 {info['candidate_seconds_so_far']:.0f} 秒")

    prompt = None
    prompt_file = getattr(args, "prompt_file", None)
    if prompt_file:
        prompt = Path(prompt_file).read_text(encoding="utf-8").strip() or None

    progress("DeepSeek 选段", 0.0, None, "等待第一块结果，暂无法估算")
    result = select_candidates(
        cues, total_all, key, model=args.model,
        target_seconds=target, progress_callback=on_block,
        system_prompt=prompt,
    )

    # 绝对时间 -> 各源文件本地时间
    split = []
    for clip in result["clips"]:
        for piece in split_clip(float(clip["start"]), float(clip["end"]), sources):
            piece["action"] = "keep"
            split.append(piece)
    result["clips"] = split
    result["source"] = str(videos[0])
    result["sources"] = [str(v) for v in videos]
    result["asr_mode"] = args.asr_mode

    output = task_dir / ("timeline_ai_补充.json" if (task_dir / "timeline_ai.json").exists() else "timeline_ai.json")
    with output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)

    summary = result.get("selection_summary", {})
    actual = float(summary.get("actual_seconds", 0))
    log(f"选出 {len(split)} 段；目标 {target:.0f} 秒，实际 {actual:.0f} 秒（偏差 {actual - target:+.0f} 秒）。")
    log("请人工复核切点；AI 选段只保证时间码合法，不保证内容完全符合预期。")

    if args.make_draft:
        progress("生成剪映草稿", None, None, "调用 make_jianying_draft.py；此阶段不计时")
        env = os.environ.copy()
        env.pop("DEEPSEEK_API_KEY", None)
        child = subprocess.run(
            [sys.executable, str(ROOT / "make_jianying_draft.py"),
             "-j", str(output), "-i", str(videos[0])],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if child.returncode:
            for line in (child.stdout or "").strip().splitlines()[-8:]:
                log(line)
            raise RuntimeError(f"草稿生成失败（退出码 {child.returncode}）；JSON 已保留。")
        log("草稿程序执行完成；请打开剪映确认是否可见（高版本剪映可能不识别）。")

    progress("完成", 1.0, 0, "请复核切点与隐私信息")
    emit("result", timeline=str(output), task_dir=str(task_dir),
         clips=len(split), target_seconds=target, actual_seconds=actual, videos=len(videos))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", required=True, action="append",
                        help="可重复传入多个视频，按顺序拼成一条时间线")
    parser.add_argument("--subtitle", action="append",
                        help="字幕文件，可重复；一份=整片字幕，多份=按文件名对应各视频")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--target-minutes", type=float, required=True)
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--asr-mode", choices=("local", "subtitle"), required=True)
    parser.add_argument("--make-draft", action="store_true")
    parser.add_argument("--no-merge", action="store_true",
                        help="多个视频不合并，按虚拟时间线输出多源 JSON（省磁盘）")
    parser.add_argument("--task-dir", help="补充识别：复用已有任务目录，已有字幕会跳过")
    parser.add_argument("--prompt-file", help="自定义选段提示词文件（UTF-8 文本）")
    parser.add_argument("--no-audio", action="store_true",
                        help="不自动匹配同名音频（默认会用同名 wav/mp3 等作为收音备份）")
    parser.add_argument("--asr-only", action="store_true",
                        help="只识别/校验字幕并保存 SRT，不调用 DeepSeek")
    args = parser.parse_args()
    try:
        run(args)
        return 0
    except Exception as exc:
        text = str(exc)
        secret = os.environ.get("DEEPSEEK_API_KEY", "")
        if secret:
            text = text.replace(secret, "[已隐藏]")
        log("任务失败：" + text)
        return 1


if __name__ == "__main__":
    sys.exit(main())
