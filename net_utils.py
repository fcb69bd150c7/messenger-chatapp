from datetime import datetime
from email.message import EmailMessage
import ftplib
import json
import os
import smtplib
import socket
import struct
import time
import urllib.parse
import urllib.request

from config import MCAST_GRP, MCAST_PORT


def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")


def send_json(sock: socket.socket, data: dict) -> None:
    raw = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    sock.sendall(raw)


def parse_beacon(data: bytes, source_ip: str) -> dict | None:
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None

    if text.startswith("CHAT_SERVER|"):
        parts = text.split("|")
        if len(parts) >= 3 and parts[2].isdigit():
            tcp_port = int(parts[2])
            return {
                "name": parts[1] or source_ip,
                "ip": source_ip,
                "tcp_port": tcp_port,
                "udp_port": tcp_port + 1,
            }
        return None

    try:
        info = json.loads(text)
    except json.JSONDecodeError:
        return None

    if not isinstance(info, dict) or info.get("service") != "group_chat":
        return None

    tcp_port = info.get("tcp_port")
    udp_port = info.get("udp_port")
    if (
        not isinstance(tcp_port, int)
        or isinstance(tcp_port, bool)
        or not isinstance(udp_port, int)
        or isinstance(udp_port, bool)
    ):
        return None

    return {
        "name": str(info.get("name") or source_ip),
        "ip": source_ip,
        "tcp_port": tcp_port,
        "udp_port": udp_port,
    }


def discover_servers(timeout: float = 3.0, iface_ip: str = "0.0.0.0") -> list[dict]:
    found: dict[tuple[str, int], dict] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as mcast_sock:
        mcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        mcast_sock.bind(("0.0.0.0", MCAST_PORT))
        mreq = struct.pack("4s4s", socket.inet_aton(MCAST_GRP), socket.inet_aton(iface_ip))
        mcast_sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)

        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            mcast_sock.settimeout(remaining)
            try:
                data, addr = mcast_sock.recvfrom(1024)
            except (TimeoutError, socket.timeout):
                break
            beacon = parse_beacon(data, addr[0])
            if beacon:
                key = (beacon["ip"], beacon["tcp_port"])
                found[key] = beacon

    return list(found.values())


def _http_get_text(url: str) -> str:
    parsed_url = urllib.parse.urlparse(url)
    host = (parsed_url.hostname or "").lower()
    is_local = host in ("127.0.0.1", "localhost") or host.startswith(("10.", "192.168.", "172."))

    req = urllib.request.Request(url, headers={"User-Agent": "MessengerBot/1.0"})
    if is_local:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        resp_cm = opener.open(req, timeout=5.0)
    else:
        resp_cm = urllib.request.urlopen(req, timeout=5.0)

    with resp_cm as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def fetch_bot_reply(url: str, query: str = "") -> str:
    target_url = url.strip()
    if "geocoding-api.open-meteo.com" in target_url:
        if query:
            parsed = urllib.parse.urlparse(target_url)
            params = urllib.parse.parse_qs(parsed.query)
            params["name"] = [query]
            target_url = parsed._replace(query=urllib.parse.urlencode(params, doseq=True)).geturl()
        geo_data = json.loads(_http_get_text(target_url))
        results = geo_data.get("results") or []
        if not results:
            return f"Город '{query or 'Barnaul'}' не найден."
        place = results[0]
        weather_url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={place['latitude']}&longitude={place['longitude']}"
            "&current=temperature_2m,wind_speed_10m"
        )
        weather = json.loads(_http_get_text(weather_url)).get("current", {})
        temp = weather.get("temperature_2m")
        wind = weather.get("wind_speed_10m")
        return f"{place.get('name', 'Город')}: {temp} °C, ветер {wind} км/ч"

    if query:
        sep = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{sep}q={urllib.parse.quote(query)}"

    body = _http_get_text(target_url)

    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            current = parsed.get("current")
            if isinstance(current, dict) and "temperature_2m" in current:
                temp = current.get("temperature_2m")
                wind = current.get("wind_speed_10m")
                return f"Барнаул: {temp} °C, ветер {wind} км/ч"
            for key in ("answer", "reply", "message", "text", "result"):
                if key in parsed:
                    return str(parsed[key])
            return json.dumps(parsed, ensure_ascii=False)
    except json.JSONDecodeError:
        pass

    return body or "Пустой ответ от API."


def upload_file_ftp(file_path: str, settings: dict) -> str:
    filename = os.path.basename(file_path)
    ftp = ftplib.FTP()
    ftp.connect(settings["ftp_host"], int(settings["ftp_port"]), timeout=8.0)
    try:
        user = settings.get("ftp_user") or "anonymous"
        password = settings.get("ftp_pass") or ""
        ftp.login(user, password)
        remote_dir = (settings.get("ftp_dir") or "").strip()
        if remote_dir:
            ftp.cwd(remote_dir)
        with open(file_path, "rb") as f:
            ftp.storbinary(f"STOR {filename}", f)
    finally:
        try:
            ftp.quit()
        except OSError:
            ftp.close()
    return filename


def send_history_smtp(history_text: str, to_email: str, settings: dict) -> None:
    msg = EmailMessage()
    sender = (settings.get("smtp_user") or "").strip() or "messenger@localhost"
    msg["From"] = sender
    msg["To"] = to_email
    msg["Subject"] = f"История переписки ({now_str()})"
    msg.set_content(history_text or "История переписки пуста.")
    msg.add_attachment(
        (history_text or "").encode("utf-8"),
        maintype="text",
        subtype="plain",
        filename="chat_history.txt",
    )

    host = settings["smtp_host"]
    port = int(settings["smtp_port"])
    user = (settings.get("smtp_user") or "").strip()
    password = settings.get("smtp_pass") or ""

    if settings.get("smtp_ssl"):
        with smtplib.SMTP_SSL(host, port, timeout=8.0) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=8.0) as smtp:
            if user:
                smtp.starttls()
                smtp.login(user, password)
            smtp.send_message(msg)
