"""Desktop GUI mode — system tray icon + customtkinter configuration panel."""

from __future__ import annotations

import base64
import io
import json
import threading
import sys
from typing import Any

import customtkinter as ctk

from .autostart import is_autostart_enabled, enable_autostart, disable_autostart
from .config_file import load_config, save_config
from .icon import load_icon

ctk.set_appearance_mode("system")
ctk.set_default_color_theme("blue")

_FONT_TITLE = ("Segoe UI", 14, "bold")
_FONT_LABEL = ("Segoe UI", 12)
_FONT_ENTRY = ("Segoe UI", 12)
_FONT_CODE = ("Consolas", 12)
_FONT_STATUS = ("Segoe UI", 11)
_FONT_SECTION = ("Segoe UI", 13, "bold")

# Server state
_server_thread: threading.Thread | None = None
_server_instance = None


def _start_server(config_dict: dict) -> None:
    global _server_thread, _server_instance
    _stop_server()

    import tool_bridge as tb

    config = tb.AppConfig(
        host=config_dict.get("host", "0.0.0.0"),
        port=int(config_dict.get("port", 8080)),
        upstream_base_url=config_dict.get("upstream_base_url", "http://127.0.0.1:3000").rstrip("/"),
        upstream_timeout_seconds=int(config_dict.get("upstream_timeout_seconds", 240)),
        upstream_auth_header=config_dict.get("upstream_auth_header") or None,
        upstream_extra_body=config_dict.get("upstream_extra_body", {}),
        model_map=config_dict.get("model_map", {}),
        allow_unmapped_model_passthrough=config_dict.get("allow_unmapped_model_passthrough", True),
        native_tool_models=set(config_dict.get("native_tool_models", [])),
        public_model_ids=config_dict.get("public_model_ids", []),
        tool_prompt_preamble=config_dict.get("tool_prompt_preamble", "You are behind a compatibility bridge for structured tool calling."),
        trigger_signal=config_dict.get("trigger_signal") or tb._generate_trigger_signal(),
        fc_error_retry=config_dict.get("fc_error_retry", True),
        fc_error_retry_max_attempts=int(config_dict.get("fc_error_retry_max_attempts", 3)),
        max_concurrent_requests=int(config_dict.get("max_concurrent_requests", 64)),
    )

    _server_instance = tb.create_server(config)
    _server_thread = threading.Thread(target=_server_instance.serve_forever, daemon=True)
    _server_thread.start()


def _stop_server() -> None:
    global _server_thread, _server_instance
    if _server_instance is not None:
        _server_instance.shutdown()
        _server_instance.server_close()
        _server_instance = None
    _server_thread = None


def _is_running() -> bool:
    return _server_instance is not None


def _get_port() -> int | None:
    if _server_instance is not None:
        return _server_instance.bridge_config.port
    return None


class TrayApp:
    def __init__(self, config_dict: dict):
        self.config = config_dict
        self._root: ctk.CTk | None = None
        self._icon: Any = None

    def run(self) -> None:
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem(lambda _: "运行中" if _is_running() else "已停止", None, enabled=False),
            pystray.MenuItem("启动服务", self._on_start, visible=lambda _: not _is_running()),
            pystray.MenuItem("停止服务", self._on_stop, visible=lambda _: _is_running()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("设置...", self._on_config),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._on_quit),
        )

        self._icon = pystray.Icon("newapi-tool-bridge", load_icon(), "NewApi Tool Bridge", menu)
        self._start_server()
        self._icon.run_detached()

        self._root = ctk.CTk()
        self._root.withdraw()
        self._root.protocol("WM_DELETE_WINDOW", self._on_quit)
        try:
            self._root.mainloop()
        finally:
            self._cleanup()

    def _start_server(self) -> None:
        try:
            _start_server(self.config)
        except Exception as exc:
            self._notify_error(f"启动失败：{exc}")

    def _on_start(self, icon, item):
        self._start_server()
        self._refresh_menu()

    def _on_stop(self, icon, item):
        _stop_server()
        self._refresh_menu()

    def _on_config(self, icon, item):
        if self._root is not None:
            self._root.after(0, self._show_config)

    def _on_quit(self, icon=None, item=None):
        if self._root is not None:
            self._root.after(0, self._do_quit)

    def _do_quit(self) -> None:
        self._cleanup()
        if self._root is not None:
            self._root.destroy()

    def _cleanup(self) -> None:
        _stop_server()
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass

    def _refresh_menu(self) -> None:
        if self._icon is not None:
            try:
                self._icon.update_menu()
            except Exception:
                pass

    def _notify_error(self, msg: str) -> None:
        if self._root is not None:
            self._root.after(0, lambda: self._show_error(msg))

    def _show_error(self, msg: str) -> None:
        from tkinter import messagebox
        messagebox.showerror("NewApi Tool Bridge", msg)

    def _show_config(self) -> None:
        if self._root is None:
            return
        for w in self._root.winfo_children():
            if isinstance(w, ConfigWindow):
                w.lift()
                return
        win = ConfigWindow(self._root, self.config, self._on_config_saved)
        win.show()

    def _on_config_saved(self, new_config: dict) -> None:
        _stop_server()
        self.config = new_config
        self._start_server()
        self._refresh_menu()


def _section(parent, title):
    header = ctk.CTkLabel(parent, text=title, font=_FONT_SECTION, anchor="w")
    header.pack(fill="x", padx=4, pady=(12, 4))
    frame = ctk.CTkFrame(parent, corner_radius=10)
    frame.pack(fill="x", padx=4, pady=(0, 4))
    return frame


def _form_row(parent, label_text, widget):
    row = ctk.CTkFrame(parent, fg_color="transparent")
    row.pack(fill="x", padx=12, pady=4)
    label = ctk.CTkLabel(row, text=label_text, font=_FONT_LABEL, width=100, anchor="e")
    label.pack(side="left", padx=(0, 8))
    widget.pack(side="left", fill="x", expand=True)


class ConfigWindow(ctk.CTkToplevel):
    def __init__(self, parent, config, on_save):
        super().__init__(parent)
        self._on_save = on_save
        self.title("NewApi Tool Bridge 设置")
        self.geometry("560x620")
        self.resizable(False, False)
        self.grab_set()
        self.transient(parent)

        try:
            img = load_icon()
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            from tkinter import PhotoImage
            self._photo = PhotoImage(data=base64.b64encode(buf.getvalue()))
            self.iconphoto(True, self._photo)
        except Exception:
            pass

        self._config = config
        self._build_ui()
        self._load_from_config(config)

    def show(self) -> None:
        self.update_idletasks()
        x = (self.winfo_screenwidth() - 560) // 2
        y = (self.winfo_screenheight() - 620) // 2
        self.geometry(f"+{x}+{y}")

    def _build_ui(self) -> None:
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(main, text="NewApi Tool Bridge 设置", font=_FONT_TITLE, anchor="w").pack(fill="x", pady=(0, 12))

        # Connection
        conn = _section(main, "连接配置")
        self._upstream_url = ctk.CTkEntry(conn, placeholder_text="http://127.0.0.1:3000", font=_FONT_ENTRY)
        _form_row(conn, "上游地址:", self._upstream_url)

        row = ctk.CTkFrame(conn, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=4)
        ctk.CTkLabel(row, text="监听端口:", font=_FONT_LABEL, width=100, anchor="e").pack(side="left", padx=(0, 8))
        self._port = ctk.CTkEntry(row, width=100, placeholder_text="8080", font=_FONT_ENTRY)
        self._port.pack(side="left", padx=(0, 24))
        ctk.CTkLabel(row, text="超时(秒):", font=_FONT_LABEL, width=80, anchor="e").pack(side="left", padx=(0, 8))
        self._timeout = ctk.CTkEntry(row, width=100, placeholder_text="240", font=_FONT_ENTRY)
        self._timeout.pack(side="left")

        self._auth = ctk.CTkEntry(conn, placeholder_text="Bearer sk-...", font=_FONT_ENTRY, show="•")
        _form_row(conn, "认证头:", self._auth)

        # Model config
        model = _section(main, "模型配置")
        ctk.CTkLabel(model, text="模型映射 (JSON):", font=_FONT_LABEL, anchor="w").pack(fill="x", padx=12, pady=(8, 2))
        self._model_map = ctk.CTkTextbox(model, height=60, font=_FONT_CODE, corner_radius=8)
        self._model_map.pack(fill="x", padx=12, pady=(0, 8))

        ctk.CTkLabel(model, text="原生工具模型 (JSON):", font=_FONT_LABEL, anchor="w").pack(fill="x", padx=12, pady=(4, 2))
        self._native_models = ctk.CTkTextbox(model, height=40, font=_FONT_CODE, corner_radius=8)
        self._native_models.pack(fill="x", padx=12, pady=(0, 8))

        # Options
        opt = _section(main, "选项")
        self._autostart = ctk.CTkCheckBox(opt, text="开机自动启动", font=_FONT_LABEL)
        self._autostart.pack(fill="x", padx=12, pady=6)
        self._retry = ctk.CTkCheckBox(opt, text="解析失败时重试", font=_FONT_LABEL)
        self._retry.pack(fill="x", padx=12, pady=(0, 8))

        # Buttons
        btn = ctk.CTkFrame(main, fg_color="transparent")
        btn.pack(fill="x", pady=(16, 8))
        ctk.CTkButton(btn, text="保存并重启", command=self._on_save_click, font=_FONT_LABEL, height=38,
                       fg_color="#3B82F6", hover_color="#2563EB").pack(side="left", expand=True, padx=(0, 8))
        ctk.CTkButton(btn, text="取消", command=self.destroy, font=_FONT_LABEL, height=38,
                       fg_color="gray60", hover_color="gray50").pack(side="left", expand=True, padx=(8, 0))

        # Status
        self._status = ctk.CTkLabel(main, text="加载中...", font=_FONT_STATUS, anchor="w")
        self._status.pack(fill="x", pady=(8, 0))

    def _load_from_config(self, c: dict) -> None:
        self._upstream_url.insert(0, c.get("upstream_base_url", "http://127.0.0.1:3000"))
        self._port.insert(0, str(c.get("port", 8080)))
        auth = c.get("upstream_auth_header") or ""
        if auth:
            self._auth.insert(0, auth)
        self._timeout.insert(0, str(c.get("upstream_timeout_seconds", 240)))
        mm = c.get("model_map", {})
        self._model_map.insert("1.0", json.dumps(mm, indent=2, ensure_ascii=False) if mm else "{}")
        nm = c.get("native_tool_models", [])
        self._native_models.insert("1.0", json.dumps(sorted(nm), ensure_ascii=False) if nm else "[]")
        if is_autostart_enabled():
            self._autostart.select()
        if c.get("fc_error_retry", True):
            self._retry.select()
        self._update_status()

    def _update_status(self) -> None:
        if _is_running():
            port = _get_port()
            self._status.configure(text=f"● 运行中 (端口 {port})", text_color="#22C55E")
        else:
            self._status.configure(text="● 已停止", text_color="#EF4444")

    def _on_save_click(self) -> None:
        try:
            port = int(self._port.get())
        except ValueError:
            from tkinter import messagebox
            messagebox.showerror("错误", "端口必须是整数", parent=self)
            return

        try:
            timeout = int(self._timeout.get())
        except ValueError:
            from tkinter import messagebox
            messagebox.showerror("错误", "超时必须是整数", parent=self)
            return

        mm_text = self._model_map.get("1.0", "end").strip() or "{}"
        try:
            model_map = json.loads(mm_text)
            if not isinstance(model_map, dict):
                raise ValueError("必须是 JSON 对象")
        except (json.JSONDecodeError, ValueError) as exc:
            from tkinter import messagebox
            messagebox.showerror("错误", f"模型映射 JSON 无效：{exc}", parent=self)
            return

        nm_text = self._native_models.get("1.0", "end").strip() or "[]"
        try:
            native_models = json.loads(nm_text)
            if not isinstance(native_models, list):
                raise ValueError("必须是 JSON 数组")
        except (json.JSONDecodeError, ValueError) as exc:
            from tkinter import messagebox
            messagebox.showerror("错误", f"原生工具模型 JSON 无效：{exc}", parent=self)
            return

        new_config = {
            "host": "0.0.0.0",
            "port": port,
            "upstream_base_url": self._upstream_url.get().strip().rstrip("/"),
            "upstream_timeout_seconds": timeout,
            "upstream_auth_header": self._auth.get().strip() or None,
            "upstream_extra_body": {},
            "model_map": model_map,
            "allow_unmapped_model_passthrough": True,
            "native_tool_models": native_models,
            "public_model_ids": self._config.get("public_model_ids", []),
            "tool_prompt_preamble": self._config.get("tool_prompt_preamble", ""),
            "trigger_signal": self._config.get("trigger_signal", ""),
            "fc_error_retry": bool(self._retry.get()),
            "fc_error_retry_max_attempts": self._config.get("fc_error_retry_max_attempts", 3),
            "max_concurrent_requests": self._config.get("max_concurrent_requests", 64),
        }

        save_config(new_config)
        if self._autostart.get():
            enable_autostart()
        else:
            disable_autostart()

        self._update_status()
        self._on_save(new_config)
        self.destroy()
