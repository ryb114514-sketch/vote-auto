# -*- coding: utf-8 -*-
"""
点赞投票 · 可视化监控面板
=========================

一个 Tkinter 窗口，实时显示投票进度：
    · 顶部状态卡：运行状态 / 累计轮次 / 累计投票数 / 成功失败
    · 作品票数表：每个作品累计拿到多少票（东方智教、苍龙辅师加权情况一目了然）
    · 实时日志区：滚动显示脚本输出
    · 控制按钮：启动 / 停止

面板本身不执行投票，它以「监控者」身份运行 autolike.py 并读取其日志与状态文件。
autolike.py 每轮结束会把统计写入 autolike_state.json，面板据此刷新票数表。

用法：
    python gui.py
"""
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(BASE_DIR, "autolike.py")
LOG_FILE = os.path.join(BASE_DIR, "autolike.log")
STATE_FILE = os.path.join(BASE_DIR, "autolike_state.json")
PID_FILE = os.path.join(BASE_DIR, "autolike.pid")
STOP_FILE = os.path.join(BASE_DIR, "autolike.stop")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
ERR_FILE = os.path.join(BASE_DIR, "gui_error.log")

# 面板本身是无控制台进程，调用 taskkill / powershell 时若不指定，Windows 会
# 为它们新建控制台窗口（就是那个反复闪的 cmd 黑窗）。统一静默。
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# 统计作品票数用的日志正则
RE_ROUND_OK = re.compile(r"^第\s*(\d+)\s*轮成功")
RE_ROUND_FAIL = re.compile(r"^第\s*(\d+)\s*轮失败")
RE_VOTE_OK = re.compile(r"✓《(.+?)》")
RE_VOTE_FAIL = re.compile(r"✗《(.+?)》")
RE_PLAN = re.compile(r"本轮计划投票：(.+)")


class Runner:
    """在后台线程里跑 autolike.py，并把日志行投递到队列。"""

    def __init__(self):
        self.q = queue.Queue()
        self.proc = None
        self.thread = None
        self._stop_flag = False

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, extra_args=None):
        if self.running:
            return
        self._stop_flag = False
        # 删除停止标志，确保新进程能正常启动
        try:
            if os.path.exists(STOP_FILE):
                os.remove(STOP_FILE)
        except Exception:
            pass
        # 新进程用 pythonw（无控制台窗口），stdout 重定向到管道由本进程读取
        args = [sys.executable, "-u", SCRIPT] + (extra_args or [])
        self.proc = subprocess.Popen(
            args, cwd=BASE_DIR, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                if not raw:
                    break
                line = self._decode(raw)
                if line:
                    self.q.put(line)
        except Exception:
            pass
        finally:
            self.q.put("__EXIT__")

    @staticmethod
    def _decode(raw):
        """解码子进程输出：优先 UTF-8，失败则回退 GBK（中文 Windows 默认编码）。"""
        for enc in ("utf-8", "gbk", "mbcs"):
            try:
                return raw.decode(enc).rstrip()
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", "replace").rstrip()

    def stop(self):
        """优雅停止：写停止标志 → 等待 → 强制结束进程树 → 清理 Chrome 残留。"""
        if not self.running:
            return
        self._stop_flag = True
        try:
            with open(STOP_FILE, "w") as f:
                f.write("stop")
        except Exception:
            pass
        deadline = time.time() + 25
        while time.time() < deadline and self.running:
            time.sleep(0.5)
        if self.running:
            # 强制结束整个进程树（连带 Chrome 无痕窗口）
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                               capture_output=True, timeout=30,
                               creationflags=NO_WINDOW)
            except Exception:
                pass
        # 兜底：Chrome 的 GPU/渲染子进程会脱离父进程树，taskkill /T 杀不到，
        # 必须按 profile 路径精确清理，否则会残留一堆后台 Chrome。
        self._kill_leftover_chrome()
        try:
            if os.path.exists(STOP_FILE):
                os.remove(STOP_FILE)
        except Exception:
            pass

    @staticmethod
    def _kill_leftover_chrome(timeout=25):
        """按 profile 目录精确杀掉残留的 Chrome 进程。"""
        for name in ("autolike_profile", "votestats_profile", "votestats_reader"):
            raw = os.path.join(tempfile.gettempdir(), name).replace("/", "\\").lower()
            ps = (
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                "Where-Object { $_.CommandLine -like '*" + raw + "*' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                "-ErrorAction SilentlyContinue }"
            )
            try:
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                "-Command", ps],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=timeout,
                               creationflags=NO_WINDOW)
            except Exception:
                pass


class Panel(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("点赞投票 · 实时监控面板")
        self.geometry("1240x820")
        self.minsize(1000, 660)
        self.configure(bg="#0f1420")
        # 放在屏幕右上角，避免遮挡主工作区
        try:
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            self.geometry("1240x820+%d+%d" % (max(0, sw - 1250), 10))
        except Exception:
            pass

        self.runner = Runner()
        self.votes = {}          # 作品 -> 累计票数
        self.round_no = 0
        self.ok_rounds = 0
        self.fail_rounds = 0
        self.total_votes = 0
        self.log_lines = []
        self._build_style()
        self._build_ui()
        self.after(200, self._poll)
        # 打开面板就自动读一次后台数据，不用手动点刷新
        self.after(900, self.on_refresh_stats)
        # run_gui.bat --autostart：面板起来后自动开始投票
        if "--autostart" in sys.argv:
            self.after(2500, self.on_start)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------ UI 构建
    def _build_style(self):
        # 统一字号基准（整体放大，便于阅读）
        self.font_ui = ("Microsoft YaHei UI", 13)
        self.font_big = ("Microsoft YaHei UI", 26, "bold")
        self.font_mid = ("Microsoft YaHei UI", 15, "bold")
        self.font_log = ("Consolas", 12)
        self.font_tree = ("Microsoft YaHei UI", 13)
        self.font_tree_head = ("Microsoft YaHei UI", 13, "bold")
        self.font_sec = ("Microsoft YaHei UI", 15, "bold")

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#0f1420")
        style.configure("Card.TFrame", background="#182031")
        style.configure("TLabel", background="#182031", foreground="#e6ecf5",
                        font=self.font_ui)
        style.configure("Dark.TLabel", background="#0f1420", foreground="#e6ecf5",
                        font=self.font_ui)
        style.configure("Title.TLabel", background="#0f1420", foreground="#ffffff",
                        font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Sub.TLabel", background="#0f1420", foreground="#8b98ad",
                        font=("Microsoft YaHei UI", 13))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 13, "bold"))
        style.map("Accent.TButton",
                  background=[("!disabled", "#2563eb"), ("active", "#1d4ed8")],
                  foreground=[("!disabled", "#ffffff")])
        style.configure("Danger.TButton", font=("Microsoft YaHei UI", 13, "bold"))
        style.map("Danger.TButton",
                  background=[("!disabled", "#b91c1c"), ("active", "#991b1b")],
                  foreground=[("!disabled", "#ffffff")])
        # 所有按钮/勾选/单选统一字号（否则会回退到主题默认的小字）
        style.configure("TButton", font=("Microsoft YaHei UI", 12))
        style.configure("TCheckbutton", font=("Microsoft YaHei UI", 12),
                        background="#0f1420", foreground="#c7d2e0")
        style.configure("TRadiobutton", font=("Microsoft YaHei UI", 12),
                        background="#0f1420", foreground="#c7d2e0")
        style.configure("Treeview", background="#111827", fieldbackground="#111827",
                        foreground="#dbe4f0", rowheight=34,
                        borderwidth=0, font=self.font_tree)
        style.configure("Treeview.Heading", background="#1f2a3d",
                        foreground="#c7d2e0", font=self.font_tree_head)
        style.map("Treeview", background=[("selected", "#2563eb")],
                  foreground=[("selected", "#ffffff")])
        style.configure("TNotebook.Tab", font=("Microsoft YaHei UI", 13, "bold"))
        self._all_widgets = []

    def _build_ui(self):
        # ---- 标题栏 ----
        head = ttk.Frame(self)
        head.pack(fill="x", padx=16, pady=(14, 6))
        ttk.Label(head, text="点赞投票 · 实时监控面板", style="Title.TLabel").pack(side="left")
        ttk.Label(head, text="自动投票 m=pub5 · 每轮 3 票 · 苍龙辅师加权",
                  style="Sub.TLabel").pack(side="left", padx=14)

        self.status_dot = tk.Label(head, text="● 已停止", bg="#0f1420",
                                   fg="#7c8899", font=self.font_mid)
        self.status_dot.pack(side="right")

        # ---- 统计卡片 ----
        cards = ttk.Frame(self, style="Dark.TFrame")
        cards.pack(fill="x", padx=16, pady=(4, 10))
        self.card_vars = {}
        specs = [("round", "当前轮次", "0"), ("votes", "累计投票", "0"),
                 ("ok", "成功轮次", "0"), ("fail", "失败轮次", "0")]
        for key, label, val in specs:
            f = ttk.Frame(cards, style="Card.TFrame")
            f.pack(side="left", fill="x", expand=True, padx=(0, 10))
            ttk.Label(f, text=label, style="TLabel").pack(anchor="w", padx=14, pady=(10, 0))
            v = ttk.Label(f, text=val, style="TLabel", font=self.font_big,
                          foreground="#5eead4")
            v.pack(anchor="w", padx=14, pady=(0, 10))
            self.card_vars[key] = v

        # ---- 中部：标签页（投票监控 / 后台票数 / 评委名单）----
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=16)
        self.nb = nb

        # ===== 标签页 1：投票监控 =====
        tab1 = ttk.Frame(nb, style="Dark.TFrame")
        nb.add(tab1, text="  投票监控  ")

        left = ttk.Frame(tab1, style="Dark.TFrame")
        left.pack(side="left", fill="both", expand=True, padx=(0, 10))

        ttk.Label(left, text="各作品累计票数（本脚本投出的）", style="Dark.TLabel",
                  font=self.font_sec).pack(anchor="w", pady=(0, 6))
        cols = ("work", "votes", "share")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=12)
        self.tree.heading("work", text="作品")
        self.tree.heading("votes", text="票数")
        self.tree.heading("share", text="占比")
        self.tree.column("work", width=260, anchor="w")
        self.tree.column("votes", width=90, anchor="center")
        self.tree.column("share", width=110, anchor="center")
        self.tree.pack(fill="both", expand=True)

        right = ttk.Frame(tab1, style="Dark.TFrame")
        right.pack(side="left", fill="both", expand=True)
        ttk.Label(right, text="实时日志", style="Dark.TLabel",
                  font=self.font_sec).pack(anchor="w", pady=(0, 6))

        logbox = tk.Frame(right, bg="#111827", highlightbackground="#1f2a3d",
                          highlightthickness=1)
        logbox.pack(fill="both", expand=True)
        self.log_text = tk.Text(logbox, bg="#111827", fg="#cbd5e1", font=self.font_log,
                                wrap="none", bd=0, insertbackground="#cbd5e1",
                                state="disabled")
        sy = ttk.Scrollbar(logbox, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sy.set)
        sy.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        # ===== 标签页 2：后台票数（真实云端数据）=====
        tab2 = ttk.Frame(nb, style="Dark.TFrame")
        nb.add(tab2, text="  后台票数（真实数据）  ")

        tbar = ttk.Frame(tab2, style="Dark.TFrame")
        tbar.pack(fill="x", pady=(0, 6))
        ttk.Label(tbar, text="直接读取投票站云端数据库 like_ballots 表",
                  style="Dark.TLabel").pack(side="left")
        self.btn_refresh = ttk.Button(tbar, text="⟳  刷新后台数据",
                                      command=self.on_refresh_stats)
        self.btn_refresh.pack(side="right")

        self.stats_info = ttk.Label(tab2, text="尚未加载，点击「刷新后台数据」",
                                    style="Dark.TLabel")
        self.stats_info.pack(anchor="w", pady=(0, 6))

        body = ttk.Frame(tab2, style="Dark.TFrame")
        body.pack(fill="both", expand=True)

        # ---- 左：大众评委票数 ----
        sleft = ttk.Frame(body, style="Dark.TFrame")
        sleft.pack(side="left", fill="both", expand=True, padx=(0, 10))
        self.lbl_pub = ttk.Label(sleft, text="大众评委投票情况", style="Dark.TLabel",
                                  font=self.font_sec)
        self.lbl_pub.pack(anchor="w", pady=(0, 6))
        scols = ("rank", "work", "votes", "bar")
        self.stats_tree = ttk.Treeview(sleft, columns=scols, show="headings", height=13)
        for c, t, w, a in (("rank", "#", 46, "center"), ("work", "作品", 250, "w"),
                           ("votes", "票数", 80, "center"), ("bar", "占比", 150, "w")):
            self.stats_tree.heading(c, text=t)
            self.stats_tree.column(c, width=w, anchor=a)
        self.stats_tree.pack(fill="both", expand=True)

        # ---- 中：专业评委票数 ----
        smid = ttk.Frame(body, style="Dark.TFrame")
        smid.pack(side="left", fill="both", expand=True, padx=(0, 10))
        self.lbl_pro = ttk.Label(smid, text="专业评委投票情况", style="Dark.TLabel",
                                 font=self.font_sec)
        self.lbl_pro.pack(anchor="w", pady=(0, 6))
        self.pro_tree = ttk.Treeview(smid, columns=scols, show="headings", height=13)
        for c, t, w, a in (("rank", "#", 46, "center"), ("work", "作品", 250, "w"),
                           ("votes", "票数", 80, "center"), ("bar", "占比", 150, "w")):
            self.pro_tree.heading(c, text=t)
            self.pro_tree.column(c, width=w, anchor=a)
        self.pro_tree.pack(fill="both", expand=True)

        # ---- 右：部门分布 / 投票趋势 ----
        sright = ttk.Frame(body, style="Dark.TFrame")
        sright.pack(side="left", fill="both", expand=True)
        ttk.Label(sright, text="部门分布 / 投票趋势", style="Dark.TLabel",
                  font=self.font_sec).pack(anchor="w", pady=(0, 6))
        sbox = tk.Frame(sright, bg="#111827", highlightbackground="#1f2a3d",
                        highlightthickness=1)
        sbox.pack(fill="both", expand=True)
        self.stats_text = tk.Text(sbox, bg="#111827", fg="#cbd5e1", font=self.font_log,
                                  wrap="word", bd=0, state="disabled")
        ssy = ttk.Scrollbar(sbox, orient="vertical", command=self.stats_text.yview)
        self.stats_text.configure(yscrollcommand=ssy.set)
        ssy.pack(side="right", fill="y")
        self.stats_text.pack(side="left", fill="both", expand=True)

        # ===== 标签页 3：评委名单（姓名 + 邮箱）=====
        tab3 = ttk.Frame(nb, style="Dark.TFrame")
        nb.add(tab3, text="  专业评委名单  ")

        jbar = ttk.Frame(tab3, style="Dark.TFrame")
        jbar.pack(fill="x", pady=(0, 6))
        ttk.Label(jbar, text="专业评委名单（含邮箱 / 投票作品 / 是否投东方智教）",
                  style="Dark.TLabel").pack(side="left")
        ttk.Button(jbar, text="⟳  刷新名单", command=self.on_refresh_judges
                   ).pack(side="right")

        self.judge_info = ttk.Label(tab3, text="尚未加载，点击「刷新名单」",
                                    style="Dark.TLabel")
        self.judge_info.pack(anchor="w", pady=(0, 6))

        jcols = ("name", "email", "df", "votes", "works")
        self.judge_tree = ttk.Treeview(tab3, columns=jcols, show="headings",
                                       height=18)
        for c, t, w, a in (("name", "姓名", 110, "center"),
                           ("email", "邮箱", 220, "w"),
                           ("df", "东方智教", 90, "center"),
                           ("votes", "票数", 70, "center"),
                           ("works", "投票作品", 480, "w")):
            self.judge_tree.heading(c, text=t)
            self.judge_tree.column(c, width=w, anchor=a)
        jsy = ttk.Scrollbar(tab3, orient="vertical", command=self.judge_tree.yview)
        self.judge_tree.configure(yscrollcommand=jsy.set)
        jsy.pack(side="right", fill="y")
        self.judge_tree.pack(side="left", fill="both", expand=True)

        # ---- 底部按钮 ----
        bar = ttk.Frame(self, style="Dark.TFrame")
        bar.pack(side="bottom", fill="x", padx=16, pady=12)

        self.btn_start = ttk.Button(bar, text="▶  启动投票", style="Accent.TButton",
                                    command=self.on_start, width=16)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(bar, text="■  停止", style="Danger.TButton",
                                   command=self.on_stop, width=12)
        self.btn_stop.pack(side="left", padx=10)
        ttk.Button(bar, text="清空票数", command=self.on_reset).pack(side="left")
        # 目标模式：东方智教大众票数达到该值就自动停（0 = 不限）
        ttk.Label(bar, text="  目标票数").pack(side="left", padx=(10, 2))
        self.target_var = tk.StringVar(value=str(self._load_target()))
        sp = ttk.Spinbox(bar, from_=0, to=99999, increment=10, width=7,
                         textvariable=self.target_var, command=self._save_target)
        sp.pack(side="left")
        sp.bind("<FocusOut>", lambda e: self._save_target())
        ttk.Label(bar, text="（东方智教达此票数自动停，0=不限）",
                  style="Sub.TLabel").pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="打开日志目录", command=self.on_open_dir).pack(side="left", padx=8)
        self.top_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="窗口置顶", variable=self.top_var,
                        command=self.on_top).pack(side="left", padx=(4, 0))

        self.hint = ttk.Label(bar, text="无头运行 · 不弹窗 · 不抢焦点",
                               style="Sub.TLabel")
        self.hint.pack(side="right")

        # 关键：Notebook 的 expand=True 会吃掉所有剩余高度，导致先装好的底部栏被压成
        # 0 高度（表现为窗口底部一片空白、按钮看不见）。重新 pack 一次 Notebook，
        # 让底部栏先占位、Notebook 再吃剩下的空间。
        nb.pack_forget()
        nb.pack(fill="both", expand=True, padx=16)

    # ------------------------------------------------ 事件
    def on_start(self):
        if self.runner.running:
            return
        self.on_reset()
        extra = []
        try:
            tv = int(self.target_var.get() or 0)
        except Exception:
            tv = 0
        if tv > 0:
            extra = ["--target-votes", str(tv)]
        self._save_target()
        self.runner.start(extra or None)
        self._set_status(True)
        self._set_buttons(True)

    # ---------------- 目标票数（记在 config.json，跨次记忆） ----------------
    def _load_target(self):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return int((json.load(f) or {}).get("target_votes") or 0)
        except Exception:
            return 0

    def _save_target(self):
        try:
            tv = int(self.target_var.get() or 0)
        except Exception:
            tv = 0
        try:
            cfg = {}
            if os.path.isfile(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    cfg = json.load(f) or {}
            cfg["target_votes"] = tv
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def on_stop(self):
        if self.runner.running:
            self.runner.stop()
        self._set_status(False)
        self._set_buttons(False)

    def on_reset(self):
        self.votes.clear()
        self.round_no = self.ok_rounds = self.fail_rounds = self.total_votes = 0
        self._refresh_tree()

    def on_open_dir(self):
        try:
            os.startfile(BASE_DIR)
        except Exception:
            pass

    def on_top(self):
        """窗口置顶开关，方便边投票边对照票数。"""
        try:
            self.attributes("-topmost", bool(self.top_var.get()))
            self.lift()
        except tk.TclError:
            pass

    # ------------------------------------------------ 后台数据
    def _reader(self):
        """常驻的无头读取器：首次约 8 秒，之后每次约 3 秒。"""
        r = getattr(self, "_stats_reader", None)
        if r is None:
            import vote_stats as VS
            r = VS.StatsReader()
            self._stats_reader = r
        return r

    def on_refresh_stats(self):
        """在后台线程读取云端数据库，避免阻塞 UI。"""
        if getattr(self, "_stats_busy", False):
            return
        self._stats_busy = True
        self._stats_t0 = time.time()
        self._stats_shown = 0
        self.btn_refresh.state(["disabled"])
        self.stats_info.configure(text="正在读取云端数据…（首次需启动后台浏览器，约 8 秒）")
        self.judge_info.configure(text="正在读取专业评委名单…")
        threading.Thread(target=self._load_stats, daemon=True).start()

    def _load_stats(self):
        try:
            import vote_stats as VS
            # 常驻读取器：复用同一个后台浏览器，避免每次刷新都重启 Chrome
            data = self._reader().fetch(timeout=60)
            if not data or not data.get("ok"):
                raise RuntimeError((data or {}).get("err") or "读取失败")
            # 缓存原始数据，评委名单直接复用，避免再读一次
            self._stats_cache = data
            st_all = VS.analyze(data, None)
            st_pub = VS.analyze(data, "pub")   # 大众（pub3 + pub5）
            st_pro = VS.analyze(data, "pro")
            self.after(0, lambda: self._show_stats(st_all, st_pub, st_pro))
            # 评委名单复用同一份数据，不再重复读取
            self.after(0, self.on_refresh_judges)
        except Exception as e:
            err = "%s" % e      # 立即取值，避免 except 结束后 e 被清除
            self.after(0, lambda: self._show_stats_error(err))

    def _show_stats_error(self, e):
        self._stats_busy = False
        try:
            self.btn_refresh.state(["!disabled"])
            self.stats_info.configure(text="读取失败：%s" % e)
        except tk.TclError:
            pass

    def _fill_rank(self, tree, st):
        """把某个通道的作品排名填进表格。"""
        total = st["total"] or 1
        for item in tree.get_children():
            tree.delete(item)
        for i, (w, n) in enumerate(st["by_work"], 1):
            pct = 100.0 * n / total
            bar = "█" * max(1, min(12, int(pct * 1.2)))
            tree.insert("", "end", values=(i, w, n, "%s%.1f%%" % (bar, pct)),
                        tags=("df",) if "东方智教" in (w or "") else ())
        try:
            tree.tag_configure("df", foreground="#4ade80")
        except tk.TclError:
            pass

    def _show_stats(self, st, st_pub=None, st_pro=None):
        self._stats_busy = False
        try:
            self.btn_refresh.state(["!disabled"])
        except tk.TclError:
            return
        st_pub = st_pub or st
        st_pro = st_pro or st
        total = st["total"] or 1

        # 大众评委 / 专业评委 两张表分别填充
        self._fill_rank(self.stats_tree, st_pub)
        self._fill_rank(self.pro_tree, st_pro)

        try:
            self.lbl_pub.configure(text="大众评委投票情况（%d 票 / %d 人）" % (
                st_pub["total"], len(st_pub["judges"])))
            self.lbl_pro.configure(text="专业评委投票情况（%d 票 / %d 人）" % (
                st_pro["total"], len(st_pro["judges"])))
            self.stats_info.configure(
                text="全站合计 %d 票 ｜ 大众 %d 票（%d 人）｜ 专业 %d 票（%d 人）｜ 更新 %s" % (
                    st["total"], st_pub["total"], len(st_pub["judges"]),
                    st_pro["total"], len(st_pro["judges"]),
                    time.strftime("%H:%M:%S")))
        except tk.TclError:
            pass

        lines = ["【部门分布 · 全站】"]
        for d, n in st["by_dept"]:
            lines.append("  %-22s %5d 票  %5.1f%%  %s" % (
                d or "(未知)", n, 100.0 * n / total, "█" * int(100.0 * n / total / 2)))
        lines.append("")
        lines.append("【投票时间趋势 · 全站】")
        for h, n in st["by_hour"]:
            lines.append("  %s  %4d 票  %s" % (h[5:16], n, "▇" * min(40, n)))
        lines.append("")
        lines.append("【专业评委投票明细】")
        for jk, rows in sorted(st_pro["per_judge"].items(),
                               key=lambda kv: kv[1][-1].get("created_at") or "",
                               reverse=True):
            titles = "、".join((r.get("work_title") or "")[:14] for r in rows)
            last = (rows[-1].get("created_at") or "")[5:16]
            nm = (rows[0].get("judge_name") or jk)
            df = " ✓东方智教" if any("东方智教" in (r.get("work_title") or "")
                                     for r in rows) else ""
            lines.append("  %-10s %2d 票  %s%s  [%s]" % (nm, len(rows), last, df, titles))

        self.stats_text.configure(state="normal")
        self.stats_text.delete("1.0", "end")
        self.stats_text.insert("end", "\n".join(lines))
        self.stats_text.configure(state="disabled")

        # 重绘后把字号重新钉死，避免「点一次刷新字就变小」
        self._force_fonts()

    # ------------------------------------------------ 评委名单（姓名 + 邮箱）
    def on_refresh_judges(self):
        """读取评委名单；专业评委的邮箱记录在编号 PRO-<邮箱> 中。"""
        if getattr(self, "_judges_busy", False):
            return
        self._judges_busy = True
        try:
            self.judge_info.configure(text="正在读取评委名单…")
        except tk.TclError:
            pass
        threading.Thread(target=self._load_judges, daemon=True).start()

    def _load_judges(self):
        try:
            import vote_stats as VS
            data = getattr(self, "_stats_cache", None)
            if not data:
                # 没有缓存才自己拉一次
                data = VS.fetch_ballots(mode="pro")
                if not data or not data.get("ok"):
                    raise RuntimeError((data or {}).get("err") or "读取失败")
                self._stats_cache = data
            st = VS.analyze(data, None)
            self.after(0, lambda: self._show_judges(st))
        except Exception as e:
            err = "%s" % e      # 立即取值，避免 except 结束后 e 被清除
            self.after(0, lambda: self._show_judges_error(err))

    def _show_judges_error(self, e):
        self._judges_busy = False
        try:
            self.judge_info.configure(text="读取失败：%s" % e)
        except tk.TclError:
            pass

    def _show_judges(self, st):
        self._judges_busy = False
        try:
            for item in self.judge_tree.get_children():
                self.judge_tree.delete(item)
        except tk.TclError:
            return

        # 只展示专业评委（mode=pro，姓名+邮箱）
        judges = [j for j in st["judges"].values()
                  if j.get("mode") == "pro" or j.get("email")]
        judges.sort(key=lambda j: j["last_at"], reverse=True)

        df_cnt = 0
        for j in judges:
            fin = st["finalized"].get(j["judge_key"])
            voted_df = j.get("voted_dongfang")
            if voted_df:
                df_cnt += 1
            works = "、".join(j["works"])
            self.judge_tree.insert(
                "", "end",
                values=(j["name"] or "(匿名)", j["email"] or "(无)",
                        "✓ 已投" if voted_df else "— 未投",
                        "%d%s" % (j["votes"], " ✓已提交" if fin else ""),
                        works),
                tags=("df",) if voted_df else ("pro",))

        try:
            self.judge_tree.tag_configure("pro", foreground="#c7d2e0")
            self.judge_tree.tag_configure("df", foreground="#4ade80")
        except tk.TclError:
            pass

        try:
            self.judge_info.configure(
                text="专业评委 %d 位 ｜ 已投「东方智教」 %d 位 ｜ 未投 %d 位 "
                     "｜ 更新时间 %s" % (
                         len(judges), df_cnt, len(judges) - df_cnt,
                         time.strftime("%H:%M:%S")))
        except tk.TclError:
            pass

        self._force_fonts()

    def _set_status(self, running):
        try:
            if running:
                self.status_dot.configure(text="● 运行中", fg="#4ade80")
            else:
                self.status_dot.configure(text="● 已停止", fg="#7c8899")
        except tk.TclError:
            pass

    def _set_buttons(self, running):
        try:
            if running:
                self.btn_start.state(["disabled"])
                self.btn_stop.state(["!disabled"])
            else:
                self.btn_start.state(["!disabled"])
                self.btn_stop.state(["disabled"])
        except tk.TclError:
            pass

    def report_callback_exception(self, exc, val, tb):
        """Tk 回调里的异常：pythonw 没有控制台，写日志而不是静默吞掉。"""
        try:
            import traceback
            with open(ERR_FILE, "a", encoding="utf-8") as f:
                f.write("%s [回调异常] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), val))
                traceback.print_exception(exc, val, tb, file=f)
        except Exception:
            pass

    def _on_close(self):
        # 关掉常驻的后台数据浏览器，别留进程
        try:
            r = getattr(self, "_stats_reader", None)
            if r:
                threading.Thread(target=r.close, daemon=True).start()
        except Exception:
            pass
        if self.runner.running:
            self.runner.stop()
        self.destroy()

    # ------------------------------------------------ 主循环
    def _force_fonts(self):
        """把所有控件的字号重新钉死。

        Tk/ttk 在重绘（例如后台数据刷新后重建表格）时，部分控件会退回
        主题的默认字号，表现为「点一次刷新字就变小」。这里统一重设。
        """
        try:
            style = ttk.Style(self)
            style.configure("TLabel", font=self.font_ui)
            style.configure("Dark.TLabel", font=self.font_ui)
            style.configure("TButton", font=("Microsoft YaHei UI", 12))
            style.configure("TCheckbutton", font=("Microsoft YaHei UI", 12))
            style.configure("TRadiobutton", font=("Microsoft YaHei UI", 12))
            style.configure("Treeview", font=self.font_tree, rowheight=34)
            style.configure("Treeview.Heading", font=self.font_tree_head)
            style.configure("TNotebook.Tab", font=("Microsoft YaHei UI", 13, "bold"))

            # Text 控件的字体不会随 style 变，需逐个显式设定
            for txt in (getattr(self, "log_text", None),
                        getattr(self, "stats_text", None)):
                if txt is not None:
                    txt.configure(font=self.font_log)
        except tk.TclError:
            pass

    def _snap(self, path):
        """把当前窗口内容截图保存到文件（调试用）。"""
        try:
            import ctypes
            from PIL import Image
        except Exception:
            return False
        try:
            ctypes.windll.user32.SetProcessDPIAware()
            u = ctypes.windll.user32
            g = ctypes.windll.gdi32
            hwnd = int(self.frame(), 16) if self.frame().startswith("0x") \
                else int(self.frame())
            r = ctypes.wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            L, T = r.left, r.top
            W, H = r.right - L, r.bottom - T
            hdc = u.GetDC(0)

            class BMI(ctypes.Structure):
                _fields_ = [("biSize", ctypes.wintypes.DWORD),
                            ("biWidth", ctypes.wintypes.LONG),
                            ("biHeight", ctypes.wintypes.LONG),
                            ("biPlanes", ctypes.wintypes.WORD),
                            ("biBitCount", ctypes.wintypes.WORD),
                            ("biCompression", ctypes.wintypes.DWORD),
                            ("biSizeImage", ctypes.wintypes.DWORD),
                            ("biXPelsPerMeter", ctypes.wintypes.LONG),
                            ("biYPelsPerMeter", ctypes.wintypes.LONG),
                            ("biClrUsed", ctypes.wintypes.DWORD),
                            ("biClrImportant", ctypes.wintypes.DWORD)]

            bi = BMI()
            bi.biSize = ctypes.sizeof(BMI)
            bi.biWidth = W
            bi.biHeight = -H
            bi.biPlanes = 1
            bi.biBitCount = 32
            dc = g.CreateCompatibleDC(hdc)
            bmp = g.CreateCompatibleBitmap(hdc, W, H)
            g.SelectObject(dc, bmp)
            u.PrintWindow(hwnd, dc, 2)   # PW_RENDERFULLCONTENT
            buf = ctypes.create_string_buffer(W * H * 4)
            g.GetDIBits(dc, bmp, 0, H, buf, ctypes.byref(bi), 0)
            img = Image.frombuffer("RGBA", (W, H), buf, "raw", "BGRA", 0, 1)
            img.convert("RGB").save(path)
            return True
        except Exception:
            return False

    def _poll(self):
        """定时器回调：消费日志 → 刷新票数 → 重新排定下一次。"""
        try:
            self._poll_once()
        except tk.TclError:
            return          # 窗口已销毁，停止
        self.after(250, self._poll)

    def _poll_once(self):
        # 0) 后台数据读取看门狗：显示已用时间，超时给出明确提示，而不是一直空转
        if getattr(self, "_stats_busy", False):
            t0 = getattr(self, "_stats_t0", None) or time.time()
            elapsed = time.time() - t0
            try:
                if elapsed > 45:
                    self._stats_busy = False
                    self.btn_refresh.state(["!disabled"])
                    self.stats_info.configure(
                        text="读取超时（已 %.0f 秒）。点「⟳ 刷新后台数据」重试，"
                             "若反复超时请检查网络" % elapsed)
                elif elapsed - getattr(self, "_stats_shown", 0) >= 1:
                    self._stats_shown = elapsed
                    self.stats_info.configure(
                        text="正在读取云端数据…  已 %.0f 秒（首次约 8 秒，之后约 3 秒）"
                             % elapsed)
            except tk.TclError:
                pass

        # 1) 消费日志行
        got = False
        while True:
            try:
                line = self.runner.q.get_nowait()
            except queue.Empty:
                break
            if line == "__EXIT__":
                self._set_status(False)
                self._set_buttons(False)
                continue
            got = True
            self._consume(line)
        if got:
            self._refresh_tree()

        # 2) 读取状态文件（跨进程共享统计）
        self._read_state()

        # 3) 常驻浏览器闲置太久就关掉，省内存（每 30 秒检查一次）
        r = getattr(self, "_stats_reader", None)
        now = time.time()
        if (r is not None and not getattr(self, "_stats_busy", False)
                and now - getattr(self, "_idle_check_at", 0) > 30):
            self._idle_check_at = now
            threading.Thread(target=r.maybe_idle_close, daemon=True).start()

    def _consume(self, line):
        self.log_lines.append(line)
        if len(self.log_lines) > 500:
            del self.log_lines[:200]
        self._append_log(line)

        m = RE_ROUND_OK.search(line)
        if m:
            self.round_no = int(m.group(1))
            self.ok_rounds += 1
            return
        m = RE_ROUND_FAIL.search(line)
        if m:
            self.round_no = int(m.group(1))
            self.fail_rounds += 1
            return
        for m in RE_VOTE_OK.finditer(line):
            self._add_vote(m.group(1))
            self.total_votes += 1

    def _add_vote(self, work):
        self.votes[work] = self.votes.get(work, 0) + 1

    def _read_state(self):
        """autolike.py 写出的权威统计，优先于本地解析。"""
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            return
        self.round_no = st.get("round", self.round_no)
        self.ok_rounds = st.get("ok_rounds", self.ok_rounds)
        self.fail_rounds = st.get("fail_rounds", self.fail_rounds)
        self.total_votes = st.get("total_votes", self.total_votes)
        vt = st.get("votes") or {}
        if vt:
            self.votes = vt
        self._refresh_tree()

    def _refresh_tree(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        total = sum(self.votes.values()) or 1
        ordered = sorted(self.votes.items(), key=lambda kv: (-kv[1], kv[0]))
        for work, n in ordered:
            self.tree.insert("", "end", values=(work, n, "%.1f%%" % (100.0 * n / total)))
        if not ordered:
            self.tree.insert("", "end", values=("（尚无投票记录）", 0, ""))

        self.card_vars["round"].configure(text=str(self.round_no))
        self.card_vars["votes"].configure(text=str(self.total_votes))
        self.card_vars["ok"].configure(text=str(self.ok_rounds))
        self.card_vars["fail"].configure(text=str(self.fail_rounds))

    def _append_log(self, line):
        self.log_text.configure(state="normal")
        # 彩色分级
        color = "#cbd5e1"
        if "[ERROR" in line:
            color = "#f87171"
        elif "[WARN" in line:
            color = "#fbbf24"
        elif "✓" in line:
            color = "#4ade80"
        elif "轮成功" in line:
            color = "#60a5fa"
        elif "轮失败" in line:
            color = "#f87171"
        self.log_text.insert("end", line + "\n", color)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")


if __name__ == "__main__":
    try:
        Panel().mainloop()
    except Exception:
        # pythonw 下没有 stderr，启动期异常写到日志里以便排查
        import traceback
        try:
            with open(ERR_FILE, "a", encoding="utf-8") as f:
                f.write("%s [启动失败]\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise
