import json
import socket
import threading
import time

from config import (
    BEACON_INTERVAL,
    DEFAULT_SETTINGS,
    DEFAULT_TCP_PORT,
    MCAST_GRP,
    MCAST_PORT,
    ONLINE_TIMEOUT,
)
from net_utils import fetch_bot_reply, now_str, send_json


class ChatServer:
    def __init__(
        self,
        tcp_port: int = DEFAULT_TCP_PORT,
        server_name: str = "Вайс",
        bot_url: str = DEFAULT_SETTINGS["bot_url"],
    ) -> None:
        self.host = "0.0.0.0"
        self.tcp_port = tcp_port
        self.udp_port = tcp_port + 1
        self.server_name = server_name.strip() or "ChatServer"
        self.bot_url = bot_url

        self.running = False
        self.lock = threading.Lock()
        self.clients: dict[socket.socket, str] = {}
        self.online_seen: dict[str, float] = {}

        self.tcp_sock: socket.socket | None = None
        self.udp_sock: socket.socket | None = None

    def start(self) -> None:
        if self.running:
            return

        self.tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp_sock.bind((self.host, self.tcp_port))
        self.tcp_sock.listen(10)
        self.tcp_sock.settimeout(1.0)

        self.udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_sock.bind((self.host, self.udp_port))
        self.udp_sock.settimeout(1.0)

        self.running = True
        for target in (
            self._accept_loop,
            self._udp_loop,
            self._beacon_loop,
            self._cleanup_online_loop,
        ):
            threading.Thread(target=target, daemon=True).start()

    def stop(self) -> None:
        self.running = False
        with self.lock:
            for conn in list(self.clients):
                try:
                    conn.close()
                except OSError:
                    pass
            self.clients.clear()
            self.online_seen.clear()

        for sock in (self.tcp_sock, self.udp_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self.tcp_sock = None
        self.udp_sock = None

    def _broadcast(self, payload: dict, exclude: socket.socket | None = None) -> None:
        with self.lock:
            targets = [c for c in self.clients if c is not exclude]
        for conn in targets:
            try:
                send_json(conn, payload)
            except OSError:
                pass

    def _broadcast_online(self) -> None:
        with self.lock:
            users = sorted(self.online_seen.keys())
        self._broadcast({"type": "online", "users": users})

    def _accept_loop(self) -> None:
        while self.running and self.tcp_sock is not None:
            try:
                conn, addr = self.tcp_sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            threading.Thread(target=self._client_loop, args=(conn, addr), daemon=True).start()

    def _client_loop(self, conn: socket.socket, addr: tuple) -> None:
        buffer = b""
        nick = ""
        try:
            conn.settimeout(None)
            while self.running:
                chunk = conn.recv(1024)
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
                    if not isinstance(msg, dict):
                        continue

                    msg_type = msg.get("type", "chat")
                    if msg_type == "join":
                        nick = str(msg.get("nick") or f"User_{addr[1]}").strip()
                        with self.lock:
                            self.clients[conn] = nick
                            self.online_seen[nick] = time.time()
                        self._broadcast(
                            {"type": "system", "text": f"{nick} подключился к чату.", "time": now_str()}
                        )
                        self._broadcast_online()
                    elif msg_type == "exit":
                        return
                    elif msg_type == "online":
                        with self.lock:
                            users = sorted(self.online_seen.keys())
                        send_json(conn, {"type": "online", "users": users})
                    elif msg_type == "bot":
                        query = str(msg.get("text") or "").strip()
                        threading.Thread(
                            target=self._handle_bot,
                            args=(nick or msg.get("nick", "Пользователь"), query),
                            daemon=True,
                        ).start()
                    elif msg_type == "file":
                        sender = nick or str(msg.get("nick") or "Пользователь")
                        filename = str(msg.get("filename") or "файл")
                        self._broadcast(
                            {
                                "type": "file",
                                "nick": sender,
                                "filename": filename,
                                "text": f"загрузил файл {filename}",
                                "time": now_str(),
                            }
                        )
                    else:
                        text = str(msg.get("text") or "").strip()
                        if not text:
                            continue
                        sender = nick or str(msg.get("nick") or "Пользователь")
                        if text == "/bot" or text.startswith("/bot "):
                            query = text[4:].strip()
                            threading.Thread(
                                target=self._handle_bot,
                                args=(sender, query),
                                daemon=True,
                            ).start()
                        else:
                            self._broadcast(
                                {
                                    "type": "chat",
                                    "nick": sender,
                                    "text": text,
                                    "time": now_str(),
                                }
                            )
        except OSError:
            pass
        finally:
            removed_nick = ""
            with self.lock:
                removed_nick = self.clients.pop(conn, "")
                if removed_nick and removed_nick not in self.clients.values():
                    self.online_seen.pop(removed_nick, None)
            try:
                conn.close()
            except OSError:
                pass
            if removed_nick and self.running:
                self._broadcast(
                    {"type": "system", "text": f"{removed_nick} покинул чат.", "time": now_str()}
                )
                self._broadcast_online()

    def _handle_bot(self, requester: str, query: str) -> None:
        try:
            answer = fetch_bot_reply(self.bot_url, query)
        except Exception as err:
            answer = f"Ошибка HTTP-запроса: {err}"
        self._broadcast(
            {
                "type": "bot",
                "nick": "Бот",
                "text": f"({requester}) {answer}",
                "time": now_str(),
            }
        )

    def _udp_loop(self) -> None:
        while self.running and self.udp_sock is not None:
            try:
                data, addr = self.udp_sock.recvfrom(1024)
            except (TimeoutError, socket.timeout, ConnectionResetError):
                continue
            except OSError:
                break

            text = data.decode("utf-8", errors="ignore").strip()
            if text.startswith("ALIVE:"):
                nick = text[6:].strip()
                if nick:
                    changed = False
                    with self.lock:
                        if nick not in self.online_seen:
                            changed = True
                        self.online_seen[nick] = time.time()
                    if changed:
                        self._broadcast_online()
            elif text == "PING":
                try:
                    self.udp_sock.sendto(b"PONG", addr)
                except OSError:
                    pass

    def _beacon_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        payload = json.dumps(
            {
                "service": "group_chat",
                "name": self.server_name,
                "tcp_port": self.tcp_port,
                "udp_port": self.udp_port,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        try:
            while self.running:
                try:
                    sock.sendto(payload, (MCAST_GRP, MCAST_PORT))
                except OSError:
                    pass
                time.sleep(BEACON_INTERVAL)
        finally:
            sock.close()

    def _cleanup_online_loop(self) -> None:
        while self.running:
            time.sleep(2.0)
            now = time.time()
            removed = False
            with self.lock:
                stale = [
                    name for name, ts in self.online_seen.items()
                    if now - ts > ONLINE_TIMEOUT
                ]
                for name in stale:
                    del self.online_seen[name]
                    removed = True
            if removed:
                self._broadcast_online()


if __name__ == "__main__":
    srv = ChatServer()
    srv.start()
    print(f"Сервер '{srv.server_name}' запущен: TCP {srv.tcp_port}, UDP {srv.udp_port}")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        srv.stop()
        print("\nСервер остановлен.")
