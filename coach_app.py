"""LOL 语音教练 — 控制面板（tkinter GUI）。

功能：API key 管理、语音选择+试听、回答方式三档、设备选择、
音量增益、热键自定义、实时字幕、启动/停止引擎。
打包: pyinstaller --onefile --noconsole --name LOL语音教练 coach_app.py
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import queue
import threading
import tkinter as tk
import urllib.request
import webbrowser
from tkinter import ttk


def _is_windows_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return True

OPENAI_KEY_URL = "https://platform.openai.com/api-keys"
DOUBAO_KEY_URL = "https://console.volcengine.com/speech/app"
from qwen_coach import QWEN_KEY_URL
QWEN_GUIDE = """━━ 千问凭据申请步骤（已为你打开网页）━━
1. 用阿里云账号登录百炼控制台（北京地域）
2. 左侧「API Key」→ 创建 API Key，复制 sk- 开头那串，填进 Key
3. 空间ID 可不填（不填用 qwen3.5-omni-plus）；填了用最新 qwen3.8-omni-flash，
   在控制台「业务空间」里复制空间 ID
4. 使用前在控制台确认模型权限和计费方式"""

OPENAI_GUIDE = """━━ OpenAI Key 申请步骤（已为你打开网页）━━
1. 登录/注册 OpenAI 账号（需要海外网络环境）
2. 打开的页面就是 API Keys 管理页，点绿色按钮「Create new secret key」
3. 复制生成的 sk- 开头的 key（只显示一次，务必当场复制）
4. 在 Billing 页面确认账号计费状态
5. 回到本面板，把 key 粘贴进上面的输入框 → 点保存 → 启动教练
━━━━━━━━━━━━━━━━━━━━━━━"""

DOUBAO_GUIDE = """━━ 豆包凭据申请步骤（已为你打开网页）━━
1. 注册/登录火山引擎（国内手机号即可），按提示完成实名认证
2. 打开的页面是「应用管理」：点「+创建应用」，名字随便填，
   服务勾选里【只勾「端到端实时语音大模型」】这一项，其它都不勾
3. 创建成功后，回到左侧栏，点「API服务中心」下的「豆包端到端实时语音大模型」
4. 在服务页确认实时语音权限和计费方式
5. 同一页面找到 APP ID 和 Access Token 两个值（Token 可能要点眼睛图标显示）
6. 回到本面板，把两个值分别填进上面的输入框 → 启动教练
━━━━━━━━━━━━━━━━━━━━━━━"""

import keyboard
import sounddevice as sd

import voice_coach as vc

PREVIEW_TEXT = "嗨！我是你的英雄联盟语音教练，这把跟我好好上分！"

# 视觉令牌：沿用「拉片笔记」的浅色工作台风格
C = {
    "bg": "#f5f6f8",        # 页面底色
    "card": "#ffffff",      # 卡片
    "line": "#d9dde3",      # 卡片/分隔细线
    "field_line": "#cbd1d8",
    "ink": "#17202a",       # 主文字
    "sub": "#536071",       # 次级文字
    "muted": "#667085",     # 说明文字
    "soft": "#f8fafc",      # 状态栏/悬停底
    "blue": "#2d6cdf",      # 主色
    "blue_dark": "#2459bd",
    "blue_soft": "#f6f9ff",
    "green": "#1f7a4d",
    "green_soft": "#f0fbf5",
    "green_line": "#a7d7bd",
    "amber": "#7a4d0b",
    "amber_soft": "#fff9ed",
    "amber_line": "#f2d39b",
    "red": "#dc2626",
}
FONT = "Microsoft YaHei UI"


class App:
    def __init__(self) -> None:
        self.config = vc.load_config()
        self.engine: vc.VoiceCoach | None = None
        self.engine_thread: threading.Thread | None = None
        self._restart_job: str | None = None
        self._active_signature: tuple | None = None
        self.log_queue: queue.Queue[str] = queue.Queue()
        vc.LOG = self.log  # 引擎内部日志也进面板

        self.root = tk.Tk()
        self.root.title("LOL 语音教练")
        try:
            import sys
            from pathlib import Path
            ico = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "app.ico"
            if ico.exists():
                self.root.iconbitmap(str(ico))
        except Exception:
            pass
        self.root.geometry("600x940")
        self.root.minsize(540, 840)
        self._build_ui()
        if not _is_windows_admin():
            self.log("⚠ 当前未以管理员权限运行：若切进英雄联盟窗口后按热键没反应，请关闭后右键『以管理员身份运行』（打包版 exe 默认自动提权）。")
        self._warm_version_knowledge_bg()
        self._pump_logs()

    def _warm_version_knowledge_bg(self) -> None:
        """用户打开面板即后台同步最新国服版本公告与当前赛季机制（零 Token 消耗，不卡界面）。"""
        def _worker() -> None:
            try:
                from src.lol_coach_mcp import dragon, meta_sync
                know = meta_sync.sync_on_startup()
                mains = meta_sync.get_player_main_champions(max_champs=4)
                pub = know.get("publicPatch") or "最新"
                cli = know.get("clientPatch") or dragon.version() or "最新"
                loaded = "、".join(know.get("patchesLoaded") or [])
                loaded_txt = f"｜已抓取官方公告 {loaded}" if loaded else ""
                main_txt = f"｜常用英雄 {'/'.join(mains[:3])}" if mains else ""
                self.log(f"[初始化] 最新版本数据已就绪：国服 {pub}（客户端 {cli}{loaded_txt}{main_txt}）")
            except Exception as exc:
                self.log(f"（版本预同步离线兜底：{exc}）")

        threading.Thread(target=_worker, daemon=True).start()

    # ---------- UI ----------

    def _setup_style(self) -> None:
        self.root.configure(bg=C["bg"])
        st = ttk.Style(self.root)
        st.theme_use("clam")
        base = (FONT, 10)
        st.configure(".", font=base, background=C["card"], foreground=C["ink"],
                     bordercolor=C["field_line"], lightcolor=C["card"], darkcolor=C["card"],
                     focuscolor=C["blue"], troughcolor=C["line"])
        st.configure("Card.TFrame", background=C["card"])
        st.configure("Page.TFrame", background=C["bg"])
        st.configure("TLabel", background=C["card"], foreground=C["ink"])
        st.configure("Field.TLabel", background=C["card"], foreground=C["sub"])
        # 输入框、下拉框：白底细灰边，聚焦变蓝
        for w in ("TEntry", "TCombobox"):
            st.configure(w, fieldbackground=C["card"], background=C["card"], padding=(8, 5),
                         bordercolor=C["field_line"], lightcolor=C["card"], darkcolor=C["card"],
                         arrowcolor=C["sub"], insertcolor=C["ink"])
            st.map(w, bordercolor=[("focus", C["blue"]), ("hover", "#8a96a5")],
                   lightcolor=[("focus", C["blue"])], darkcolor=[("focus", C["blue"])],
                   fieldbackground=[("readonly", C["card"])],
                   selectbackground=[("readonly", C["card"])],
                   selectforeground=[("readonly", C["ink"])])
        self.root.option_add("*TCombobox*Listbox.font", base)
        self.root.option_add("*TCombobox*Listbox.selectBackground", C["blue_soft"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", C["blue"])
        self.root.option_add("*TCombobox*Listbox.background", C["card"])
        # 次级按钮：白底灰边
        st.configure("TButton", background=C["card"], foreground=C["ink"], padding=(12, 5),
                     bordercolor=C["field_line"], lightcolor=C["card"], darkcolor=C["card"])
        st.map("TButton", background=[("disabled", C["soft"]), ("pressed", "#eef2f6"),
                                      ("active", C["soft"])],
               bordercolor=[("active", "#8a96a5")], foreground=[("disabled", "#94a3b8")])
        st.configure("TCheckbutton", background=C["card"], foreground=C["ink"],
                     indicatorbackground=C["card"], indicatorforeground=C["blue"],
                     indicatormargin=(0, 0, 6, 0))
        st.map("TCheckbutton", background=[("active", C["card"])],
               indicatorbackground=[("selected", C["blue"]), ("active", C["blue_soft"])],
               indicatorforeground=[("selected", C["card"])])
        st.configure("Horizontal.TScale", background=C["blue"], troughcolor=C["line"],
                     bordercolor=C["card"], lightcolor=C["blue"], darkcolor=C["blue"],
                     sliderthickness=14, gripcount=0)
        st.configure("Vertical.TScrollbar", background=C["soft"], troughcolor=C["card"],
                     bordercolor=C["card"], arrowcolor=C["muted"], lightcolor=C["soft"],
                     darkcolor=C["soft"], gripcount=0)

    def _card(self, parent: tk.Widget, title: str, hint: str = "") -> ttk.Frame:
        """白卡片 + 细灰边 + 小标题，返回内容区。"""
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1,
                         highlightbackground=C["line"], highlightcolor=C["line"])
        outer.pack(fill="x", pady=(0, 10))
        head = tk.Frame(outer, bg=C["card"])
        head.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(head, text=title, bg=C["card"], fg=C["ink"],
                 font=(FONT, 10, "bold")).pack(side="left")
        if hint:
            tk.Label(head, text=hint, bg=C["card"], fg=C["muted"],
                     font=(FONT, 9)).pack(side="left", padx=(8, 0))
        body = ttk.Frame(outer, style="Card.TFrame", padding=(14, 4, 14, 10))
        body.pack(fill="x")
        body.columnconfigure(1, weight=1)
        return body

    def _row_label(self, parent: tk.Widget, row: int, text: str) -> ttk.Label:
        lbl = ttk.Label(parent, text=text, style="Field.TLabel", width=8)
        lbl.grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        return lbl

    @staticmethod
    def _link(parent: tk.Widget, text: str, command) -> tk.Label:
        lbl = tk.Label(parent, text=text, bg=C["card"], fg=C["blue"], cursor="hand2",
                       font=(FONT, 9))
        lbl.bind("<Button-1>", lambda e: command())
        lbl.bind("<Enter>", lambda e: lbl.config(font=(FONT, 9, "underline")))
        lbl.bind("<Leave>", lambda e: lbl.config(font=(FONT, 9)))
        return lbl

    def _build_ui(self) -> None:
        from doubao_coach import DOUBAO_VOICES
        from qwen_coach import QWEN_VOICES

        self._setup_style()
        self._doubao_voices = DOUBAO_VOICES
        self._qwen_voices = QWEN_VOICES

        # ── 顶部工具栏：标题 + 状态胶囊（白底、底部细线，对应拉片笔记 .toolbar）
        bar = tk.Frame(self.root, bg=C["card"], highlightthickness=0)
        bar.pack(fill="x", side="top")
        tk.Frame(self.root, bg=C["line"], height=1).pack(fill="x", side="top")
        title_box = tk.Frame(bar, bg=C["card"])
        title_box.pack(side="left", padx=16, pady=10)
        tk.Label(title_box, text="LOL 语音教练", bg=C["card"], fg=C["ink"],
                 font=(FONT, 13, "bold")).pack(anchor="w")
        tk.Label(title_box, text="按住热键说话，教练读实时战局后语音回答", bg=C["card"],
                 fg=C["muted"], font=(FONT, 9)).pack(anchor="w")
        self.status_label = tk.Label(bar, text="● 未启动", font=(FONT, 9, "bold"),
                                     padx=10, pady=3, highlightthickness=1)
        self.status_label.pack(side="right", padx=16)

        # ── 底部状态栏（对应 .status-bar）
        tk.Frame(self.root, bg=C["line"], height=1).pack(fill="x", side="bottom")
        status_bar = tk.Frame(self.root, bg=C["soft"])
        status_bar.pack(fill="x", side="bottom")
        self.footer_label = tk.Label(status_bar, text="", bg=C["soft"], fg="#334155",
                                     font=(FONT, 9), anchor="w")
        self.footer_label.pack(side="left", padx=14, pady=5)
        tk.Label(status_bar, text="数据只读本机客户端接口", bg=C["soft"], fg=C["muted"],
                 font=(FONT, 9)).pack(side="right", padx=14)

        page = ttk.Frame(self.root, style="Page.TFrame", padding=(14, 12, 14, 10))
        page.pack(fill="both", expand=True)

        # ── 卡片 1：连接
        conn = self._card(page, "连接", "选一家 AI，填好凭据")
        self._row_label(conn, 0, "AI 供应商")
        provider_display = {
            "qwen": "千问（国内直连 · 推荐，能查装备与战绩）",
            "openai": "OpenAI（ChatGPT 语音 · 需代理，全功能）",
            "doubao": "豆包（国内直连 · 备用，开黑语感好）",
        }
        self._provider_map = {v: k for k, v in provider_display.items()}
        saved_prov = self.config.get("provider", "qwen")
        self.provider_var = tk.StringVar(
            value=provider_display.get(saved_prov, provider_display["qwen"])
        )
        provider_combo = ttk.Combobox(conn, textvariable=self.provider_var,
                                      values=list(provider_display.values()), state="readonly")
        provider_combo.grid(row=0, column=1, columnspan=2, sticky="we", pady=5)
        provider_combo.bind("<<ComboboxSelected>>", lambda e: self._on_provider_changed())

        self.cred_label = self._row_label(conn, 1, "OpenAI Key")
        cred_holder = ttk.Frame(conn, style="Card.TFrame")
        cred_holder.grid(row=1, column=1, columnspan=2, sticky="we", pady=5)
        cred_holder.columnconfigure(0, weight=1)

        self.openai_cred = ttk.Frame(cred_holder, style="Card.TFrame")
        self.openai_cred.columnconfigure(0, weight=1)
        self.key_var = tk.StringVar(value=vc.load_api_key())
        ttk.Entry(self.openai_cred, textvariable=self.key_var, show="•").grid(
            row=0, column=0, sticky="we")
        ttk.Button(self.openai_cred, text="保存", width=6, command=self._save_key).grid(
            row=0, column=1, padx=(8, 0))
        self._link(self.openai_cred, "申请 key",
                   lambda: self._open_apply(OPENAI_KEY_URL, OPENAI_GUIDE)).grid(
            row=0, column=2, padx=(10, 0))

        self.doubao_cred = ttk.Frame(cred_holder, style="Card.TFrame")
        self.doubao_cred.columnconfigure(1, weight=1)
        self.doubao_cred.columnconfigure(3, weight=2)
        ttk.Label(self.doubao_cred, text="App ID", style="Field.TLabel").grid(
            row=0, column=0, padx=(0, 6))
        self.doubao_appid_var = tk.StringVar(value=self.config.get("doubao_app_id", ""))
        ttk.Entry(self.doubao_cred, textvariable=self.doubao_appid_var, width=10).grid(
            row=0, column=1, sticky="we")
        ttk.Label(self.doubao_cred, text="Token", style="Field.TLabel").grid(
            row=0, column=2, padx=(10, 6))
        self.doubao_token_var = tk.StringVar(value=self.config.get("doubao_access_key", ""))
        ttk.Entry(self.doubao_cred, textvariable=self.doubao_token_var, show="•").grid(
            row=0, column=3, sticky="we")
        self._link(self.doubao_cred, "申请",
                   lambda: self._open_apply(DOUBAO_KEY_URL, DOUBAO_GUIDE)).grid(
            row=0, column=4, padx=(10, 0))
        self.qwen_cred = ttk.Frame(cred_holder, style="Card.TFrame")
        self.qwen_cred.columnconfigure(1, weight=2)
        self.qwen_cred.columnconfigure(3, weight=1)
        ttk.Label(self.qwen_cred, text="Key", style="Field.TLabel").grid(
            row=0, column=0, padx=(0, 6))
        self.qwen_key_var = tk.StringVar(value=self.config.get("qwen_api_key", ""))
        ttk.Entry(self.qwen_cred, textvariable=self.qwen_key_var, show="•").grid(
            row=0, column=1, sticky="we")
        ttk.Label(self.qwen_cred, text="空间ID", style="Field.TLabel").grid(
            row=0, column=2, padx=(10, 6))
        self.qwen_ws_var = tk.StringVar(value=self.config.get("qwen_workspace", ""))
        ttk.Entry(self.qwen_cred, textvariable=self.qwen_ws_var, width=10).grid(
            row=0, column=3, sticky="we")
        self._link(self.qwen_cred, "申请",
                   lambda: self._open_apply(QWEN_KEY_URL, QWEN_GUIDE)).grid(
            row=0, column=4, padx=(10, 0))
        for f in (self.openai_cred, self.doubao_cred, self.qwen_cred):
            f.grid(row=0, column=0, sticky="we")

        self._row_label(conn, 2, "网络代理")
        proxy_cfg = self.config.get("proxy", "auto")
        proxy_display = {"auto": "自动检测", "": "直连（不用代理）"}.get(proxy_cfg, proxy_cfg)
        self.proxy_var = tk.StringVar(value=proxy_display)
        proxy_combo = ttk.Combobox(conn, textvariable=self.proxy_var,
                                   values=["自动检测", "直连（不用代理）", "http://127.0.0.1:7890"])
        proxy_combo.grid(row=2, column=1, columnspan=2, sticky="we", pady=5)
        proxy_combo.bind("<<ComboboxSelected>>", lambda e: self._on_setting_changed())
        proxy_combo.bind("<FocusOut>", lambda e: self._on_setting_changed())

        # ── 卡片 2：声音
        sound = self._card(page, "声音")
        self._row_label(sound, 0, "教练音色")
        self.voice_var = tk.StringVar()
        self.voice_combo = ttk.Combobox(sound, textvariable=self.voice_var, state="readonly")
        self.voice_combo.grid(row=0, column=1, sticky="we", pady=5)
        self.voice_combo.bind("<<ComboboxSelected>>", lambda e: self._on_setting_changed())
        self.preview_btn = ttk.Button(sound, text="试听", width=6, command=self._preview_voice)
        self.preview_btn.grid(row=0, column=2, sticky="e", padx=(8, 0), pady=5)
        self._refresh_provider_widgets()

        self._row_label(sound, 1, "麦克风")
        self.input_var = tk.StringVar(value=self.config["input_device"])
        self.input_combo = ttk.Combobox(sound, textvariable=self.input_var, state="readonly",
                                        values=["自动"] + vc.list_input_devices())
        self.input_combo.grid(row=1, column=1, sticky="we", pady=5)
        self.input_combo.bind("<<ComboboxSelected>>", lambda e: self._on_setting_changed())
        self.test_mic_btn = ttk.Button(sound, text="测麦", width=6, command=self._test_mic)
        self.test_mic_btn.grid(row=1, column=2, sticky="e", padx=(8, 0), pady=5)

        self._row_label(sound, 2, "声音输出")
        self.output_var = tk.StringVar(value=self.config["output_device"])
        self.output_combo = ttk.Combobox(sound, textvariable=self.output_var, state="readonly",
                                         values=["系统默认"] + vc.list_output_devices())
        self.output_combo.grid(row=2, column=1, columnspan=2, sticky="we", pady=5)
        self.output_combo.bind("<<ComboboxSelected>>", lambda e: self._on_setting_changed())

        self._row_label(sound, 3, "音量")
        self.gain_var = tk.DoubleVar(value=float(self.config["gain"]))
        ttk.Scale(sound, from_=1.0, to=4.0, variable=self.gain_var,
                  command=lambda v: self._on_gain_changed()).grid(
            row=3, column=1, sticky="we", pady=5)
        self.gain_label = tk.Label(sound, text=f"x{self.gain_var.get():.1f}", bg=C["card"],
                                   fg=C["sub"], font=(FONT, 10), width=5, anchor="e")
        self.gain_label.grid(row=3, column=2, sticky="e", padx=(8, 0), pady=5)

        # ── 卡片 3：操作
        ops = self._card(page, "操作", "随时可切换教练主动程度")
        self._row_label(ops, 0, "说话热键")
        hk = ttk.Frame(ops, style="Card.TFrame")
        hk.grid(row=0, column=1, columnspan=2, sticky="we", pady=5)
        self.hotkey_label = tk.Label(hk, text=self.config["hotkey_name"], bg=C["blue_soft"],
                                     fg=C["blue"], font=(FONT, 10, "bold"), padx=14, pady=2,
                                     highlightthickness=1, highlightbackground="#c7d4e8")
        self.hotkey_label.pack(side="left")
        self.hotkey_btn = ttk.Button(hk, text="修改", width=6, command=self._capture_hotkey)
        self.hotkey_btn.pack(side="left", padx=(8, 0))

        self._row_label(ops, 1, "教练档位")
        mode_bar = tk.Frame(ops, bg=C["card"])
        mode_bar.grid(row=1, column=1, columnspan=2, sticky="we", pady=(5, 2))
        self.coach_mode_var = tk.StringVar(
            value=vc.normalize_coach_mode(
                self.config.get("coach_mode"), self.config.get("proactive", True)
            )
        )
        self._mode_btns: dict[str, tk.Button] = {}
        for idx, m_key in enumerate(vc.COACH_MODES):
            mode_bar.columnconfigure(idx, weight=1)
            btn = tk.Button(
                mode_bar,
                text=vc.COACH_MODE_LABELS[m_key],
                command=lambda m=m_key: self._on_coach_mode_selected(m),
                relief="flat",
                bd=0,
                font=(FONT, 9, "bold"),
                padx=8,
                pady=5,
                cursor="hand2",
                highlightthickness=1,
            )
            btn.grid(row=0, column=idx, sticky="we", padx=(0 if idx == 0 else 6, 0))
            self._mode_btns[m_key] = btn

        self.mode_hint_label = tk.Label(
            ops,
            text="",
            bg=C["card"],
            fg=C["muted"],
            font=(FONT, 9),
            anchor="w",
            justify="left",
        )
        self.mode_hint_label.grid(row=2, column=1, columnspan=2, sticky="we", pady=(2, 2))
        self._paint_mode_buttons()

        # 主按钮：拉片笔记主色蓝，通栏
        self.start_btn = tk.Button(page, text="▶  启动教练", command=self._toggle_engine,
                                   bg=C["blue"], fg="#ffffff", activebackground=C["blue_dark"],
                                   activeforeground="#ffffff", relief="flat", bd=0,
                                   font=(FONT, 11, "bold"), cursor="hand2", pady=8)
        self.start_btn.pack(fill="x", pady=(2, 10))
        self.start_btn.bind("<Enter>", lambda e: self.start_btn.config(
            bg=C["blue_dark"] if self.engine is None else "#b91c1c"))
        self.start_btn.bind("<Leave>", lambda e: self._paint_start_btn())

        # ── 卡片 4：对话字幕（撑满剩余高度）
        log_outer = tk.Frame(page, bg=C["card"], highlightthickness=1,
                             highlightbackground=C["line"])
        log_outer.pack(fill="both", expand=True)
        head = tk.Frame(log_outer, bg=C["card"])
        head.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(head, text="对话字幕", bg=C["card"], fg=C["ink"],
                 font=(FONT, 10, "bold")).pack(side="left")
        for txt, fg, bg, line in (("你", C["blue"], C["blue_soft"], "#c7d4e8"),
                                  ("教练", C["green"], C["green_soft"], C["green_line"])):
            tk.Label(head, text=txt, fg=fg, bg=bg, font=(FONT, 8, "bold"), padx=6,
                     highlightthickness=1, highlightbackground=line).pack(side="left", padx=(8, 0))
        self._link(head, "清空", self._clear_log).pack(side="right")
        tk.Frame(log_outer, bg=C["line"], height=1).pack(fill="x")
        body = tk.Frame(log_outer, bg=C["card"])
        body.pack(fill="both", expand=True)
        self.log_text = tk.Text(body, height=8, state="disabled", wrap="word",
                                font=(FONT, 10), relief="flat", bd=0, bg=C["card"],
                                fg=C["ink"], padx=14, pady=10, spacing1=2, spacing3=4,
                                highlightthickness=0, cursor="arrow")
        sb = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        # 字幕配色：你=蓝、教练=深绿、提示=琥珀、错误=红、系统=灰
        self.log_text.tag_configure("you", foreground=C["blue"])
        self.log_text.tag_configure("coach", foreground=C["green"], font=(FONT, 10, "bold"))
        self.log_text.tag_configure("warn", foreground=C["amber"])
        self.log_text.tag_configure("err", foreground=C["red"])
        self.log_text.tag_configure("sys", foreground=C["muted"], font=(FONT, 9))

        self._set_status("idle")

    # ---------- 视觉状态 ----------

    def _paint_start_btn(self) -> None:
        if self.engine is None:
            self.start_btn.config(text="▶  启动教练", bg=C["blue"], activebackground=C["blue_dark"])
        else:
            self.start_btn.config(text="■  停止教练", bg=C["red"], activebackground="#b91c1c")

    def _paint_mode_buttons(self) -> None:
        cur = self.coach_mode_var.get()
        for m_key, btn in self._mode_btns.items():
            if m_key == cur:
                btn.config(
                    bg=C["blue"],
                    fg="#ffffff",
                    activebackground=C["blue_dark"],
                    activeforeground="#ffffff",
                    highlightbackground=C["blue"],
                )
            else:
                btn.config(
                    bg=C["soft"],
                    fg=C["sub"],
                    activebackground=C["blue_soft"],
                    activeforeground=C["blue"],
                    highlightbackground=C["field_line"],
                )
        self.mode_hint_label.config(text=vc.COACH_MODE_HINTS.get(cur, ""))

    def _set_status(self, state: str) -> None:
        hk = self.config.get("hotkey_name", "")
        mode_short = vc.COACH_MODE_SHORT.get(self.config.get("coach_mode", "balanced"), "")
        styles = {
            "idle": ("● 未启动", C["muted"], C["soft"], C["line"],
                     f"填好凭据后点「启动教练」｜当前：{mode_short}"),
            "running": ("● 运行中", C["green"], C["green_soft"], C["green_line"],
                        f"按住 {hk} 说话｜当前：{mode_short}"),
            "stopped": ("● 已停止", C["muted"], C["soft"], C["line"], "教练已停止"),
        }
        text, fg, bg, line, foot = styles[state]
        self.status_label.config(text=text, fg=fg, bg=bg, highlightbackground=line)
        self.footer_label.config(text=foot)
        self._paint_start_btn()

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    @staticmethod
    def _log_tag(line: str) -> str:
        if line.startswith("你:"):
            return "you"
        if line.startswith("教练:"):
            return "coach"
        if line.startswith(("[错误]", "[引擎崩溃]")) or "失败" in line:
            return "err"
        if line.startswith("⚠"):
            return "warn"
        if line.startswith(("[", "（", "…", "●", "  -", "━")):
            return "sys"
        return ""

    # ---------- 供应商 ----------

    def _current_provider(self) -> str:
        return self._provider_map.get(self.provider_var.get(), "qwen")

    def _voice_pairs(self) -> list:
        p = self._current_provider()
        if p == "doubao":
            return self._doubao_voices
        if p == "qwen":
            return self._qwen_voices
        return vc.VOICES

    @staticmethod
    def _voice_key(provider: str) -> str:
        return {"doubao": "doubao_voice", "qwen": "qwen_voice"}.get(provider, "voice")

    def _refresh_provider_widgets(self) -> None:
        provider = self._current_provider()
        if provider == "doubao":
            self.cred_label.config(text="豆包凭据")
            self.doubao_cred.lift()
            self.preview_btn.config(state="disabled")  # 豆包音色暂不支持试听
        elif provider == "qwen":
            self.cred_label.config(text="千问凭据")
            self.qwen_cred.lift()
            self.preview_btn.config(state="disabled")
        else:
            self.cred_label.config(text="OpenAI Key")
            self.openai_cred.lift()
            self.preview_btn.config(state="normal")
        pairs = self._voice_pairs()
        labels = [label for _, label in pairs]
        self.voice_combo.config(values=labels)
        saved = self.config.get(self._voice_key(provider))
        current = next((label for name, label in pairs if name == saved), labels[0])
        self.voice_var.set(current)

    def _engine_signature(self) -> tuple:
        p = self.config.get("provider", "openai")
        return (
            p,
            self.config.get(self._voice_key(p)),
            self.config.get("input_device"),
            self.config.get("output_device"),
            self.config.get("hotkey_scan"),
            self.config.get("proxy") if p == "openai" else "",
            self.key_var.get().strip() if p == "openai" else "",
            self.config.get("qwen_api_key") if p == "qwen" else "",
            self.config.get("qwen_workspace") if p == "qwen" else "",
            self.config.get("doubao_app_id") if p == "doubao" else "",
            self.config.get("doubao_access_key") if p == "doubao" else "",
        )

    def _schedule_restart(self, reason: str) -> None:
        if self.engine is None and self._restart_job is None:
            return
        if self._restart_job is not None:
            try:
                self.root.after_cancel(self._restart_job)
            except Exception:
                pass
            self._restart_job = None
        self.log(reason)
        old_thread = self.engine_thread
        self._stop_engine()

        def _wait_and_start(tries: int = 0) -> None:
            self._restart_job = None
            if old_thread is not None and old_thread.is_alive() and tries < 10:
                self._restart_job = self.root.after(150, lambda: _wait_and_start(tries + 1))
                return
            self._start_engine()

        self._restart_job = self.root.after(250, _wait_and_start)

    def _on_provider_changed(self) -> None:
        self.config["provider"] = self._current_provider()
        self._refresh_provider_widgets()
        self._collect_config()
        if self.engine is not None and self._engine_signature() != self._active_signature:
            self._schedule_restart("供应商已切换，正在重启教练…")

    def _open_apply(self, url: str, guide: str) -> None:
        webbrowser.open(url)
        self.log(guide)

    # ---------- 日志 ----------

    def log(self, message: str) -> None:
        text = str(message)
        vc.append_runtime_log(text)
        self.log_queue.put(text)

    def _pump_logs(self) -> None:
        try:
            while True:
                line = self.log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", line + "\n", self._log_tag(line))
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(120, self._pump_logs)

    # ---------- 设置 ----------

    def _collect_config(self) -> None:
        provider = self._current_provider()
        self.config["provider"] = provider
        voice_name = {label: name for name, label in self._voice_pairs()}.get(self.voice_var.get())
        if voice_name:
            self.config[self._voice_key(provider)] = voice_name
        self.config["doubao_app_id"] = self.doubao_appid_var.get().strip()
        self.config["doubao_access_key"] = self.doubao_token_var.get().strip()
        self.config["qwen_api_key"] = self.qwen_key_var.get().strip()
        self.config["qwen_workspace"] = self.qwen_ws_var.get().strip()
        self.config["style"] = "复杂"
        self.config["gain"] = round(self.gain_var.get(), 1)
        self.config["input_device"] = self.input_var.get()
        self.config["output_device"] = self.output_var.get()
        mode = vc.normalize_coach_mode(self.coach_mode_var.get())
        self.config["coach_mode"] = mode
        self.config["proactive"] = mode != "passive"
        proxy_text = self.proxy_var.get().strip()
        self.config["proxy"] = {"自动检测": "auto", "直连（不用代理）": ""}.get(proxy_text, proxy_text)
        vc.save_config(self.config)

    def _save_key(self) -> None:
        key = self.key_var.get().strip()
        if key:
            vc.save_api_key(key)
            self.log("API key 已保存。")

    def _on_setting_changed(self) -> None:
        self._collect_config()
        if self.engine is not None and self._engine_signature() != self._active_signature:
            self._schedule_restart("设置已修改，正在重启教练…")

    def _on_coach_mode_selected(self, mode: str) -> None:
        norm = vc.normalize_coach_mode(mode)
        self.coach_mode_var.set(norm)
        self.config["coach_mode"] = norm
        self.config["proactive"] = norm != "passive"
        vc.save_config(self.config)
        self._paint_mode_buttons()
        if self.engine is not None:
            self.engine.set_coach_mode(norm)  # 即时生效，无需重连
            self._set_status("running")
        else:
            self._set_status("idle")
        self.log(f"教练档位已切换为：【{vc.COACH_MODE_LABELS[norm]}】— {vc.COACH_MODE_HINTS[norm]}")

    def _on_gain_changed(self) -> None:
        self.gain_label.config(text=f"x{self.gain_var.get():.1f}")
        self.config["gain"] = round(self.gain_var.get(), 1)
        vc.save_config(self.config)
        if self.engine is not None and self.engine.player is not None:
            self.engine.player.gain = self.config["gain"]  # 音量即时生效，无需重启

    # ---------- 热键捕获 ----------

    def _capture_hotkey(self) -> None:
        self.hotkey_btn.config(state="disabled")
        self.hotkey_label.config(text="请按下新键…")

        def worker() -> None:
            event = keyboard.read_event(suppress=False)
            while event.event_type != "down":
                event = keyboard.read_event(suppress=False)
            scan, name = event.scan_code, event.name or f"键{event.scan_code}"
            self.root.after(0, lambda: self._apply_hotkey(scan, name))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_hotkey(self, scan: int, name: str) -> None:
        self.config["hotkey_scan"] = scan
        self.config["hotkey_name"] = name
        vc.save_config(self.config)
        self.hotkey_label.config(text=name)
        if self.engine is not None:
            mode_short = vc.COACH_MODE_SHORT.get(self.config.get("coach_mode", "balanced"), "")
            self.footer_label.config(text=f"按住 {name} 说话｜当前：{mode_short}")
        self.hotkey_btn.config(state="normal")
        self.log(f"热键已设为: {name}")
        if self.engine is not None and self._engine_signature() != self._active_signature:
            self._schedule_restart("热键已更新，正在重启教练…")

    # ---------- 测麦与试听 ----------

    def _test_mic(self) -> None:
        self.test_mic_btn.config(state="disabled")
        sel = self.input_var.get()
        self.log("● 正在测麦（请对着麦克风说句话，持续 1.8 秒，零 Token 本地回放）…")

        def worker() -> None:
            try:
                rate = 24000
                frames = int(1.8 * rate)
                if sel != "自动":
                    idx = vc.device_index_by_name(sel, "input")
                    targets = [(idx, sel)]
                else:
                    cands = vc.list_physical_input_candidates()[:4]
                    targets = cands if cands else [(None, "系统默认")]

                results: list[tuple[int, str, bytes]] = []
                streams = []
                bufs: dict[int, list[bytes]] = {}
                for t_i, (dev_idx, dev_name) in enumerate(targets):
                    bufs[t_i] = []
                    try:
                        st = sd.RawInputStream(
                            samplerate=rate,
                            channels=1,
                            dtype="int16",
                            blocksize=1200,
                            device=dev_idx,
                            callback=lambda indata, f, ti, s, k=t_i: bufs[k].append(bytes(indata)),
                        )
                        st.start()
                        streams.append((t_i, dev_name, st))
                    except Exception as exc:
                        self.log(f"  - {dev_name}: 打开失败 ({exc})")
                import time
                time.sleep(1.8)
                for t_i, dev_name, st in streams:
                    try:
                        st.stop()
                        st.close()
                    except Exception:
                        pass
                    raw = b"".join(bufs.get(t_i) or [])
                    pk, _ = vc._chunk_peak_and_mean(raw)
                    results.append((pk, dev_name, raw))

                if not results:
                    self.log("⚠ 未找到可用麦克风设备。")
                    return
                summary = " ｜ ".join(f"{nm}: 峰值 {pk}" for pk, nm, _ in results)
                self.log(f"[测麦结果] {summary}")
                best_pk, best_nm, best_raw = max(results, key=lambda x: x[0])
                if best_pk <= vc.DEAD_MIC_PEAK:
                    self.log("⚠ 所有麦克风都是静音（峰值 ≤18），请检查耳机侧面的麦克风物理静音开关！")
                    return
                self.log(f"✔ 识别到有声麦：{best_nm}（正在为你回放刚才的录音…）")
                boost = min(8.0, 6000.0 / max(best_pk, 1)) if best_pk < 3000 else 1.0
                play_bytes = vc.scale_pcm16(best_raw, boost * float(self.gain_var.get()) * 0.5)
                out_dev = None
                if self.output_var.get() != "系统默认":
                    out_dev = vc.device_index_by_name(self.output_var.get(), "output")
                out_st = sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", device=out_dev)
                out_st.start()
                out_st.write(play_bytes)
                out_st.close()
            except Exception as exc:
                self.log(f"测麦失败: {exc}")
            finally:
                self.root.after(0, lambda: self.test_mic_btn.config(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _preview_voice(self) -> None:
        key = self.key_var.get().strip()
        if not key:
            self.log("先填入 OpenAI key 再试听。")
            return
        voice = {label: name for name, label in vc.VOICES}.get(self.voice_var.get(), self.config["voice"])
        self.preview_btn.config(state="disabled")
        self.log(f"试听 {voice} …")

        def worker() -> None:
            try:
                req = urllib.request.Request(
                    "https://api.openai.com/v1/audio/speech",
                    data=json.dumps({
                        "model": "gpt-4o-mini-tts",
                        "voice": voice,
                        "input": PREVIEW_TEXT,
                        "response_format": "pcm",
                    }).encode(),
                    headers={"Authorization": f"Bearer {key}",
                             "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    audio = resp.read()
                device = None
                if self.output_var.get() != "系统默认":
                    device = vc.device_index_by_name(self.output_var.get(), "output")
                stream = sd.RawOutputStream(samplerate=24000, channels=1,
                                            dtype="int16", device=device)
                stream.start()
                stream.write(audio)
                stream.close()
            except Exception as exc:
                self.log(f"试听失败: {exc}")
            finally:
                self.root.after(0, lambda: self.preview_btn.config(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    # ---------- 引擎 ----------

    def _toggle_engine(self) -> None:
        if self.engine is None:
            self._start_engine()
        else:
            self._stop_engine()

    def _start_engine(self) -> None:
        self._collect_config()
        provider = self._current_provider()

        input_dev = None
        if self.config["input_device"] != "自动":
            input_dev = vc.device_index_by_name(self.config["input_device"], "input")
        output_dev = None
        if self.config["output_device"] != "系统默认":
            output_dev = vc.device_index_by_name(self.config["output_device"], "output")
        common = dict(
            style=self.config["style"],
            gain=float(self.config["gain"]),
            ptt_scan=int(self.config["hotkey_scan"]),
            input_device=input_dev,
            output_device=output_dev,
            coach_mode=self.config["coach_mode"],
            proactive=bool(self.config.get("proactive", True)),
            log=self.log,
        )

        if provider == "qwen":
            key = self.config.get("qwen_api_key", "")
            if not key:
                self.log("请先填入千问 API Key（阿里云百炼控制台 → API Key）。")
                return
            from qwen_coach import QwenCoach
            self.engine = QwenCoach(
                key, workspace=self.config.get("qwen_workspace", ""),
                voice=self.config.get("qwen_voice", "Tina"), **common)
        elif provider == "doubao":
            app_id = self.config["doubao_app_id"]
            token = self.config["doubao_access_key"]
            if not app_id or not token:
                self.log("请先填入豆包 App ID 和 Access Token（火山引擎语音技术控制台获取）。")
                return
            from doubao_coach import DoubaoCoach
            self.engine = DoubaoCoach(
                app_id, token, voice=self.config["doubao_voice"], **common)
        else:
            key = self.key_var.get().strip()
            if not key:
                self.log("请先填入 OpenAI key。")
                return
            vc.save_api_key(key)
            self.engine = vc.VoiceCoach(
                key,
                voice=self.config["voice"],
                proxy=self.config.get("proxy", "auto"),
                **common,
            )
        engine = self.engine

        def _run_engine() -> None:
            try:
                asyncio.run(engine.run())
            except Exception as exc:  # 引擎意外崩溃时在面板可见，不再静默死掉
                self.log(f"[引擎崩溃] {exc}")

        self.engine_thread = threading.Thread(target=_run_engine, daemon=True)
        self.engine_thread.start()
        self._active_signature = self._engine_signature()
        self._set_status("running")

    def _stop_engine(self) -> None:
        if self.engine is not None:
            self.engine.stop()
            self.engine = None
        self._active_signature = None
        self._set_status("stopped")

    def run(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.mainloop()

    def _on_close(self) -> None:
        self._stop_engine()
        self.root.destroy()


if __name__ == "__main__":
    App().run()
