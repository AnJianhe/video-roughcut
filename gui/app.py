"""Desktop front end for the video rough-cut pipeline.

The pipeline is an independent subprocess; it is not started until the user
presses Start. No configuration or API key is written by this front end.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from selection import DEFAULT_PROMPT

AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus")


def find_audio(video: Path):
    for ext in AUDIO_EXTS:
        candidate = video.with_suffix(ext)
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


PIPELINE = Path(__file__).resolve().with_name("pipeline.py")
ROOT = Path(__file__).resolve().parent.parent


class WaitSrtDialog(tk.Toplevel):
    """剪映识别字幕后的半自动接力：监听新导出的 SRT 并载入。"""

    def __init__(self, app, draft_name, started):
        super().__init__(app)
        self.app = app
        self.started = started - 2
        self.title("剪映识别字幕")
        self.geometry("620x360")
        self.transient(app)
        self.grab_set()
        ttk.Label(self, text=f"草稿已生成：{draft_name}", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", padx=14, pady=(14, 4))
        steps = (
            "1. 在剪映草稿列表打开这个草稿（若没看到，先重启剪映）\n"
            "2. 顶部「文本」→「智能字幕」→ 开始识别，等识别完成\n"
            "3. 在字幕面板导出字幕为 .srt（存到桌面或下载目录即可）\n\n"
            "本窗口会自动发现新导出的 .srt 并载入；也可以手动选择文件。"
        )
        ttk.Label(self, text=steps, justify="left", wraplength=580).pack(anchor="w", padx=14)
        self.status = tk.StringVar(value="正在等待新的 .srt 文件…")
        ttk.Label(self, textvariable=self.status, foreground="#0a6").pack(anchor="w", padx=14, pady=8)
        btns = ttk.Frame(self)
        btns.pack(anchor="w", padx=14, pady=6)
        self.use_btn = ttk.Button(btns, text="使用这个字幕", state="disabled", command=self.use_found)
        self.use_btn.pack(side="left")
        ttk.Button(btns, text="手动选择…", command=self.pick).pack(side="left", padx=8)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left")
        self.found = None
        self.after(800, self.scan)

    def _dirs(self):
        home = Path.home()
        return [home / "Desktop", home / "Downloads", home / "Documents", home / "Videos"]

    def scan(self):
        if not self.winfo_exists():
            return
        newest = None
        for d in self._dirs():
            try:
                for f in d.glob("*.srt"):
                    if f.stat().st_mtime >= self.started and (newest is None or f.stat().st_mtime > newest.stat().st_mtime):
                        newest = f
            except OSError:
                continue
        if newest:
            self.found = newest
            self.status.set(f"发现字幕：{newest.name}")
            self.use_btn.configure(state="normal")
        self.after(1500, self.scan)

    def pick(self):
        path = filedialog.askopenfilename(parent=self, title="选择剪映导出的字幕", filetypes=[("字幕", "*.srt"), ("全部", "*.*")])
        if path:
            self.found = Path(path)
            self.use_found()

    def use_found(self):
        if not self.found:
            return
        self.app.subtitles = [str(self.found)]
        self.app.subtitle.set(str(self.found))
        self.app.mode.set("subtitle")
        self.app._append(f"已载入剪映字幕：{self.found}")
        self.destroy()
        messagebox.showinfo("已载入字幕", "字幕已填入。设置目标时长和 DeepSeek Key 后点“开始”即可。", parent=self.app)


def natural_key(name: str):
    """按文件名自然排序：DJI_2 排在 DJI_10 前面；数字与文本分段比较。"""
    import re
    parts = re.split(r"(\d+)", name.lower())
    return [(0, int(part)) if part.isdigit() else (1, part) for part in parts]


CONFIG_PATH = Path(__file__).resolve().with_name("config.json")


def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_config(data):
    try:
        CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def format_eta(value):
    """Format protocol ETA defensively; invalid values are unknown."""
    try:
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError
        seconds = int(seconds)
        hours, rest = divmod(seconds, 3600)
        minutes, seconds = divmod(rest, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
    except (TypeError, ValueError, OverflowError):
        return "未知"


class PromptDialog(tk.Toplevel):
    """编辑选段提示词。"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("选段提示词")
        self.geometry("760x520")
        self.transient(app)
        ttk.Label(self, text="发送给 DeepSeek 的 system 提示词（需保留 JSON 输出格式说明）：",
                  wraplength=720).pack(anchor="w", padx=12, pady=(12, 4))
        box = ttk.Frame(self)
        box.pack(fill="both", expand=True, padx=12)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self.text = tk.Text(box, wrap="word")
        self.text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(box, command=self.text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=sb.set)
        self.text.insert("1.0", app.prompt_text)
        btns = ttk.Frame(self)
        btns.pack(anchor="w", padx=12, pady=10)
        ttk.Button(btns, text="恢复默认", command=self.restore).pack(side="left")
        ttk.Button(btns, text="保存", command=self.save).pack(side="left", padx=8)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left")

    def restore(self):
        self.text.delete("1.0", "end")
        self.text.insert("1.0", DEFAULT_PROMPT)

    def save(self):
        self.app.prompt_text = self.text.get("1.0", "end").strip() or DEFAULT_PROMPT
        self.app._save_config(False)
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("视频粗剪")
        self.geometry("850x700")
        self.minsize(680, 540)
        self.videos = []
        self.subtitles = []
        self.subtitle = tk.StringVar()
        self.output = tk.StringVar()
        self.minutes = tk.StringVar(value="20")
        self.model = tk.StringVar(value=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"))
        self.key = tk.StringVar()
        self.mode = tk.StringVar(value="local")
        self.draft = tk.BooleanVar(value=False)
        self.asr_only = tk.BooleanVar(value=False)
        self.auto_min = tk.BooleanVar(value=True)
        self.no_merge = tk.BooleanVar(value=True)
        self.remember_key = tk.BooleanVar(value=False)
        self.use_audio = tk.BooleanVar(value=True)
        self.stage = tk.StringVar(value="等待开始")
        self.eta = tk.StringVar(value="预计剩余：未知")
        self.events = queue.Queue()
        self.process = None
        self.running = False
        self.cancel_requested = False
        self.closing = False
        self.secret = ""
        cfg = load_config()
        self.output.set(cfg.get("output_dir", ""))
        if cfg.get("minutes"):
            self.minutes.set(str(cfg["minutes"]))
        self.model.set(cfg.get("model") or "deepseek-flash")
        self.mode.set(cfg.get("mode", "local"))
        self.no_merge.set(bool(cfg.get("no_merge", True)))
        self.auto_min.set(bool(cfg.get("auto_min", True)))
        self.remember_key.set(bool(cfg.get("remember_key", False)))
        self.use_audio.set(bool(cfg.get("use_audio", True)))
        if self.remember_key.get() and cfg.get("api_key"):
            self.key.set(cfg["api_key"])
        self.videos = [p for p in cfg.get("videos", []) if Path(p).is_file()]
        self.prompt_text = cfg.get("prompt") or DEFAULT_PROMPT
        self.resume_dir = None
        self._build()
        self._refresh_videos()
        self.protocol("WM_DELETE_WINDOW", self.close_window)
        self.after(100, self._drain_events)

    def _build(self):
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(1, weight=1)
        ttk.Label(outer, text="视频（可多选）").grid(row=0, column=0, sticky="nw", pady=4)
        video_box = ttk.Frame(outer)
        video_box.grid(row=0, column=1, columnspan=2, sticky="ew", padx=8)
        video_box.columnconfigure(0, weight=1)
        self.video_list = tk.Listbox(video_box, height=4, selectmode="extended")
        self.video_list.grid(row=0, column=0, rowspan=4, sticky="ew")
        vsb = ttk.Scrollbar(video_box, command=self.video_list.yview)
        vsb.grid(row=0, column=1, rowspan=4, sticky="ns")
        self.video_list.configure(yscrollcommand=vsb.set)
        ttk.Button(video_box, text="添加视频…", command=self.add_videos).grid(row=0, column=2, padx=4)
        ttk.Button(video_box, text="添加文件夹…", command=self.add_folder).grid(row=1, column=2, padx=4)
        ttk.Button(video_box, text="移除选中", command=self.remove_selected).grid(row=2, column=2, padx=4)
        ttk.Button(video_box, text="清空", command=self.clear_videos).grid(row=3, column=2, padx=4)

        for row, label, var, callback in (
            (1, "字幕（可选）", self.subtitle, self._browse_subtitle),
            (2, "输出目录", self.output, self._browse_output),
        ):
            ttk.Label(outer, text=label).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(outer, textvariable=var).grid(row=row, column=1, sticky="ew", padx=8)
            ttk.Button(outer, text="浏览…", command=callback).grid(row=row, column=2)
        options = ttk.Frame(outer)
        options.grid(row=3, column=0, columnspan=3, sticky="ew", pady=6)
        ttk.Label(options, text="目标分钟").pack(side="left")
        ttk.Entry(options, textvariable=self.minutes, width=9).pack(side="left", padx=6)
        ttk.Label(options, text="DeepSeek 模型").pack(side="left", padx=(12, 0))
        ttk.Entry(options, textvariable=self.model, width=25).pack(side="left", padx=6)
        ttk.Label(outer, text="DeepSeek Key").grid(row=4, column=0, sticky="w")
        ttk.Entry(outer, textvariable=self.key, show="•").grid(row=4, column=1, sticky="ew", padx=8)
        ttk.Label(outer, text="留空使用 DEEPSEEK_API_KEY；仅用于本次运行，不保存。").grid(row=5, column=1, sticky="w", padx=8)
        mode_frame = ttk.Frame(outer)
        mode_frame.grid(row=6, column=0, columnspan=3, sticky="w", pady=8)
        ttk.Label(mode_frame, text="识别模式：").pack(side="left")
        ttk.Radiobutton(mode_frame, text="本地识别", variable=self.mode, value="local").pack(side="left")
        ttk.Radiobutton(mode_frame, text="已有字幕", variable=self.mode, value="subtitle").pack(side="left", padx=12)
        toggles = ttk.Frame(outer)
        toggles.grid(row=7, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(toggles, text="只识别字幕（不调用 DeepSeek、免费）",
                        variable=self.asr_only).pack(side="left")
        ttk.Checkbutton(toggles, text="另外创建剪映草稿（非默认）",
                        variable=self.draft).pack(side="left", padx=16)
        ttk.Checkbutton(toggles, text="运行时自动最小化，完成后提醒",
                        variable=self.auto_min).pack(side="left")
        ttk.Checkbutton(toggles, text="不合并素材（多源直拼，省磁盘）",
                        variable=self.no_merge).pack(side="left", padx=16)
        ttk.Checkbutton(toggles, text="自动匹配同名音频（收音备份）",
                        variable=self.use_audio).pack(side="left", padx=16)
        ttk.Checkbutton(toggles, text="记住 Key（明文保存在本机）",
                        variable=self.remember_key).pack(side="left", padx=16)
        ttk.Label(outer, text="多个视频按文件名自然排序；默认“不合并”，直接输出多源 JSON（省磁盘和时间）。取消该勾选才会先合成为一个文件。\n默认仅生成 JSON；目标时长为参考，不保证精确。本地识别依赖本机 ASR 模型，首次使用可能需要准备。", wraplength=780).grid(row=8, column=0, columnspan=3, sticky="w", pady=6)
        buttons = ttk.Frame(outer)
        buttons.grid(row=9, column=0, columnspan=3, sticky="w")
        self.start_button = ttk.Button(buttons, text="开始", command=self.start)
        self.start_button.pack(side="left")
        self.cancel_button = ttk.Button(buttons, text="取消", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        self.open_button = ttk.Button(buttons, text="打开结果目录", command=self.open_result, state="disabled")
        self.open_button.pack(side="left")
        self.jy_button = ttk.Button(buttons, text="剪映识别字幕…", command=self.jianying_recognition)
        self.jy_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="提示词…", command=lambda: PromptDialog(self)).pack(side="left")
        self.resume_button = ttk.Button(buttons, text="补充识别…", command=self.pick_resume)
        self.resume_button.pack(side="left", padx=8)
        self.result_dir = None
        ttk.Label(outer, textvariable=self.stage).grid(row=10, column=0, columnspan=2, sticky="w", pady=(10, 2))
        ttk.Label(outer, textvariable=self.eta).grid(row=10, column=2, sticky="e")
        self.progress = ttk.Progressbar(outer, maximum=100)
        self.progress.grid(row=11, column=0, columnspan=3, sticky="ew")
        outer.rowconfigure(12, weight=1)
        log_frame = ttk.Frame(outer)
        log_frame.grid(row=12, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        self.log = tk.Text(log_frame, wrap="word", state="disabled")
        self.log.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=scroll.set)

    VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".m2ts", ".webm")

    def _refresh_videos(self):
        self.videos.sort(key=lambda p: natural_key(Path(p).stem))
        self.video_list.delete(0, "end")
        for path in self.videos:
            self.video_list.insert("end", path)

    def add_videos(self):
        paths = filedialog.askopenfilenames(
            title="选择视频（可多选，支持不同文件夹）",
            filetypes=[("视频", "*.mp4 *.mov *.mkv *.avi *.m4v *.mts *.m2ts *.webm"), ("所有文件", "*.*")],
        )
        for path in paths:
            if path not in self.videos:
                self.videos.append(path)
        self._refresh_videos()

    def add_folder(self):
        folder = filedialog.askdirectory(title="选择素材文件夹（按文件名排序加入）")
        if not folder:
            return
        base = Path(folder)
        found = [str(p) for p in base.rglob("*") if p.suffix.lower() in self.VIDEO_EXTS and p.is_file()]
        for path in found:
            if path not in self.videos:
                self.videos.append(path)
        self._refresh_videos()
        self._append(f"从 {folder} 加入 {len(found)} 个视频（已按文件名排序）。")

    def remove_selected(self):
        for index in reversed(self.video_list.curselection()):
            del self.videos[index]
        self._refresh_videos()

    def clear_videos(self):
        self.videos.clear()
        self._refresh_videos()

    def _browse_subtitle(self):
        paths = filedialog.askopenfilenames(
            title="选择字幕（可多选；一份=整片，多份=按文件名对应各视频）",
            filetypes=[("字幕", "*.srt *.txt"), ("所有文件", "*.*")],
        )
        if not paths:
            return
        self.subtitles = list(paths)
        if len(paths) == 1:
            self.subtitle.set(paths[0])
        else:
            self.subtitle.set(f"{len(paths)} 份字幕（按文件名匹配）")

    def _browse_output(self):
        path = filedialog.askdirectory(title="选择输出目录")
        if path:
            self.output.set(path)

    def _append(self, message):
        text = str(message)
        if self.secret:
            text = text.replace(self.secret, "[密钥已隐藏]")
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _validated_command(self):
        videos = [Path(p).expanduser() for p in self.videos]
        subs = [Path(p).expanduser() for p in self.subtitles]
        output_text = self.output.get().strip()
        if not videos:
            raise ValueError("请至少添加一个视频文件。")
        for video in videos:
            if not video.is_file():
                raise ValueError(f"视频不存在：{video}")
        for sub in subs:
            if not sub.is_file():
                raise ValueError(f"字幕不存在：{sub}")
        if self.mode.get() == "subtitle":
            if not subs:
                raise ValueError("已有字幕模式需要选择字幕文件。")
            if len(subs) not in (1, len(videos)):
                raise ValueError(
                    f"有 {len(videos)} 个视频，请给 1 份整片字幕，或 {len(videos)} 份按文件名对应的字幕。")
        if self.mode.get() not in ("local", "subtitle"):
            raise ValueError("无效的识别模式。")
        if not output_text or not Path(output_text).expanduser().is_dir():
            raise ValueError("请选择存在的输出目录。")
        output = Path(output_text).expanduser()
        try:
            minutes = float(self.minutes.get().strip())
            if not math.isfinite(minutes) or minutes <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("目标分钟必须是大于零的有限数字。") from None
        model = self.model.get().strip()
        if not model:
            raise ValueError("请输入 DeepSeek 模型名。")
        if not PIPELINE.is_file():
            raise ValueError(f"后端尚不可用：未找到 {PIPELINE}。")
        cmd = [sys.executable, "-u", str(PIPELINE)]
        for video in videos:
            cmd.extend(["--video", str(video)])
        cmd.extend(["--output-dir", str(output), "--target-minutes", str(minutes),
                    "--model", model, "--asr-mode", self.mode.get()])
        if subs:
            for sub in subs:
                cmd.extend(["--subtitle", str(sub)])
        if self.draft.get() and not self.asr_only.get():
            cmd.append("--make-draft")
        work = Path(__file__).resolve().parent / "work"
        work.mkdir(exist_ok=True)
        prompt_file = work / "prompt.txt"
        prompt_file.write_text(self.prompt_text, encoding="utf-8")
        cmd.extend(["--prompt-file", str(prompt_file)])
        if self.asr_only.get():
            cmd.append("--asr-only")
        if self.no_merge.get():
            cmd.append("--no-merge")
        if not self.use_audio.get():
            cmd.append("--no-audio")
        if self.resume_dir:
            cmd.extend(["--task-dir", self.resume_dir])
        return cmd

    def open_result(self):
        if self.result_dir and Path(self.result_dir).is_dir():
            try:
                os.startfile(self.result_dir)  # type: ignore[attr-defined]
            except OSError as exc:
                messagebox.showerror("无法打开", str(exc), parent=self)

    def _probe_duration(self, video):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            capture_output=True, text=True, timeout=60,
        )
        value = float(result.stdout.strip())
        if not math.isfinite(value) or value <= 0:
            raise ValueError("读不出视频时长，请检查 ffprobe 或素材。")
        return value

    def _open_jianying(self):
        apps = Path(os.environ.get("LOCALAPPDATA", "")) / "JianyingPro" / "Apps"
        exes = sorted(apps.glob("*/JianyingPro.exe"),
                      key=lambda p: p.stat().st_mtime, reverse=True) if apps.is_dir() else []
        if exes:
            subprocess.Popen([str(exes[0])], cwd=str(exes[0].parent))
            return True
        return False

    def jianying_recognition(self):
        """生成整片草稿（多素材按文件名顺序拼接）→ 打开剪映 → 等用户识别并导出 SRT。"""
        videos = [Path(p).expanduser() for p in self.videos]
        if not videos:
            messagebox.showerror("无法开始", "请先添加视频文件。", parent=self)
            return
        for video in videos:
            if not video.is_file():
                messagebox.showerror("无法开始", f"视频不存在：{video}", parent=self)
                return
        clips = []
        try:
            for video in videos:
                duration = self._probe_duration(video)
                clips.append({"action": "keep", "source": str(video),
                              "start": 0, "end": round(duration, 3)})
        except Exception as exc:
            messagebox.showerror("无法读取时长", str(exc), parent=self)
            return
        work = Path(__file__).resolve().parent / "work"
        work.mkdir(exist_ok=True)
        full = work / ("full_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
        full.write_text(json.dumps(
            {"source": str(videos[0]), "clips": clips},
            ensure_ascii=False, indent=2), encoding="utf-8")
        draft_name = "识别字幕_" + videos[0].stem[:20]
        self.jy_button.configure(state="disabled")
        self.stage.set("正在生成整片草稿…")
        self.update_idletasks()
        try:
            child = subprocess.run(
                [sys.executable, str(ROOT / "make_jianying_draft.py"),
                 "-j", str(full), "-i", str(videos[0]), "--draft-name", draft_name],
                cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
        finally:
            self.jy_button.configure(state="normal")
            self.stage.set("等待开始")
        if child.returncode:
            tail = "\n".join((child.stdout or "").strip().splitlines()[-10:])
            messagebox.showerror("草稿生成失败", tail or "没有输出，见命令行日志。", parent=self)
            return
        if not self._open_jianying():
            messagebox.showwarning("未找到剪映", "草稿已生成，但没找到剪映安装路径，请手动打开剪映。", parent=self)
        WaitSrtDialog(self, draft_name, time.time())

    def pick_resume(self):
        folder = filedialog.askdirectory(title="选择之前任务的输出子目录（含 识别字幕_*.srt）",
                                         initialdir=self.output.get().strip() or None)
        if not folder:
            return
        self.resume_dir = folder
        self.stage.set(f"补充识别：{Path(folder).name}")
        self._append(f"补充识别已选择任务目录：{folder}（已存在的字幕会跳过）。")

    def _save_config(self, persist_key=False):
        cfg = load_config()
        data = {
            "output_dir": self.output.get().strip(),
            "minutes": self.minutes.get().strip(),
            "model": self.model.get().strip(),
            "mode": self.mode.get(),
            "no_merge": self.no_merge.get(),
            "auto_min": self.auto_min.get(),
            "remember_key": self.remember_key.get(),
            "use_audio": self.use_audio.get(),
            "videos": list(self.videos),
            "prompt": self.prompt_text,
        }
        if self.remember_key.get():
            data["api_key"] = self.key.get().strip() if persist_key else cfg.get("api_key", "")
        else:
            data["api_key"] = ""
        write_config(data)

    def start(self):
        if self.running:
            return
        try:
            cmd = self._validated_command()
        except (ValueError, OSError) as exc:
            messagebox.showerror("无法开始", str(exc), parent=self)
            return
        if not self.asr_only.get() and not messagebox.askyesno("确认发送字幕", "开始后，后端将整份字幕发送至 DeepSeek 官方服务处理，可能产生费用。请确认您有权发送相关内容。\n\n选择本地识别时，语音识别在本机进行；所得到的字幕仍会发送至 DeepSeek。模型及其依赖是否已安装由后端检查，可能需要事先准备。\n\n目标时长仅供参考，不保证精确。是否继续？", parent=self):
            return
        if self.asr_only.get():
            self._append("只识别字幕模式：不调用 DeepSeek，也不会生成时间线 JSON。")
        if self.draft.get() and not messagebox.askyesno("确认创建草稿", "后端将被请求创建剪映草稿；草稿目录的覆盖保护由后端负责。继续吗？", parent=self):
            return
        env = os.environ.copy()
        self.secret = self.key.get() or env.get("DEEPSEEK_API_KEY", "")
        self._save_config(persist_key=True)
        if self.secret:
            env["DEEPSEEK_API_KEY"] = self.secret
        self.key.set("")
        self.running = True
        self.cancel_requested = False
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress["value"] = 0
        self.stage.set("正在启动")
        self.eta.set("预计剩余：未知")
        self.result_dir = None
        self.open_button.configure(state="disabled")
        self._append("正在启动后端…")
        threading.Thread(target=self._run, args=(cmd, env), daemon=True).start()
        if self.auto_min.get():
            self.after(400, self.iconify)

    def _run(self, cmd, env):
        proc = None
        try:
            # No shell and no key in command line. Merge stderr to prevent a full pipe deadlock.
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env, cwd=str(PIPELINE.parent.parent),
                                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.events.put(("started", proc))
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                try:
                    obj = json.loads(line)
                except (ValueError, TypeError):
                    obj = None
                self.events.put(("protocol", obj) if isinstance(obj, dict) else ("log", line))
            code = proc.wait()
            self.events.put(("finished", code))
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            self.events.put(("error", str(exc)))

    @staticmethod
    def _stop_process(proc):
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        except OSError:
            pass

    def cancel(self):
        if not self.running or self.cancel_requested:
            return
        self.cancel_requested = True
        self.cancel_button.configure(state="disabled")
        self.stage.set("正在取消…")
        self._append("已请求取消，正在终止后端进程。")
        if self.process is not None:
            threading.Thread(target=self._stop_process, args=(self.process,), daemon=True).start()

    def close_window(self):
        self._save_config(False)
        if self.running:
            self.closing = True
            self.cancel()
            self.withdraw()
        else:
            self.destroy()

    def _handle_protocol(self, obj):
        kind = obj.get("type")
        if kind == "progress":
            try:
                fraction = float(obj.get("fraction"))
                if math.isfinite(fraction):
                    self.progress["value"] = max(0, min(100, fraction * 100))
            except (TypeError, ValueError, OverflowError):
                pass
            stage = str(obj.get("stage") or "处理中")
            message = str(obj.get("message") or "")
            # Backend output is untrusted and can accidentally include the key.
            if self.secret:
                stage = stage.replace(self.secret, "[密钥已隐藏]")
                message = message.replace(self.secret, "[密钥已隐藏]")
            self.stage.set(f"{stage}：{message}" if message else stage)
            self.eta.set("预计剩余：" + format_eta(obj.get("eta_seconds")))
        elif kind == "log":
            self._append(obj.get("message", ""))
        elif kind == "result":
            self._append("结果：" + json.dumps(obj, ensure_ascii=False, default=str))
            self.result_dir = obj.get("task_dir")
            if self.result_dir:
                self.open_button.configure(state="normal")
        else:
            self._append(json.dumps(obj, ensure_ascii=False, default=str))

    def _drain_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "started":
                    self.process = data
                    if self.cancel_requested:
                        threading.Thread(target=self._stop_process, args=(data,), daemon=True).start()
                elif kind == "log":
                    self._append(data)
                elif kind == "protocol":
                    self._handle_protocol(data)
                elif kind in ("finished", "error"):
                    if self.cancel_requested:
                        self.stage.set("已取消")
                        self._append("后端进程已停止；已产生的文件不会自动删除。")
                    elif kind == "error":
                        self.stage.set("启动或运行失败")
                        self._append("后端错误：" + str(data))
                    elif data == 0:
                        self.stage.set("后端已完成")
                        self.progress["value"] = 100
                        self._append("后端进程正常退出。")
                    else:
                        self.stage.set("后端运行失败")
                        self._append(f"后端退出码：{data}")
                    self.running = False
                    self.process = None
                    self.secret = ""
                    self.eta.set("预计剩余：未知")
                    self.start_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    if not self.closing:
                        try:
                            self.deiconify()
                            self.lift()
                        except tk.TclError:
                            pass
                        self.bell()
                        if data == 0 and not self.cancel_requested:
                            messagebox.showinfo(
                                "完成",
                                "粗剪任务完成。点“打开结果目录”可查看时间线 JSON 和字幕。",
                                parent=self,
                            )
                    if self.closing:
                        self.destroy()
                        return
        except queue.Empty:
            pass
        self.after(100, self._drain_events)


def main():
    App().mainloop()


if __name__ == "__main__":
    main()
