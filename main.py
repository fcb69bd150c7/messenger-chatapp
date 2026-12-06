import json
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from config import DEFAULT_SETTINGS, DEFAULT_TCP_PORT, HEARTBEAT_INTERVAL
from net_utils import (
    discover_servers,
    now_str,
    send_history_smtp,
    send_json,
    upload_file_ftp,
)
from server import ChatServer


class SettingsDialog(tk.Toplevel):
    def __init__(self, parent: tk.Tk, settings: dict) -> None:
        super().__init__(parent)
        self.title("Настройки HTTP / FTP / SMTP")
        self.resizable(False, False)
        self.settings = settings
        self.vars: dict[str, tk.Variable] = {}

        fields = [
            ("HTTP Bot URL:", "bot_url", str),
            ("FTP хост:", "ftp_host", str),
            ("FTP порт:", "ftp_port", int),
            ("FTP логин:", "ftp_user", str),
            ("FTP пароль:", "ftp_pass", str),
            ("FTP папка:", "ftp_dir", str),
            ("SMTP хост:", "smtp_host", str),
            ("SMTP порт:", "smtp_port", int),
            ("SMTP логин:", "smtp_user", str),
            ("SMTP пароль:", "smtp_pass", str),
            ("SMTP получатель:", "smtp_to", str),
        ]

        frame = ttk.Frame(self, padding=10)
        frame.pack(fill="both", expand=True)

        for row_idx, (label, key, kind) in enumerate(fields):
            ttk.Label(frame, text=label).grid(row=row_idx, column=0, sticky="w", pady=2)
            var: tk.Variable = tk.IntVar(value=int(settings[key])) if kind is int else tk.StringVar(value=str(settings[key]))
            self.vars[key] = var
            show = "*" if "pass" in key else ""
            ttk.Entry(frame, textvariable=var, width=36, show=show).grid(
                row=row_idx, column=1, sticky="ew", padx=(8, 0), pady=2
            )

        ssl_var = tk.BooleanVar(value=bool(settings["smtp_ssl"]))
        self.vars["smtp_ssl"] = ssl_var
        ttk.Checkbutton(frame, text="Использовать SMTP SSL", variable=ssl_var).grid(
            row=len(fields), column=1, sticky="w", pady=4
        )

        btns = ttk.Frame(frame)
        btns.grid(row=len(fields) + 1, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(btns, text="Сохранить", command=self._save).pack(side="left", padx=4)
        ttk.Button(btns, text="Отмена", command=self.destroy).pack(side="left", padx=4)

        self.transient(parent)
        self.grab_set()

    def _save(self) -> None:
        try:
            for key, var in self.vars.items():
                self.settings[key] = var.get()
        except tk.TclError:
            messagebox.showerror("Ошибка", "Порт должен быть целым числом.", parent=self)
            return
        self.destroy()


class MessengerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Чат")
        self.root.geometry("920x620")
        self.root.minsize(640, 480)

        self.settings = dict(DEFAULT_SETTINGS)
        self.ui_queue: queue.Queue = queue.Queue()
        self.discovered_servers: list[dict] = []

        self.server: ChatServer | None = None
        self.tcp_sock: socket.socket | None = None
        self.connected = False
        self.nick = ""
        self.host = "127.0.0.1"
        self.tcp_port = DEFAULT_TCP_PORT
        self.udp_port = DEFAULT_TCP_PORT + 1
        self.stop_threads = threading.Event()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self.process_queue)
        self.search_servers(silent=True)

    def _build_ui(self) -> None:
        sidebar = ttk.Frame(self.root, padding=8, width=265)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        ttk.Button(sidebar, text="Настройки (HTTP / FTP / SMTP)", command=self.open_settings).pack(
            side="bottom", fill="x", pady=(6, 0)
        )

        conn_frame = ttk.LabelFrame(sidebar, text="Подключение", padding=6)
        conn_frame.pack(side="top", fill="x", pady=(0, 6))
        conn_frame.columnconfigure(1, weight=1)

        ttk.Label(conn_frame, text="Ник:").grid(row=0, column=0, sticky="w", pady=2)
        self.nick_var = tk.StringVar(value="Student")
        ttk.Entry(conn_frame, textvariable=self.nick_var).grid(
            row=0, column=1, columnspan=3, sticky="ew", padx=(4, 0), pady=2
        )

        ttk.Label(conn_frame, text="IP:").grid(row=1, column=0, sticky="w", pady=2)
        self.ip_var = tk.StringVar(value="127.0.0.1")
        ttk.Entry(conn_frame, textvariable=self.ip_var, width=14).grid(
            row=1, column=1, sticky="ew", padx=(4, 6), pady=2
        )

        ttk.Label(conn_frame, text="Порт:").grid(row=1, column=2, sticky="w", pady=2)
        self.port_var = tk.StringVar(value=str(DEFAULT_TCP_PORT))
        ttk.Entry(conn_frame, textvariable=self.port_var, width=6).grid(
            row=1, column=3, sticky="ew", padx=(4, 0), pady=2
        )

        conn_btns = ttk.Frame(conn_frame)
        conn_btns.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(4, 2))
        conn_btns.columnconfigure(0, weight=1)
        conn_btns.columnconfigure(1, weight=1)

        self.btn_connect = ttk.Button(conn_btns, text="Подключиться", command=self.connect)
        self.btn_connect.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self.btn_disconnect = ttk.Button(
            conn_btns, text="Отключиться", command=self.disconnect, state="disabled"
        )
        self.btn_disconnect.grid(row=0, column=1, sticky="ew", padx=(3, 0))

        self.conn_status_lbl = ttk.Label(conn_frame, text="Отключено", foreground="red")
        self.conn_status_lbl.grid(row=3, column=0, columnspan=4, sticky="w", pady=(2, 0))

        mcast_frame = ttk.LabelFrame(sidebar, text="Поиск серверов (Multicast)", padding=6)
        mcast_frame.pack(side="top", fill="x", pady=(0, 6))
        mcast_frame.columnconfigure(0, weight=1)

        self.found_var = tk.StringVar()
        self.found_combo = ttk.Combobox(mcast_frame, textvariable=self.found_var, state="readonly")
        self.found_combo.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.found_combo.bind("<<ComboboxSelected>>", self._on_server_selected)

        self.btn_search = ttk.Button(mcast_frame, text="Найти", width=7, command=self.search_servers)
        self.btn_search.grid(row=0, column=1)

        srv_frame = ttk.LabelFrame(sidebar, text="Свой сервер", padding=6)
        srv_frame.pack(side="top", fill="x", pady=(0, 6))
        srv_frame.columnconfigure(1, weight=1)

        ttk.Label(srv_frame, text="Имя:").grid(row=0, column=0, sticky="w", pady=2)
        self.srv_name_var = tk.StringVar(value="Вайс")
        ttk.Entry(srv_frame, textvariable=self.srv_name_var, width=11).grid(
            row=0, column=1, sticky="ew", padx=(4, 6), pady=2
        )

        ttk.Label(srv_frame, text="Порт:").grid(row=0, column=2, sticky="w", pady=2)
        self.srv_port_var = tk.StringVar(value=str(DEFAULT_TCP_PORT))
        ttk.Entry(srv_frame, textvariable=self.srv_port_var, width=6).grid(
            row=0, column=3, sticky="ew", padx=(4, 0), pady=2
        )

        srv_btns = ttk.Frame(srv_frame)
        srv_btns.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(4, 2))
        srv_btns.columnconfigure(0, weight=1)
        srv_btns.columnconfigure(1, weight=1)

        self.btn_start_srv = ttk.Button(srv_btns, text="Создать чат", command=self.start_server)
        self.btn_start_srv.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self.btn_stop_srv = ttk.Button(
            srv_btns, text="Остановить", command=self.stop_server, state="disabled"
        )
        self.btn_stop_srv.grid(row=0, column=1, sticky="ew", padx=(3, 0))

        self.srv_status_lbl = ttk.Label(srv_frame, text="Сервер не запущен", foreground="gray")
        self.srv_status_lbl.grid(row=2, column=0, columnspan=4, sticky="w", pady=(2, 0))

        self.online_frame = ttk.LabelFrame(sidebar, text="Онлайн (0)", padding=4)
        self.online_frame.pack(side="top", fill="both", expand=True)

        self.online_list = tk.Listbox(self.online_frame, font=("Segoe UI", 10))
        self.online_list.pack(fill="both", expand=True)

        right = ttk.Frame(self.root, padding=(0, 8, 8, 8))
        right.pack(side="right", fill="both", expand=True)
        right.rowconfigure(0, weight=1)
        right.rowconfigure(1, weight=0)
        right.columnconfigure(0, weight=1)

        chat_frame = ttk.LabelFrame(right, text="Переписка", padding=4)
        chat_frame.grid(row=0, column=0, sticky="nsew", pady=(0, 6))

        self.chat_area = ScrolledText(chat_frame, state="disabled", wrap="word", font=("Consolas", 10))
        self.chat_area.pack(fill="both", expand=True)
        self.chat_area.tag_config("system", foreground="#555555")
        self.chat_area.tag_config("bot", foreground="#0B5394")
        self.chat_area.tag_config("file", foreground="#38761D")
        self.chat_area.tag_config("error", foreground="#B00020")

        composer = ttk.Frame(right)
        composer.grid(row=1, column=0, sticky="ew")
        composer.columnconfigure(0, weight=1)

        input_row = ttk.Frame(composer)
        input_row.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        input_row.columnconfigure(0, weight=1)

        self.msg_var = tk.StringVar()
        self.msg_entry = ttk.Entry(input_row, textvariable=self.msg_var)
        self.msg_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.msg_entry.bind("<Return>", lambda _event: self.send_message())

        ttk.Button(input_row, text="Отправить", command=self.send_message).grid(row=0, column=1)

        tools_row = ttk.Frame(composer)
        tools_row.grid(row=1, column=0, sticky="ew")
        for idx in range(4):
            tools_row.columnconfigure(idx, weight=1)

        ttk.Button(tools_row, text="Пинг (/ping)", command=self.run_ping).grid(
            row=0, column=0, sticky="ew", padx=(0, 3)
        )
        ttk.Button(tools_row, text="Бот (/bot)", command=self.run_bot).grid(
            row=0, column=1, sticky="ew", padx=3
        )
        ttk.Button(tools_row, text="Файл (/upload)", command=self.run_upload).grid(
            row=0, column=2, sticky="ew", padx=3
        )
        ttk.Button(tools_row, text="Почта (/save)", command=self.run_save).grid(
            row=0, column=3, sticky="ew", padx=(3, 0)
        )

    def append_chat(self, text: str, tag: str = "") -> None:
        self.chat_area.configure(state="normal")
        if tag:
            self.chat_area.insert("end", text + "\n", tag)
        else:
            self.chat_area.insert("end", text + "\n")
        self.chat_area.see("end")
        self.chat_area.configure(state="disabled")

    def start_server(self) -> None:
        if self.server is not None:
            return
        try:
            port = int(self.srv_port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror("Ошибка", "Укажите корректный порт (1-65535).")
            return

        name = self.srv_name_var.get().strip() or "Вайс"
        srv = ChatServer(tcp_port=port, server_name=name, bot_url=self.settings["bot_url"])
        try:
            srv.start()
        except OSError as err:
            messagebox.showerror("Ошибка сервера", f"Не удалось запустить сервер: {err}")
            return

        self.server = srv
        self.btn_start_srv.configure(state="disabled")
        self.btn_stop_srv.configure(state="normal")
        self.srv_status_lbl.configure(
            text=f"Запущен ({name}, TCP {port}, UDP {port + 1})", foreground="green"
        )
        self.ip_var.set("127.0.0.1")
        self.port_var.set(str(port))
        self.append_chat(f"[{now_str()}] Система: Сервер '{name}' запущен на порту {port}.", "system")

        if not self.connected:
            self.connect()

    def stop_server(self) -> None:
        if self.connected and self.ip_var.get().strip() in ("127.0.0.1", "localhost"):
            self.disconnect()
        if self.server is not None:
            self.server.stop()
            self.server = None
        self.btn_start_srv.configure(state="normal")
        self.btn_stop_srv.configure(state="disabled")
        self.srv_status_lbl.configure(text="Сервер не запущен", foreground="gray")
        self.append_chat(f"[{now_str()}] Система: Сервер остановлен.", "system")

    def search_servers(self, silent: bool = False) -> None:
        self.btn_search.configure(state="disabled")
        if not silent:
            self.append_chat(f"[{now_str()}] Система: Поиск серверов через Multicast...", "system")

        def worker() -> None:
            try:
                servers = discover_servers(timeout=2.5)
                self.ui_queue.put(("servers", servers, silent))
            except OSError as err:
                self.ui_queue.put(("search_error", str(err), silent))

        threading.Thread(target=worker, daemon=True).start()

    def _on_server_selected(self, _event=None) -> None:
        idx = self.found_combo.current()
        if 0 <= idx < len(self.discovered_servers):
            srv = self.discovered_servers[idx]
            self.ip_var.set(srv["ip"])
            self.port_var.set(str(srv["tcp_port"]))

    def connect(self) -> None:
        if self.connected:
            return
        nick = self.nick_var.get().strip()
        host = self.ip_var.get().strip()
        if not nick:
            messagebox.showwarning("Внимание", "Введите ник.")
            return
        if not host:
            messagebox.showwarning("Внимание", "Введите IP-адрес сервера.")
            return
        try:
            tcp_port = int(self.port_var.get().strip())
            if not (1 <= tcp_port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror("Ошибка", "Укажите корректный порт сервера.")
            return

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5.0)
        try:
            sock.connect((host, tcp_port))
            sock.settimeout(None)
            send_json(sock, {"type": "join", "nick": nick})
        except (ConnectionRefusedError, TimeoutError, socket.timeout, socket.gaierror, OSError) as err:
            sock.close()
            self.append_chat(f"[{now_str()}] Ошибка подключения к {host}:{tcp_port}: {err}", "error")
            messagebox.showerror("Ошибка подключения", f"Не удалось подключиться: {err}")
            return

        self.tcp_sock = sock
        self.connected = True
        self.nick = nick
        self.host = host
        self.tcp_port = tcp_port
        self.udp_port = tcp_port + 1
        self.stop_threads.clear()

        self.btn_connect.configure(state="disabled")
        self.btn_disconnect.configure(state="normal")
        self.conn_status_lbl.configure(text=f"Подключено ({host}:{tcp_port})", foreground="green")
        self.append_chat(f"[{now_str()}] Система: Подключено к {host}:{tcp_port}.", "system")

        threading.Thread(target=self._tcp_recv_loop, args=(sock,), daemon=True).start()
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()

    def disconnect(self, notify_server: bool = True) -> None:
        if not self.connected and self.tcp_sock is None:
            return
        self.stop_threads.set()
        self.connected = False
        if self.tcp_sock is not None:
            if notify_server:
                try:
                    send_json(self.tcp_sock, {"type": "exit", "nick": self.nick})
                except OSError:
                    pass
            try:
                self.tcp_sock.close()
            except OSError:
                pass
            self.tcp_sock = None

        self.btn_connect.configure(state="normal")
        self.btn_disconnect.configure(state="disabled")
        self.conn_status_lbl.configure(text="Отключено", foreground="red")
        self.online_list.delete(0, "end")
        self.online_frame.configure(text="Онлайн (0)")

    def _tcp_recv_loop(self, sock: socket.socket) -> None:
        buffer = b""
        try:
            while not self.stop_threads.is_set():
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    self.ui_queue.put(("msg", msg))
        except OSError:
            pass
        finally:
            if not self.stop_threads.is_set():
                self.ui_queue.put(("disconnected", None))

    def _heartbeat_loop(self) -> None:
        payload = f"ALIVE:{self.nick}".encode("utf-8")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            while not self.stop_threads.is_set():
                try:
                    udp.sendto(payload, (self.host, self.udp_port))
                except OSError:
                    pass
                self.stop_threads.wait(HEARTBEAT_INTERVAL)

    def send_message(self) -> None:
        text = self.msg_var.get().strip()
        if not text:
            return
        self.msg_var.set("")

        if text == "/ping":
            self.run_ping()
            return
        if text == "/upload":
            self.run_upload()
            return
        if text == "/save":
            self.run_save()
            return
        if text == "/exit":
            self.disconnect()
            self.append_chat(f"[{now_str()}] Система: Отключено от чата.", "system")
            return

        if not self.connected or self.tcp_sock is None:
            self.append_chat(f"[{now_str()}] Ошибка: Нет подключения к серверу.", "error")
            return

        if text == "/bot" or text.startswith("/bot "):
            payload = {"type": "bot", "nick": self.nick, "text": text[4:].strip()}
        elif text == "/online":
            payload = {"type": "online", "nick": self.nick}
        else:
            payload = {"type": "chat", "nick": self.nick, "text": text}

        try:
            send_json(self.tcp_sock, payload)
        except OSError as err:
            self.append_chat(f"[{now_str()}] Ошибка отправки: {err}", "error")
            self.disconnect(notify_server=False)

    def run_ping(self) -> None:
        host = self.host if self.connected else self.ip_var.get().strip()
        try:
            udp_port = self.udp_port if self.connected else int(self.port_var.get().strip()) + 1
        except ValueError:
            self.append_chat(f"[{now_str()}] Ошибка: Неверный порт для /ping.", "error")
            return

        def worker() -> None:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(2.0)
                try:
                    t0 = time.perf_counter()
                    sock.sendto(b"PING", (host, udp_port))
                    data, _ = sock.recvfrom(1024)
                    rtt = round((time.perf_counter() - t0) * 1000)
                    if data == b"PONG":
                        self.ui_queue.put(("chat_line", f"[{now_str()}] Система: Ответ получен. Пинг: {rtt} мс.", "system"))
                except (TimeoutError, socket.timeout, ConnectionResetError, OSError):
                    self.ui_queue.put(("chat_line", f"[{now_str()}] Система: UDP-сервер не ответил на /ping.", "error"))

        threading.Thread(target=worker, daemon=True).start()

    def run_bot(self) -> None:
        if not self.connected or self.tcp_sock is None:
            self.append_chat(f"[{now_str()}] Ошибка: Сначала подключитесь к серверу.", "error")
            return
        try:
            send_json(self.tcp_sock, {"type": "bot", "nick": self.nick, "text": ""})
        except OSError as err:
            self.append_chat(f"[{now_str()}] Ошибка отправки команды /bot: {err}", "error")

    def run_upload(self) -> None:
        if not self.connected or self.tcp_sock is None:
            self.append_chat(f"[{now_str()}] Ошибка: Сначала подключитесь к серверу.", "error")
            return
        file_path = filedialog.askopenfilename(title="Выберите файл для загрузки на FTP")
        if not file_path:
            return

        settings_copy = dict(self.settings)

        def worker() -> None:
            try:
                filename = upload_file_ftp(file_path, settings_copy)
                self.ui_queue.put(("ftp_ok", filename))
            except Exception as err:
                self.ui_queue.put(("chat_line", f"[{now_str()}] Ошибка FTP-загрузки: {err}", "error"))

        threading.Thread(target=worker, daemon=True).start()

    def run_save(self) -> None:
        history = self.chat_area.get("1.0", "end").strip()
        if not history:
            messagebox.showinfo("Сохранение", "История переписки пуста.")
            return

        to_email = simpledialog.askstring(
            "Отправка истории по SMTP",
            "Адрес электронной почты получателя:",
            initialvalue=self.settings["smtp_to"],
            parent=self.root,
        )
        if not to_email:
            return
        self.settings["smtp_to"] = to_email.strip()
        settings_copy = dict(self.settings)

        def worker() -> None:
            try:
                send_history_smtp(history, to_email.strip(), settings_copy)
                self.ui_queue.put(("chat_line", f"[{now_str()}] Система: История переписки успешно отправлена.", "system"))
            except Exception as err:
                self.ui_queue.put(("chat_line", f"[{now_str()}] Ошибка SMTP-отправки: {err}", "error"))

        threading.Thread(target=worker, daemon=True).start()

    def open_settings(self) -> None:
        SettingsDialog(self.root, self.settings)
        if self.server is not None:
            self.server.bot_url = self.settings["bot_url"]

    def process_queue(self) -> None:
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "msg":
                    self._handle_incoming_message(item[1])
                elif kind == "chat_line":
                    self.append_chat(item[1], item[2])
                elif kind == "ftp_ok":
                    filename = item[1]
                    self.append_chat(f"[{now_str()}] Система: Файл успешно передан на FTP-сервер.", "system")
                    if self.connected and self.tcp_sock is not None:
                        try:
                            send_json(self.tcp_sock, {"type": "file", "nick": self.nick, "filename": filename})
                        except OSError:
                            pass
                elif kind == "servers":
                    servers, silent = item[1], item[2]
                    self.btn_search.configure(state="normal")
                    self.discovered_servers = servers
                    labels = [f"{s['name']} ({s['ip']}:{s['tcp_port']})" for s in servers]
                    self.found_combo["values"] = labels
                    if servers:
                        self.found_combo.current(0)
                        self._on_server_selected()
                        self.append_chat(
                            f"[{now_str()}] Система: Найдено серверов: {len(servers)}.",
                            "system",
                        )
                    elif not silent:
                        self.append_chat(
                            f"[{now_str()}] Система: Серверы в сети не найдены.",
                            "system",
                        )
                elif kind == "search_error":
                    err, silent = item[1], item[2]
                    self.btn_search.configure(state="normal")
                    if not silent:
                        self.append_chat(f"[{now_str()}] Ошибка поиска: {err}", "error")
                elif kind == "disconnected":
                    self.disconnect(notify_server=False)
                    self.append_chat(f"[{now_str()}] Система: Соединение с сервером потеряно.", "error")
        except queue.Empty:
            pass
        self.root.after(100, self.process_queue)

    def _handle_incoming_message(self, msg: dict) -> None:
        msg_type = msg.get("type", "chat")
        ts = msg.get("time") or now_str()
        if msg_type == "online":
            users = msg.get("users") or []
            self.online_list.delete(0, "end")
            for u in users:
                self.online_list.insert("end", u)
            self.online_frame.configure(text=f"Онлайн ({len(users)})")
        elif msg_type == "system":
            self.append_chat(f"[{ts}] Система: {msg.get('text', '')}", "system")
        elif msg_type == "bot":
            self.append_chat(f"[{ts}] Бот: {msg.get('text', '')}", "bot")
        elif msg_type == "file":
            nick = msg.get("nick", "Пользователь")
            text = msg.get("text", "")
            self.append_chat(f"[{ts}] {nick}: {text}", "file")
        else:
            nick = msg.get("nick", "Пользователь")
            text = msg.get("text", "")
            self.append_chat(f"[{ts}] {nick}: {text}")

    def on_close(self) -> None:
        self.disconnect()
        self.stop_server()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    MessengerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
