"""
Queue Accepter  (LCU API 방식 + 원격 로비/큐/밴픽/룬·스펠 브리지)

기능
- ON/OFF 토글, 전역 단축키(F6~F12, RegisterHotKey), 수락 대기 시간(0~7초)
- LCU WebSocket 이벤트 기반 감지 (폴링 X) + 수락 실패 시 자동 재시도
- 모바일 앱에서 로비 생성(모드 선택), 포지션 선택, 큐 시작/취소, 자동수락 토글, 밴/픽/확정 원격 제어
- 밴픽 현황(픽/밴 내역, 남은 시간), 스펠 및 내 현재 룬 정보 스트리밍
- 수락 시 알림음 + 윈도우 토스트, 롤 설치 경로 직접 지정
- 트레이 상주 + 단일 실행, 롤 클라이언트 연동(켜지면 자동 ON)
- OP.GG / DeepLoL / Fow.lol 버튼 (기본 웹브라우저로 열기)
- 파일 로그(%APPDATA%/QueueAccepter/app.log), GitHub Releases 자동 업데이트
"""

import base64
import ctypes
import hashlib
import http.server
import json
import logging
import os
import queue
import re
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from tkinter import filedialog
from urllib.parse import quote, urlparse

import customtkinter as ctk
import psutil
import pystray
import requests
import urllib3
import websocket  # pip install websocket-client
from PIL import Image, ImageDraw

try:
    import winreg  # Windows 전용
except ImportError:
    winreg = None

try:
    import winsound  # Windows 전용
except ImportError:
    winsound = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ───────────────────────── 상수 ─────────────────────────

__version__ = "1.3.0"

GITHUB_REPO = "ja1345185-cmyk/-"

APP_NAME = "Queue Accepter"
RUN_KEY_NAME = "QueueAccepter"
LEGACY_RUN_KEY_NAME = "LoLAutoAccept"
_APPDATA = os.environ.get("APPDATA", os.path.expanduser("~"))
CONFIG_DIR = os.path.join(_APPDATA, "QueueAccepter")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "app.log")
LEGACY_CONFIG_PATH = os.path.join(_APPDATA, "LoLAutoAccept", "config.json")

MAX_DELAY = 7.0
DEFAULT_REMOTE_PORT = 8765
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

DEFAULTS = {
    "delay": 2.0,
    "hotkey": "f9",
    "sound": True,
    "toast": True,
    "lol_path": "",
    "auto_on_client": True,
    "show_on_client": True,
    "hide_on_client_close": True,
    "close_to_tray": True,
    "startup": True,
    "topmost": False,
    "auto_update_check": True,
    "remote_enabled": True,
    "remote_port": DEFAULT_REMOTE_PORT,
    "remote_pin": "1234",
}

DEFAULT_LOCKFILES = [
    r"C:\Riot Games\League of Legends\lockfile",
    r"D:\Riot Games\League of Legends\lockfile",
    r"E:\Riot Games\League of Legends\lockfile",
    "/Applications/League of Legends.app/Contents/LoL/lockfile",
]

PHASE_LABEL = {
    "None": "대기 중",
    "Lobby": "로비",
    "Matchmaking": "큐 돌리는 중",
    "ReadyCheck": "매칭 수락 대기",
    "ChampSelect": "챔피언 선택 중",
    "GameStart": "게임 시작 중",
    "InProgress": "게임 진행 중",
    "Reconnect": "재접속 대기",
    "WaitingForStats": "결과 집계 중",
    "PreEndOfGame": "게임 종료",
    "EndOfGame": "게임 종료",
}

QUEUE_MODES = [
    {"id": 420, "name": "솔로랭크", "has_positions": True},
    {"id": 440, "name": "자유랭크", "has_positions": True},
    {"id": 400, "name": "일반 (교차)", "has_positions": True},
    {"id": 490, "name": "빠른 대전", "has_positions": True},
    {"id": 450, "name": "칼바람 나락", "has_positions": False},
]

VALID_POSITIONS = {"TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY", "FILL", "UNSELECTED"}

# ───────────────────────── 로깅 ─────────────────────────

log = logging.getLogger("qa")


def setup_logging():
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        h = RotatingFileHandler(
            LOG_PATH, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
        )
        h.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
        )
        log.addHandler(h)
    except Exception:
        log.addHandler(logging.NullHandler())

    def _excepthook(t, v, tb):
        log.error("처리되지 않은 예외", exc_info=(t, v, tb))

    def _thread_hook(args):
        name = args.thread.name if args.thread else "?"
        log.error(
            "스레드 예외 (%s)", name,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook


# ───────────────────────── 설정 / 유틸 ─────────────────────────


def get_local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


class Config(dict):
    def __init__(self):
        super().__init__(DEFAULTS)
        path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else LEGACY_CONFIG_PATH
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k in DEFAULTS:
                if k in data:
                    self[k] = data[k]
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("설정 파일을 읽지 못했어요 (기본값 사용)")
        self._sanitize()

    def _sanitize(self):
        try:
            self["delay"] = max(0.0, min(float(self["delay"]), MAX_DELAY))
        except (TypeError, ValueError):
            self["delay"] = DEFAULTS["delay"]
        if parse_hotkey(self["hotkey"]) is None:
            self["hotkey"] = DEFAULTS["hotkey"]
        try:
            p = int(self.get("remote_port", DEFAULT_REMOTE_PORT))
            self["remote_port"] = p if 1024 <= p <= 65535 else DEFAULT_REMOTE_PORT
        except (TypeError, ValueError):
            self["remote_port"] = DEFAULT_REMOTE_PORT
        self["remote_pin"] = str(self.get("remote_pin", "")).strip()

    def save(self):
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            log.exception("설정 저장 실패")


def set_startup(enabled):
    if winreg is None:
        return
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )
        try:
            winreg.DeleteValue(key, LEGACY_RUN_KEY_NAME)
        except FileNotFoundError:
            pass
        if enabled:
            if getattr(sys, "frozen", False):
                cmd = f'"{sys.executable}" --tray'
            else:
                pyw = sys.executable.replace("python.exe", "pythonw.exe")
                cmd = f'"{pyw}" "{os.path.abspath(__file__)}" --tray'
            winreg.SetValueEx(key, RUN_KEY_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, RUN_KEY_NAME)
            except FileNotFoundError:
                pass
        winreg.CloseKey(key)
    except Exception:
        log.exception("시작 프로그램 등록/해제 실패")


def play_sound():
    if winsound is None:
        return

    def _beep():
        try:
            winsound.Beep(880, 110)
            winsound.Beep(1320, 170)
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def open_folder(path):
    try:
        os.makedirs(path, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            webbrowser.open("file://" + path)
    except Exception:
        log.exception("폴더 열기 실패")


def set_windows_app_id(app_id="QueueAccepter.App"):
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def apply_window_icon(window, ico_filename="icon.ico"):
    if sys.platform != "win32":
        return
    ico_path = resource_path(ico_filename)
    if not os.path.exists(ico_path):
        return
    try:
        window.iconbitmap(ico_path)
    except Exception:
        pass
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        top_hwnd = user32.GetAncestor(window.winfo_id(), 2) or window.winfo_id()
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1

        h_small = user32.LoadImageW(None, ico_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        h_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        if h_small:
            user32.SendMessageW(top_hwnd, WM_SETICON, ICON_SMALL, ctypes.cast(h_small, ctypes.c_void_p).value)
        if h_big:
            user32.SendMessageW(top_hwnd, WM_SETICON, ICON_BIG, ctypes.cast(h_big, ctypes.c_void_p).value)
    except Exception:
        pass


SINGLE_PORT = 49731
_single_srv = None


def single_instance(on_show):
    global _single_srv
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", SINGLE_PORT))
    except OSError:
        srv.close()
        try:
            with socket.create_connection(("127.0.0.1", SINGLE_PORT), timeout=2) as c:
                c.sendall(b"lolaa-show")
                if c.recv(16) == b"lolaa-ok":
                    return False
        except OSError:
            pass
        return True
    srv.listen(5)
    _single_srv = srv

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            try:
                if conn.recv(32) == b"lolaa-show":
                    conn.sendall(b"lolaa-ok")
                    on_show()
            except Exception:
                pass
            finally:
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return True


def normalize_lol_dir(path):
    if not path:
        return None
    for cand in (path, os.path.join(path, "League of Legends")):
        if os.path.exists(os.path.join(cand, "LeagueClientUx.exe")) or os.path.exists(
            os.path.join(cand, "lockfile")
        ):
            return os.path.normpath(cand)
    return None


def riot_install_dirs():
    dirs = []
    p = os.path.join(
        os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
        "Riot Games",
        "RiotClientInstalls.json",
    )
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k in data.get("associated_client", {}):
            if "league of legends" in k.lower():
                dirs.append(os.path.normpath(k))
    except Exception:
        pass
    return dirs


# ───────────────────────── 전역 단축키 (RegisterHotKey) ─────────────────────────

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
WM_HOTKEY, WM_QUIT, WM_USER = 0x0312, 0x0012, 0x0400
_MOD_NAMES = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT, "shift": MOD_SHIFT, "win": MOD_WIN,
}


def parse_hotkey(spec):
    parts = [p.strip().lower() for p in str(spec).split("+") if p.strip()]
    if not parts:
        return None
    mods = 0
    for p in parts[:-1]:
        m = _MOD_NAMES.get(p)
        if m is None:
            return None
        mods |= m
    key = parts[-1]
    if re.fullmatch(r"f([1-9]|1\d|2[0-4])", key):
        vk = 0x70 + int(key[1:]) - 1
    elif re.fullmatch(r"[a-z0-9]", key):
        vk = ord(key.upper())
    else:
        return None
    return mods, vk


class HotkeyManager:
    def __init__(self, callback):
        self._cb = callback
        self._thread = None
        self._tid = None

    def register(self, spec):
        self.unregister()
        if sys.platform != "win32":
            return False, "Windows에서만 지원돼요"
        parsed = parse_hotkey(spec)
        if parsed is None:
            return False, "올바르지 않은 단축키예요"
        mods, vk = parsed
        ready = threading.Event()
        result = {}

        def run():
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.RegisterHotKey.argtypes = [
                wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT,
            ]
            user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
            ]
            user32.PeekMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                wintypes.UINT, wintypes.UINT, wintypes.UINT,
            ]
            result["tid"] = kernel32.GetCurrentThreadId()
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, WM_USER, WM_USER, 0)
            ok = user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk)
            result["ok"] = bool(ok)
            ready.set()
            if not ok:
                log.warning("RegisterHotKey 실패 (%s) err=%s", spec, ctypes.get_last_error())
                return
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY:
                        try:
                            self._cb()
                        except Exception:
                            log.exception("단축키 콜백 오류")
            finally:
                user32.UnregisterHotKey(None, 1)

        t = threading.Thread(target=run, name="hotkey", daemon=True)
        t.start()
        ready.wait(2)
        if not result.get("ok"):
            return False, "이 단축키는 다른 프로그램이 쓰고 있어요. 다른 키를 골라보세요."
        self._thread, self._tid = t, result["tid"]
        return True, ""

    def unregister(self):
        t, tid = self._thread, self._tid
        self._thread = self._tid = None
        if t is not None and tid and sys.platform == "win32":
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
                t.join(1)
            except Exception:
                log.exception("단축키 해제 실패")


# ───────────────────────── 업데이트 (GitHub Releases) ─────────────────────────


def parse_version(s):
    nums = re.findall(r"\d+", str(s))
    return tuple(int(n) for n in nums[:4]) or (0,)


def fetch_latest_release():
    if not GITHUB_REPO:
        return None
    r = requests.get(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{__version__}",
        },
        timeout=8,
    )
    r.raise_for_status()
    j = r.json()
    tag = j.get("tag_name") or ""
    asset = next(
        (a for a in j.get("assets", []) if a.get("name", "").lower().endswith(".exe")),
        None,
    )
    return {
        "version": tag,
        "newer": parse_version(tag) > parse_version(__version__),
        "url": asset.get("browser_download_url") if asset else None,
        "size": asset.get("size") if asset else None,
        "page": j.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases",
    }


def download_update(url, size, progress):
    if not url.startswith("https://github.com/"):
        raise ValueError("허용되지 않은 다운로드 주소")
    folder = os.path.join(tempfile.gettempdir(), "QueueAccepter_update")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "QueueAccepter_new.exe")
    headers = {"User-Agent": f"{APP_NAME}/{__version__}"}
    with requests.get(url, stream=True, timeout=15, headers=headers) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or size or 0)
        done = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(64 * 1024):
                if chunk:
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        progress(min(done / total, 1.0))
    if size and done != size:
        raise IOError(f"다운로드가 불완전해요 ({done}/{size} bytes)")
    with open(path, "rb") as f:
        if f.read(2) != b"MZ":
            raise IOError("실행 파일이 아니에요")
    return path


def apply_update(new_path):
    exe = sys.executable
    bat = os.path.join(tempfile.gettempdir(), "qa_update.bat")
    lines = [
        "@echo off",
        "set /a n=0",
        ":wait",
        "set /a n+=1",
        "if %n% GTR 60 goto fail",
        f'move /y "{new_path}" "{exe}" >nul 2>&1',
        "if errorlevel 1 (",
        "  ping 127.0.0.1 -n 2 >nul",
        "  goto wait",
        ")",
        f'start "" "{exe}" --tray',
        "goto end",
        ":fail",
        f'start "" "{os.path.dirname(new_path)}"',
        ":end",
        'del "%~f0"',
    ]
    enc = "mbcs" if os.name == "nt" else "utf-8"
    with open(bat, "w", encoding=enc, errors="replace", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_MEI", "_PYI"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    subprocess.Popen(
        ["cmd.exe", "/c", bat],
        env=env,
        creationflags=0x08000000 | 0x00000008,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ───────────────────────── LCU & Data Dragon 데이터 ─────────────────────────


def find_credentials(custom_dir=""):
    for proc in psutil.process_iter(["name", "cmdline"]):
        name = (proc.info.get("name") or "").lower()
        if name.startswith("leagueclientux"):
            cmd = " ".join(proc.info.get("cmdline") or [])
            port = re.search(r"--app-port=(\d+)", cmd)
            token = re.search(r"--remoting-auth-token=([\w-]+)", cmd)
            if port and token:
                return port.group(1), token.group(1), proc.pid

    candidates = []
    if custom_dir:
        candidates.append(os.path.join(custom_dir, "lockfile"))
    candidates += [os.path.join(d, "lockfile") for d in riot_install_dirs()]
    candidates += DEFAULT_LOCKFILES
    for path in candidates:
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    _, pid, port, password, _ = f.read().strip().split(":")
                return port, password, int(pid)
            except Exception:
                continue
    return None


def parse_summoner(d):
    if not isinstance(d, dict):
        return None
    name = d.get("gameName") or d.get("displayName") or ""
    tag = d.get("tagLine") or ""
    if not name:
        return None
    return name, tag


def current_summoner(session, base):
    try:
        r = session.get(f"{base}/lol-summoner/v1/current-summoner", timeout=3)
        return parse_summoner(r.json()) if r.ok else None
    except Exception:
        return None


def current_region(session, base):
    try:
        r = session.get(f"{base}/riotclient/region-locale", timeout=3)
        if r.ok:
            return (r.json().get("region") or "KR").upper()
    except Exception:
        pass
    return "KR"


def fetch_ddragon_assets():
    """Data Dragon에서 챔피언, 소환사 주문(스펠), 룬 메타데이터를 가져온다."""
    try:
        v_resp = requests.get(
            "https://ddragon.leagueoflegends.com/api/versions.json", timeout=5
        )
        v_resp.raise_for_status()
        ver = v_resp.json()[0]

        c_resp = requests.get(
            f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/ko_KR/champion.json",
            timeout=8,
        )
        c_resp.raise_for_status()
        champs = []
        for item in (c_resp.json().get("data") or {}).values():
            try:
                cid = int(item["key"])
            except (KeyError, ValueError):
                continue
            champs.append({
                "id": cid,
                "key": item.get("id", ""),
                "name": item.get("name", ""),
                "icon": f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/champion/{item.get('id', '')}.png",
            })
        champs.sort(key=lambda x: x["name"])

        spells = {}
        try:
            s_resp = requests.get(
                f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/ko_KR/summoner.json",
                timeout=8,
            )
            if s_resp.ok:
                for sp in (s_resp.json().get("data") or {}).values():
                    try:
                        sid = int(sp["key"])
                    except (KeyError, ValueError):
                        continue
                    img_full = (sp.get("image") or {}).get("full") or f"{sp.get('id', '')}.png"
                    spells[sid] = {
                        "id": sid,
                        "name": sp.get("name", ""),
                        "icon": f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/spell/{img_full}",
                    }
        except Exception as e:
            log.warning("Data Dragon 스펠 조회 실패: %s", e)

        runes = {}
        try:
            r_resp = requests.get(
                f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/ko_KR/runesReforged.json",
                timeout=8,
            )
            if r_resp.ok:
                for tree in r_resp.json() or []:
                    tid = tree.get("id")
                    if tid is not None:
                        runes[int(tid)] = {
                            "id": int(tid),
                            "name": tree.get("name", ""),
                            "icon": f"https://ddragon.leagueoflegends.com/cdn/img/{tree.get('icon', '')}"
                            if tree.get("icon") else "",
                        }
                    for slot in tree.get("slots") or []:
                        for perk in slot.get("runes") or []:
                            pid = perk.get("id")
                            if pid is not None:
                                runes[int(pid)] = {
                                    "id": int(pid),
                                    "name": perk.get("name", ""),
                                    "icon": f"https://ddragon.leagueoflegends.com/cdn/img/{perk.get('icon', '')}"
                                    if perk.get("icon") else "",
                                }
        except Exception as e:
            log.warning("Data Dragon 룬 조회 실패: %s", e)

        return ver, champs, spells, runes
    except Exception as e:
        log.warning("Data Dragon 에셋 조회 실패: %s", e)
        return None, [], {}, {}


def _q(s):
    return quote(s, safe="")


def _slug(name, tag):
    return f"{_q(name)}-{_q(tag)}" if tag else _q(name)


SITES = {
    "opgg": {
        "label": "OP.GG",
        "color": "#5b8cff",
        "home": "https://op.gg/",
        "profile": lambda rg, n, t: f"https://op.gg/lol/summoners/{rg.lower()}/{_slug(n, t)}",
    },
    "deeplol": {
        "label": "DeepLoL",
        "color": "#a78bfa",
        "home": "https://www.deeplol.gg/",
        "profile": lambda rg, n, t: f"https://www.deeplol.gg/summoner/{rg.upper()}/{_slug(n, t)}",
    },
    "fow": {
        "label": "Fow.lol",
        "color": "#fbbf24",
        "home": "https://fow.lol/",
        "profile": lambda rg, n, t: f"https://fow.lol/find/{rg.lower()}/{_slug(n, t)}",
    },
}
SITE_ORDER = ("opgg", "deeplol", "fow")


# ───────────────────────── 모바일 원격 브리지 (HTTP + WebSocket) ─────────────────────────


def _ws_accept_key(sec_key):
    digest = hashlib.sha1((sec_key.strip() + WS_GUID).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def _encode_ws_text(text):
    payload = text.encode("utf-8")
    length = len(payload)
    header = bytearray([0x81])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(length.to_bytes(2, "big"))
    else:
        header.append(127)
        header.extend(length.to_bytes(8, "big"))
    return bytes(header) + payload


def _read_ws_frame(sock):
    try:
        first_two = sock.recv(2)
        if len(first_two) < 2:
            return None
        b1, b2 = first_two[0], first_two[1]
        opcode = b1 & 0x0F
        if opcode == 0x8:
            return None
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            ext = sock.recv(2)
            if len(ext) < 2:
                return None
            length = int.from_bytes(ext, "big")
        elif length == 127:
            ext = sock.recv(8)
            if len(ext) < 8:
                return None
            length = int.from_bytes(ext, "big")
        mask_key = sock.recv(4) if masked else b""
        if masked and len(mask_key) < 4:
            return None
        data = bytearray()
        while len(data) < length:
            chunk = sock.recv(min(65536, length - len(data)))
            if not chunk:
                return None
            data.extend(chunk)
        if masked:
            for i in range(length):
                data[i] ^= mask_key[i % 4]
        if opcode == 0x9:
            pong = bytearray([0x8A])
            if length < 126:
                pong.append(length)
            sock.sendall(bytes(pong) + bytes(data))
            return ""
        if opcode == 0x1:
            return data.decode("utf-8", errors="replace")
        return ""
    except Exception:
        return None


class _ReuseTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class ChampSelectBridge:
    """모바일 앱과 LCU(로비/큐/밴픽/자동수락)를 중계하는 로컬 HTTP + WebSocket 서버."""

    def __init__(self, cfg, get_state_fn, execute_action_fn):
        self.cfg = cfg
        self._get_state_fn = get_state_fn
        self._execute_action_fn = execute_action_fn
        self._server = None
        self._thread = None
        self._running = False
        self._active_port = None
        self._clients_lock = threading.Lock()
        self._clients = set()

    @property
    def client_count(self):
        with self._clients_lock:
            return len(self._clients)

    @property
    def active_port(self):
        return self._active_port

    def start(self):
        self.stop()
        if not self.cfg.get("remote_enabled", True):
            return
        port = int(self.cfg.get("remote_port", DEFAULT_REMOTE_PORT))
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send_json(self, code, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.end_headers()
                self.wfile.write(raw)

            def _check_pin(self, query_pin=""):
                req_pin = str(bridge.cfg.get("remote_pin", "")).strip()
                if not req_pin:
                    return True
                hdr_pin = self.headers.get("X-Pin", "").strip()
                return (hdr_pin == req_pin) or (query_pin == req_pin)

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.end_headers()

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                q_params = dict(
                    part.split("=", 1) for part in parsed.query.split("&") if "=" in part
                )
                pin = q_params.get("pin", "")

                if path == "/ws":
                    if not self._check_pin(pin):
                        self.send_response(401)
                        self.end_headers()
                        return
                    self._handle_ws_upgrade()
                    return

                if not self._check_pin(pin):
                    self._send_json(401, {"ok": False, "error": "PIN 번호가 일치하지 않아요"})
                    return

                if path == "/api/status":
                    self._send_json(200, {"ok": True, "data": bridge._get_state_fn()})
                elif path == "/api/champions":
                    st = bridge._get_state_fn()
                    self._send_json(200, {
                        "ok": True,
                        "version": st.get("ddragon_version"),
                        "champions": st.get("champions", []),
                    })
                else:
                    self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self):
                parsed = urlparse(self.path)
                if parsed.path != "/api/action":
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return
                if not self._check_pin():
                    self._send_json(401, {"ok": False, "error": "PIN 번호가 일치하지 않아요"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                    data = json.loads(body)
                except Exception:
                    self._send_json(400, {"ok": False, "error": "잘못된 JSON 요청"})
                    return

                ok, msg = bridge._execute_action_fn(data)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                if ok:
                    bridge.broadcast_state()

            def _handle_ws_upgrade(self):
                upgrade = self.headers.get("Upgrade", "").lower()
                ws_key = self.headers.get("Sec-WebSocket-Key", "")
                if upgrade != "websocket" or not ws_key:
                    self.send_response(400)
                    self.end_headers()
                    return
                accept = _ws_accept_key(ws_key)
                self.send_response(101, "Switching Protocols")
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()

                sock = self.connection
                sock.settimeout(30.0)
                with bridge._clients_lock:
                    bridge._clients.add(sock)
                try:
                    hello = json.dumps(
                        {"type": "state", "data": bridge._get_state_fn()},
                        ensure_ascii=False,
                    )
                    sock.sendall(_encode_ws_text(hello))
                    while bridge._running:
                        msg = _read_ws_frame(sock)
                        if msg is None:
                            break
                        if not msg:
                            continue
                        try:
                            cmd = json.loads(msg)
                        except ValueError:
                            continue
                        if cmd.get("type") == "action":
                            ok, err_msg = bridge._execute_action_fn(cmd.get("payload") or {})
                            ack = json.dumps(
                                {"type": "action_result", "ok": ok, "message": err_msg},
                                ensure_ascii=False,
                            )
                            sock.sendall(_encode_ws_text(ack))
                            bridge.broadcast_state()
                        elif cmd.get("type") == "ping":
                            sock.sendall(_encode_ws_text(json.dumps({"type": "pong"})))
                except Exception:
                    pass
                finally:
                    with bridge._clients_lock:
                        bridge._clients.discard(sock)
                    try:
                        sock.close()
                    except Exception:
                        pass

        try:
            srv = _ReuseTCPServer(("0.0.0.0", port), Handler)
        except Exception as e:
            log.warning("원격 브리지 서버 시작 실패 (port=%s): %s", port, e)
            return

        self._server = srv
        self._active_port = port
        self._running = True

        def _serve():
            try:
                srv.serve_forever(poll_interval=0.25)
            except Exception:
                if self._running:
                    log.exception("원격 브리지 서버 루프 오류")

        self._thread = threading.Thread(target=_serve, name="champ-bridge", daemon=True)
        self._thread.start()
        log.info("원격 브리지 시작 (0.0.0.0:%s)", port)

    def broadcast_state(self):
        with self._clients_lock:
            if not self._clients:
                return
            dead = []
            payload = _encode_ws_text(
                json.dumps(
                    {"type": "state", "data": self._get_state_fn()},
                    ensure_ascii=False,
                )
            )
            for s in list(self._clients):
                try:
                    s.sendall(payload)
                except Exception:
                    dead.append(s)
            for s in dead:
                self._clients.discard(s)

    def stop(self):
        self._running = False
        self._active_port = None
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        with self._clients_lock:
            for s in list(self._clients):
                try:
                    s.close()
                except Exception:
                    pass
            self._clients.clear()


# ───────────────────────── LCU 엔진 ─────────────────────────


class Engine:
    """백그라운드에서 롤 클라이언트에 연결해 게임 단계/로비/밴픽 이벤트를 받고 원격 명령을 수행한다."""

    def __init__(self, cfg, notify):
        self.cfg = cfg
        self.notify = notify
        self.enabled = threading.Event()
        self.client_up = False
        self.state = "waiting_client"
        self.detail = ""
        self.accept_count = 0
        self.phase = "None"
        self.region = "KR"
        self.summoner = None
        self.lobby_session = None
        self.champ_session = None
        self.my_perks = None
        self.ddragon_version = None
        self.champions = []
        self.spells = {}
        self.runes = {}
        self._running = True
        self._session = None
        self._base = None
        self._ws = None
        self._lock = threading.Lock()
        self._rc_gen = 0
        self._last_err = None
        self.bridge = ChampSelectBridge(
            cfg, self.get_remote_snapshot, self.execute_remote_action
        )
        threading.Thread(target=self._load_assets_bg, name="ddragon", daemon=True).start()
        threading.Thread(target=self._loop, name="engine", daemon=True).start()

    def _load_assets_bg(self):
        ver, champs, spells, runes = fetch_ddragon_assets()
        if champs:
            self.ddragon_version = ver
            self.champions = champs
            self.spells = spells
            self.runes = runes
            self.bridge.broadcast_state()

    def _summarize_lobby(self):
        lob = self.lobby_session
        if not isinstance(lob, dict):
            return None
        game_cfg = lob.get("gameConfig") or {}
        local_mem = lob.get("localMember") or {}
        return {
            "queueId": game_cfg.get("queueId"),
            "gameMode": game_cfg.get("gameMode"),
            "isCustom": bool(game_cfg.get("isCustom", False)),
            "firstPosition": local_mem.get("firstPositionPreference") or "UNSELECTED",
            "secondPosition": local_mem.get("secondPositionPreference") or "UNSELECTED",
            "isLeader": bool(local_mem.get("isLeader", True)),
            "canStartActivity": bool(lob.get("canStartActivity", True)),
        }

    def _summarize_my_perks(self):
        p = self.my_perks
        if not isinstance(p, dict):
            return None
        primary_id = p.get("primaryStyleId")
        sub_id = p.get("subStyleId")
        perk_ids = p.get("selectedPerkIds") or []
        return {
            "pageName": p.get("name") or "현재 룬 페이지",
            "primaryStyle": self.runes.get(int(primary_id)) if primary_id else None,
            "subStyle": self.runes.get(int(sub_id)) if sub_id else None,
            "perks": [
                self.runes.get(int(pid)) or {"id": int(pid), "name": f"룬 #{pid}", "icon": ""}
                for pid in perk_ids
                if pid
            ],
        }

    def _summarize_champ_select(self):
        cs = self.champ_session
        if not isinstance(cs, dict) or self.phase != "ChampSelect":
            return None

        my_cell = cs.get("localPlayerCellId")
        champ_lookup = {c["id"]: c for c in self.champions}
        my_team_cells = {
            s.get("cellId") for s in (cs.get("myTeam") or []) if s.get("cellId") is not None
        }
        their_team_cells = {
            s.get("cellId") for s in (cs.get("theirTeam") or []) if s.get("cellId") is not None
        }

        my_bans = []
        their_bans = []
        ban_by_cell = {}

        for group in cs.get("actions") or []:
            for act in group or []:
                if act.get("type") == "ban":
                    cid = int(act.get("championId") or 0)
                    actor = act.get("actorCellId")
                    completed = bool(act.get("completed"))
                    in_prog = bool(act.get("isInProgress"))
                    if cid > 0 and (completed or in_prog):
                        info = champ_lookup.get(cid)
                        entry = {
                            "championId": cid,
                            "name": info["name"] if info else f"챔피언 #{cid}",
                            "icon": info["icon"] if info else "",
                            "completed": completed,
                        }
                        if actor in my_team_cells:
                            my_bans.append(entry)
                        elif actor in their_team_cells:
                            their_bans.append(entry)
                        if actor is not None:
                            ban_by_cell[actor] = entry

        def enrich_team(slots):
            out = []
            for s in slots or []:
                cid = int(s.get("championId") or 0)
                intent_id = int(s.get("championPickIntent") or 0)
                c_info = champ_lookup.get(cid)
                i_info = champ_lookup.get(intent_id)
                sp1_id = int(s.get("spell1Id") or 0)
                sp2_id = int(s.get("spell2Id") or 0)
                cell = s.get("cellId")
                out.append({
                    "cellId": cell,
                    "championId": cid,
                    "championName": c_info["name"] if c_info else "",
                    "championIcon": c_info["icon"] if c_info else "",
                    "intentChampionId": intent_id,
                    "intentChampionName": i_info["name"] if i_info else "",
                    "assignedPosition": s.get("assignedPosition") or "",
                    "spell1": self.spells.get(sp1_id) if sp1_id else None,
                    "spell2": self.spells.get(sp2_id) if sp2_id else None,
                    "ban": ban_by_cell.get(cell),
                })
            return out

        timer_raw = cs.get("timer") or {}
        remaining_ms = timer_raw.get("adjustedTimeLeftInPhase")
        if remaining_ms is None:
            remaining_ms = timer_raw.get("timeLeftInPhase")

        return {
            "localPlayerCellId": my_cell,
            "timer": {
                "phase": timer_raw.get("phase") or "",
                "timeLeftInPhase": remaining_ms,
            },
            "myTeam": enrich_team(cs.get("myTeam")),
            "theirTeam": enrich_team(cs.get("theirTeam")),
            "myBans": my_bans,
            "theirBans": their_bans,
            "actions": cs.get("actions") or [],
            "myPerks": self._summarize_my_perks(),
        }

    def get_remote_snapshot(self):
        return {
            "app_version": __version__,
            "client_up": self.client_up,
            "auto_accept_enabled": self.enabled.is_set(),
            "phase": self.phase,
            "phase_label": PHASE_LABEL.get(self.phase, self.phase),
            "region": self.region,
            "summoner": (
                {"name": self.summoner[0], "tag": self.summoner[1]}
                if self.summoner
                else None
            ),
            "queue_modes": QUEUE_MODES,
            "lobby": self._summarize_lobby(),
            "champ_select": self._summarize_champ_select(),
            "ddragon_version": self.ddragon_version,
            "champions": self.champions,
        }

    def execute_remote_action(self, payload):
        if not isinstance(payload, dict):
            return False, "잘못된 요청 형식이에요"

        kind = payload.get("kind") or (
            "champ_select" if "actionId" in payload else "lobby"
        )

        if kind == "auto_accept":
            want = bool(payload.get("enabled", True))
            self.notify(("set_enabled", want))
            return True, "자동수락 ON" if want else "자동수락 OFF"

        if not self.client_up or self._session is None or not self._base:
            return False, "롤 클라이언트에 연결되어 있지 않아요"

        if kind == "lobby":
            return self._execute_lobby_action(payload)
        if kind == "champ_select":
            return self._execute_champ_action(payload)
        return False, f"지원하지 않는 명령이에요: {kind}"

    def _execute_lobby_action(self, payload):
        op = payload.get("op")
        s, base = self._session, self._base

        try:
            if op == "create_lobby":
                try:
                    queue_id = int(payload.get("queueId"))
                except (TypeError, ValueError):
                    return False, "올바른 큐 모드 ID가 아니에요"

                if self.phase in ("ChampSelect", "GameStart", "InProgress", "ReadyCheck"):
                    return False, f"현재 단계({PHASE_LABEL.get(self.phase, self.phase)})에서는 방을 바꿀 수 없어요"

                if self.phase == "Matchmaking":
                    s.delete(f"{base}/lol-lobby/v2/lobby/matchmaking/search", timeout=3)

                r = s.post(
                    f"{base}/lol-lobby/v2/lobby",
                    json={"queueId": queue_id},
                    timeout=4,
                )
                if r.status_code in (200, 201, 204):
                    self._refresh_lobby_session()
                    first = payload.get("firstPosition")
                    second = payload.get("secondPosition")
                    if first and second:
                        self._apply_positions(first, second)
                    return True, "로비를 생성했어요"
                return False, f"로비 생성 실패 ({r.status_code})"

            if op == "set_position":
                first = str(payload.get("firstPosition") or "FILL").upper()
                second = str(payload.get("secondPosition") or "UNSELECTED").upper()
                return self._apply_positions(first, second)

            if op == "start_queue":
                if self.phase == "Matchmaking":
                    return True, "이미 큐가 돌아가고 있어요"
                if self.phase != "Lobby":
                    queue_id = payload.get("queueId")
                    if queue_id is not None:
                        cr = s.post(
                            f"{base}/lol-lobby/v2/lobby",
                            json={"queueId": int(queue_id)},
                            timeout=4,
                        )
                        if cr.status_code not in (200, 201, 204):
                            return False, f"로비 생성 실패 ({cr.status_code})"
                        self._refresh_lobby_session()
                    else:
                        return False, "먼저 게임 모드를 선택해 주세요"

                first = payload.get("firstPosition")
                second = payload.get("secondPosition")
                if first and second:
                    self._apply_positions(first, second)

                r = s.post(f"{base}/lol-lobby/v2/lobby/matchmaking/search", timeout=4)
                if r.status_code in (200, 204):
                    self._refresh_lobby_session()
                    return True, "매칭(큐)을 시작했어요"
                err_txt = ""
                try:
                    err_txt = r.json().get("message", "")
                except Exception:
                    pass
                return False, f"큐 시작 실패 ({r.status_code}) {err_txt}".strip()

            if op == "stop_queue":
                r = s.delete(f"{base}/lol-lobby/v2/lobby/matchmaking/search", timeout=4)
                if r.status_code in (200, 204):
                    self._refresh_lobby_session()
                    return True, "매칭(큐)을 취소했어요"
                return False, f"큐 취소 실패 ({r.status_code})"

            return False, f"알 수 없는 로비 명령: {op}"
        except Exception as e:
            log.warning("로비/큐 명령 실패 (%s): %s", op, e)
            return False, "LCU 로비 요청에 실패했어요"

    def _apply_positions(self, first, second):
        s, base = self._session, self._base
        f_pos = str(first).upper()
        s_pos = str(second).upper()
        if f_pos not in VALID_POSITIONS or s_pos not in VALID_POSITIONS:
            return False, "올바르지 않은 포지션 값이에요"
        if f_pos != "FILL" and f_pos == s_pos:
            s_pos = "FILL"
        try:
            r = s.put(
                f"{base}/lol-lobby/v2/lobby/members/localMember/position-preferences",
                json={
                    "firstPreference": f_pos,
                    "secondPreference": s_pos,
                },
                timeout=3,
            )
            if r.status_code in (200, 201, 204):
                self._refresh_lobby_session()
                return True, "포지션을 변경했어요"
            return False, f"포지션 설정 실패 ({r.status_code})"
        except Exception as e:
            log.warning("포지션 설정 오류: %s", e)
            return False, "포지션 요청에 실패했어요"

    def _execute_champ_action(self, payload):
        if self.phase != "ChampSelect":
            return False, "현재 챔피언 선택(밴픽) 단계가 아니에요"

        action_id = payload.get("actionId")
        champ_id = payload.get("championId")
        complete = bool(payload.get("complete", False))

        if action_id is None:
            return False, "actionId가 필요해요"

        body = {"completed": complete}
        if champ_id is not None:
            try:
                body["championId"] = int(champ_id)
            except (TypeError, ValueError):
                return False, "championId가 올바르지 않아요"

        try:
            r = self._session.patch(
                f"{self._base}/lol-champ-select/v1/session/actions/{int(action_id)}",
                json=body,
                timeout=3,
            )
            if r.status_code in (200, 204):
                self._refresh_champ_session()
                return True, "확정됨" if complete else "선택됨"
            return False, f"LCU 응답 오류 ({r.status_code})"
        except Exception as e:
            log.warning("밴픽 액션 실패: %s", e)
            return False, "LCU 요청에 실패했어요"

    def _refresh_lobby_session(self):
        s, base = self._session, self._base
        if s is None or not base:
            return
        try:
            r = s.get(f"{base}/lol-lobby/v2/lobby", timeout=3)
            if r.ok:
                self.lobby_session = r.json()
            elif r.status_code == 404:
                self.lobby_session = None
            self.bridge.broadcast_state()
        except Exception:
            pass

    def _refresh_my_perks(self):
        s, base = self._session, self._base
        if s is None or not base:
            return
        try:
            r = s.get(f"{base}/lol-perks/v1/currentpage", timeout=3)
            if r.ok:
                self.my_perks = r.json()
                self.bridge.broadcast_state()
        except Exception:
            pass

    def _refresh_champ_session(self):
        s, base = self._session, self._base
        if s is None or not base:
            return
        try:
            r = s.get(f"{base}/lol-champ-select/v1/session", timeout=3)
            if r.ok:
                self.champ_session = r.json()
                self._refresh_my_perks()
                self.bridge.broadcast_state()
                self.notify("champ_select")
        except Exception:
            pass

    def stop(self):
        self._running = False
        self._cancel_ready()
        self.bridge.stop()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def kick(self):
        if self.enabled.is_set() and self.phase == "ReadyCheck" and self._session:
            self._start_ready_worker()

    def _sleep(self, sec):
        end = time.time() + sec
        while self._running and time.time() < end:
            time.sleep(0.1)

    def _drop(self):
        self._cancel_ready()
        self._session = None
        self._ws = None
        self.summoner = None
        self.lobby_session = None
        self.champ_session = None
        self.my_perks = None
        self.phase = "None"
        self.bridge.broadcast_state()

    def _loop(self):
        while self._running:
            try:
                creds = find_credentials(self.cfg.get("lol_path", ""))
            except Exception:
                log.exception("클라이언트 탐색 실패")
                creds = None
            if creds is None:
                if self.client_up:
                    self.client_up = False
                    log.info("롤 클라이언트 종료 감지")
                    self.notify("client_closed")
                self.state = "waiting_client"
                self._sleep(2)
                continue

            port, password, _pid = creds
            s = requests.Session()
            s.auth = ("riot", password)
            s.verify = False
            self._session = s
            self._base = f"https://127.0.0.1:{port}"
            self._pw = password
            self._port = port
            self.state = "connecting"
            if not self.client_up:
                self.client_up = True
                log.info("롤 클라이언트 감지 (port=%s)", port)
                self.notify("client_opened")
            try:
                self._run_ws()
            except Exception:
                log.exception("WebSocket 오류")
            self._drop()
            self._sleep(1)

    def _run_ws(self):
        auth = base64.b64encode(f"riot:{self._pw}".encode()).decode()
        ws = websocket.WebSocketApp(
            f"wss://127.0.0.1:{self._port}/",
            header=[f"Authorization: Basic {auth}"],
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws = ws
        ws.run_forever(
            sslopt={"cert_reqs": ssl.CERT_NONE, "check_hostname": False},
            ping_interval=20,
            ping_timeout=10,
            suppress_origin=True,
        )

    def _on_open(self, ws):
        log.info("LCU WebSocket 연결됨")
        self._last_err = None
        for ev in (
            "OnJsonApiEvent_lol-gameflow_v1_gameflow-phase",
            "OnJsonApiEvent_lol-summoner_v1_current-summoner",
            "OnJsonApiEvent_lol-lobby_v2_lobby",
            "OnJsonApiEvent_lol-champ-select_v1_session",
            "OnJsonApiEvent_lol-perks_v1_currentpage",
        ):
            ws.send(json.dumps([5, ev]))
        threading.Thread(target=self._bootstrap, name="bootstrap", daemon=True).start()

    def _on_error(self, ws, error):
        msg = str(error)
        if msg != self._last_err:
            self._last_err = msg
            log.warning("WebSocket 오류: %s", msg)

    def _on_close(self, ws, code, reason):
        log.info("LCU WebSocket 종료 (%s)", code)

    def _bootstrap(self):
        s, base = self._session, self._base
        if s is None:
            return
        self.region = current_region(s, base)
        try:
            r = s.get(f"{base}/lol-gameflow/v1/gameflow-phase", timeout=3)
            if r.ok:
                self._on_phase(str(r.json()))
        except Exception:
            log.warning("초기 gameflow-phase 조회 실패", exc_info=True)
        self._refresh_lobby_session()
        self._refresh_my_perks()
        for _ in range(20):
            if self._session is not s or self.summoner:
                break
            self.summoner = current_summoner(s, base)
            if self.summoner:
                break
            time.sleep(3)
        self.bridge.broadcast_state()

    def _on_message(self, ws, message):
        if not message:
            return
        try:
            data = json.loads(message)
        except ValueError:
            return
        if not (isinstance(data, list) and len(data) >= 3 and data[0] == 8):
            return
        payload = data[2] or {}
        uri = payload.get("uri", "")
        deleted = payload.get("eventType") == "Delete"
        if uri == "/lol-gameflow/v1/gameflow-phase":
            self._on_phase("None" if deleted else str(payload.get("data")))
        elif uri == "/lol-summoner/v1/current-summoner":
            self.summoner = None if deleted else parse_summoner(payload.get("data"))
            self.bridge.broadcast_state()
        elif uri == "/lol-lobby/v2/lobby":
            self.lobby_session = None if deleted else payload.get("data")
            self.bridge.broadcast_state()
        elif uri == "/lol-champ-select/v1/session":
            self.champ_session = None if deleted else payload.get("data")
            self.bridge.broadcast_state()
            self.notify("champ_select")
        elif uri == "/lol-perks/v1/currentpage":
            self.my_perks = None if deleted else payload.get("data")
            self.bridge.broadcast_state()

    def _on_phase(self, phase):
        prev, self.phase = self.phase, phase
        if prev != phase:
            log.info("gameflow: %s → %s", prev, phase)
        if phase != "ChampSelect":
            self.champ_session = None
        elif self.champ_session is None:
            threading.Thread(target=self._refresh_champ_session, daemon=True).start()

        if phase in ("Lobby", "Matchmaking") and self.lobby_session is None:
            threading.Thread(target=self._refresh_lobby_session, daemon=True).start()

        if phase == "ReadyCheck":
            if self.enabled.is_set():
                self._start_ready_worker()
            self.bridge.broadcast_state()
            return
        self._cancel_ready()
        self.state = "idle"
        self.detail = PHASE_LABEL.get(phase, phase)
        self.bridge.broadcast_state()

    def _start_ready_worker(self):
        with self._lock:
            self._rc_gen += 1
            gen = self._rc_gen
        threading.Thread(
            target=self._ready_worker, args=(gen,), name="ready", daemon=True
        ).start()

    def _cancel_ready(self):
        with self._lock:
            self._rc_gen += 1

    def _alive(self, gen):
        return (
            self._running
            and gen == self._rc_gen
            and self.enabled.is_set()
            and self.phase == "ReadyCheck"
        )

    def _ready_worker(self, gen):
        start = time.time()
        log.info("수락창 감지 (대기 %.1f초)", float(self.cfg["delay"]))
        while self._alive(gen):
            remaining = min(float(self.cfg["delay"]), MAX_DELAY) - (time.time() - start)
            if remaining <= 0:
                break
            self.state = "countdown"
            self.detail = f"{remaining:.1f}"
            time.sleep(min(0.05, remaining))

        attempts = 0
        while self._alive(gen) and attempts < 12:
            attempts += 1
            result = self._try_accept()
            if result == "ok":
                self.accept_count += 1
                self.state, self.detail = "accepted", ""
                log.info("수락 완료 (시도 %d회)", attempts)
                self.notify("accepted")
                return
            if result == "already":
                self.state, self.detail = "accepted", "직접 응답함"
                log.info("이미 직접 응답함")
                return
            time.sleep(0.3)
        if self._alive(gen):
            log.error("수락 실패 (재시도 %d회 모두 실패)", attempts)
            self.state, self.detail = "idle", "수락 실패 — 직접 눌러주세요"

    def _try_accept(self):
        s, base = self._session, self._base
        if s is None:
            return "fail"
        try:
            rc = s.get(f"{base}/lol-matchmaking/v1/ready-check", timeout=3)
            if rc.ok and rc.json().get("playerResponse") not in (None, "None"):
                return "already"
        except Exception as e:
            log.warning("ready-check 조회 실패: %s", e)
        try:
            r = s.post(f"{base}/lol-matchmaking/v1/ready-check/accept", timeout=3)
            if r.status_code in (200, 204):
                return "ok"
            log.warning("accept 응답 이상: %s %s", r.status_code, r.text[:200])
        except Exception as e:
            log.warning("accept 요청 실패: %s", e)
        return "fail"


# ───────────────────────── GUI ─────────────────────────

BG = "#0d0f14"
CARD = "#161a22"
CARD2 = "#1e2330"
CARD2_H = "#2a3042"
BORDER = "#262c3b"
TEXT = "#eef0f6"
GRAY = "#8a93a6"
ACCENT = "#5b8cff"
ACCENT_D = "#4a76e0"
GREEN = "#34d399"
GREEN_D = "#10b981"
RED = "#f0616d"
RED_D = "#d94a56"
YELLOW = "#fbbf24"
BLUE = ACCENT


def font(size, bold=False):
    return ctk.CTkFont(
        family="Malgun Gothic", size=size, weight="bold" if bold else "normal"
    )


def make_tray_image(on):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    color = (52, 211, 153, 255) if on else (240, 97, 109, 255)
    d.rounded_rectangle((4, 4, 60, 60), radius=16, fill=color)
    d.line((18, 34, 28, 44), fill="white", width=6)
    d.line((28, 44, 46, 22), fill="white", width=6)
    return img


class App:
    def __init__(self, start_hidden=False):
        self.cfg = Config()
        self.q = queue.Queue()
        self.engine = Engine(self.cfg, lambda name: self.q.put(name))
        self.hotkeys = HotkeyManager(lambda: self.q.put(self.toggle))
        self._vars = []
        self._last = {}
        self._qr_img_ref = None
        self.update_info = None
        self._update_busy = False
        self._local_ip = get_local_ip()

        set_windows_app_id()
        ctk.set_appearance_mode("dark")
        self.root = ctk.CTk()
        apply_window_icon(self.root, "icon.ico")
        self.root.report_callback_exception = (
            lambda t, v, tb: log.error("UI 콜백 예외", exc_info=(t, v, tb))
        )
        self._build()

        self.tray = pystray.Icon(
            "queue_accepter",
            make_tray_image(False),
            APP_NAME,
            pystray.Menu(
                pystray.MenuItem(
                    "열기", lambda i, it: self.q.put(self.show), default=True
                ),
                pystray.MenuItem(
                    lambda it: "OFF로 전환"
                    if self.engine.enabled.is_set()
                    else "ON으로 전환",
                    lambda i, it: self.q.put(self.toggle),
                ),
                pystray.MenuItem("전적 검색", pystray.Menu(*self._site_menu_items())),
                pystray.MenuItem("종료", lambda i, it: self.q.put(self.quit)),
            ),
        )
        self.tray.run_detached()

        self.register_hotkey()
        if self.cfg["startup"]:
            set_startup(True)

        self.engine.bridge.start()
        self._refresh_remote_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Unmap>", self.on_unmap)
        if start_hidden:
            self.root.after(100, self.hide)

        if self.cfg["auto_update_check"]:
            self.root.after(4000, self._periodic_update_check)
        self.tick()
        log.info("%s v%s 시작", APP_NAME, __version__)

    def _site_menu_items(self):
        def make(key):
            return lambda i, it: self.q.put(lambda: self.open_site(key))

        return [pystray.MenuItem(SITES[k]["label"], make(k)) for k in SITE_ORDER]

    def _make_qr_ctk_image(self, data_str, size=148):
        try:
            import qrcode
        except ImportError:
            return None
        try:
            qr = qrcode.QRCode(
                version=None,
                error_correction=qrcode.constants.ERROR_CORRECT_M,
                box_size=6,
                border=2,
            )
            qr.add_data(data_str)
            qr.make(fit=True)
            pil_img = qr.make_image(fill_color="#0d0f14", back_color="#eef0f6").convert("RGBA")
            pil_img = pil_img.resize((size, size), Image.Resampling.NEAREST)
            return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(size, size))
        except Exception:
            log.exception("QR코드 생성 실패")
            return None

    def _card(self, parent, pady=(0, 12)):
        card = ctk.CTkFrame(
            parent, fg_color=CARD, corner_radius=18, border_width=1, border_color=BORDER
        )
        card.pack(fill="x", padx=4, pady=pady)
        return card

    def _title(self, parent, text, pady=(16, 4)):
        ctk.CTkLabel(parent, text=text, font=font(14, True), text_color=TEXT).pack(
            anchor="w", padx=18, pady=pady
        )

    def _btn(self, parent, text, command, primary=False, width=110):
        return ctk.CTkButton(
            parent,
            text=text,
            width=width,
            height=34,
            corner_radius=10,
            font=font(12, True),
            fg_color=ACCENT if primary else CARD2,
            hover_color=ACCENT_D if primary else CARD2_H,
            border_width=0 if primary else 1,
            border_color=BORDER,
            text_color="white" if primary else TEXT,
            command=command,
        )

    def _build(self):
        r = self.root
        r.title(f"{APP_NAME}")
        r.geometry("430x800")
        r.resizable(False, False)
        r.configure(fg_color=BG)
        r.attributes("-topmost", bool(self.cfg["topmost"]))

        r.after(250, lambda: apply_window_icon(r, "icon.ico"))

        self.head = ctk.CTkFrame(r, fg_color="transparent")
        self.head.pack(fill="x", padx=24, pady=(22, 8))
        left = ctk.CTkFrame(self.head, fg_color="transparent")
        left.pack(side="left")
        ctk.CTkLabel(
            left, text=APP_NAME, font=font(22, True), text_color=TEXT
        ).pack(anchor="w")
        self.summoner_label = ctk.CTkLabel(
            left, text="롤 클라이언트 대기 중", font=font(12), text_color=GRAY
        )
        self.summoner_label.pack(anchor="w", pady=(1, 0))
        self.conn_label = ctk.CTkLabel(
            self.head,
            text="● 대기 중",
            font=font(12, True),
            text_color=YELLOW,
            fg_color=CARD,
            corner_radius=14,
            height=30,
            width=104,
        )
        self.conn_label.pack(side="right")

        self.update_bar = ctk.CTkFrame(
            r, fg_color="#17233f", corner_radius=14, border_width=1, border_color=ACCENT
        )
        self.update_label = ctk.CTkLabel(
            self.update_bar, text="", font=font(12, True), text_color=TEXT
        )
        self.update_label.pack(side="left", padx=(14, 6), pady=10)
        self.update_btn = ctk.CTkButton(
            self.update_bar,
            text="업데이트",
            width=90,
            height=30,
            corner_radius=9,
            font=font(12, True),
            fg_color=ACCENT,
            hover_color=ACCENT_D,
            command=self.start_update,
        )
        self.update_btn.pack(side="right", padx=10, pady=8)
        self.update_progress = ctk.CTkProgressBar(
            r, height=6, progress_color=ACCENT, fg_color=CARD2
        )

        tabs = ctk.CTkTabview(
            r,
            fg_color=BG,
            corner_radius=16,
            segmented_button_fg_color=CARD,
            segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_D,
            segmented_button_unselected_color=CARD,
            segmented_button_unselected_hover_color=CARD2,
            text_color=TEXT,
        )
        tabs.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        try:
            tabs._segmented_button.configure(font=font(13, True), height=34)
        except Exception:
            pass
        self._build_main(tabs.add("메인"))
        self._build_remote(tabs.add("원격 밴픽"))
        self._build_settings(tabs.add("설정"))
        self._build_info(tabs.add("정보"))

    def _build_main(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        card = self._card(body)
        self.toggle_btn = ctk.CTkButton(
            card,
            text="OFF",
            height=96,
            corner_radius=22,
            font=font(40, True),
            fg_color=RED,
            hover_color=RED_D,
            command=self.toggle,
        )
        self.toggle_btn.pack(fill="x", padx=18, pady=(18, 12))
        self.status_label = ctk.CTkLabel(
            card,
            text="꺼져 있음",
            font=font(14, True),
            text_color=GRAY,
            fg_color=CARD2,
            corner_radius=14,
            height=36,
        )
        self.status_label.pack(fill="x", padx=18)
        self.count_label = ctk.CTkLabel(
            card, text="이번 실행 수락 0회", font=font(12), text_color=GRAY
        )
        self.count_label.pack(pady=(10, 16))

        card = self._card(body)
        self._title(card, "전적 검색", pady=(16, 8))
        grid = ctk.CTkFrame(card, fg_color="transparent")
        grid.pack(fill="x", padx=18)
        for i, key in enumerate(SITE_ORDER):
            grid.grid_columnconfigure(i, weight=1, uniform="site")
            ctk.CTkButton(
                grid,
                text=SITES[key]["label"],
                height=42,
                corner_radius=12,
                font=font(13, True),
                fg_color=CARD2,
                hover_color=CARD2_H,
                text_color=SITES[key]["color"],
                border_width=1,
                border_color=BORDER,
                command=lambda k=key: self.open_site(k),
            ).grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
        self.site_hint = ctk.CTkLabel(
            card, text="", font=font(11), text_color=GRAY, wraplength=330, justify="left"
        )
        self.site_hint.pack(anchor="w", padx=18, pady=(8, 16))

        card = self._card(body)
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=18, pady=(16, 0))
        ctk.CTkLabel(
            row, text="수락 대기 시간", font=font(14, True), text_color=TEXT
        ).pack(side="left")
        self.delay_label = ctk.CTkLabel(
            row, text="", font=font(14, True), text_color=ACCENT
        )
        self.delay_label.pack(side="right")

        self.delay_slider = ctk.CTkSlider(
            card,
            from_=0,
            to=MAX_DELAY,
            number_of_steps=int(MAX_DELAY * 2),
            command=self.on_delay,
            progress_color=ACCENT,
            button_color=ACCENT,
            button_hover_color="#7ba2ff",
            fg_color=CARD2,
        )
        self.delay_slider.set(float(self.cfg["delay"]))
        self.delay_slider.pack(fill="x", padx=18, pady=(10, 4))
        ctk.CTkLabel(
            card,
            text="0초 = 즉시 수락 · 수락창이 약 10초라 최대 7초까지만 지연돼요",
            font=font(11),
            text_color=GRAY,
            wraplength=330,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 12))
        self.on_delay(self.cfg["delay"], save=False)

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=18, pady=(2, 4))
        ctk.CTkLabel(
            row, text="ON/OFF 단축키", font=font(14, True), text_color=TEXT
        ).pack(side="left")
        self.hotkey_menu = ctk.CTkOptionMenu(
            row,
            values=[f"F{i}" for i in range(6, 13)],
            width=96,
            height=32,
            corner_radius=10,
            fg_color=CARD2,
            button_color=CARD2_H,
            button_hover_color="#3a4156",
            font=font(13),
            dropdown_font=font(13),
            command=self.on_hotkey,
        )
        self.hotkey_menu.set(str(self.cfg["hotkey"]).upper())
        self.hotkey_menu.pack(side="right")
        self.hotkey_hint = ctk.CTkLabel(
            card, text="", font=font(11), text_color=RED, wraplength=330, justify="left"
        )
        self.hotkey_hint.pack(anchor="w", padx=18, pady=(0, 14))

    def _build_remote(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        card = self._card(body)
        self._title(card, "모바일 앱 연결 정보", pady=(14, 4))
        self._switch(
            card,
            "원격 밴픽 브리지 서버 사용",
            "remote_enabled",
            lambda v: self._toggle_remote_bridge(v),
        )
        self.remote_addr_label = ctk.CTkLabel(
            card, text="", font=font(12, True), text_color=ACCENT, wraplength=330, justify="left"
        )
        self.remote_addr_label.pack(anchor="w", padx=18, pady=(8, 2))
        self.remote_ws_label = ctk.CTkLabel(
            card, text="", font=font(11), text_color=GRAY, wraplength=330, justify="left"
        )
        self.remote_ws_label.pack(anchor="w", padx=18, pady=(0, 6))

        qr_box = ctk.CTkFrame(
            card, fg_color=CARD2, corner_radius=14, border_width=1, border_color=BORDER
        )
        qr_box.pack(padx=18, pady=(4, 8))
        self.qr_image_label = ctk.CTkLabel(
            qr_box, text="", width=156, height=156, font=font(12, True), text_color=GRAY
        )
        self.qr_image_label.pack(padx=10, pady=(10, 4))
        self.qr_caption_label = ctk.CTkLabel(
            qr_box,
            text="QR 패키지가 없으면: pip install qrcode[pil]",
            font=font(10),
            text_color=GRAY,
            wraplength=260,
            justify="center",
        )
        self.qr_caption_label.pack(padx=10, pady=(0, 8))

        self.remote_clients_label = ctk.CTkLabel(
            card, text="접속 중인 기기: 0대", font=font(12), text_color=TEXT
        )
        self.remote_clients_label.pack(anchor="w", padx=18, pady=(2, 10))

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(anchor="w", padx=18, pady=(0, 14))
        self._btn(btns, "주소 복사", self.copy_remote_info, primary=True, width=105).pack(
            side="left"
        )
        self._btn(btns, "IP 새로고침", self.refresh_local_ip, width=105).pack(
            side="left", padx=(8, 0)
        )

        card2 = self._card(body)
        self._title(card2, "접속 PIN 및 포트", pady=(14, 4))
        ctk.CTkLabel(
            card2,
            text="안드로이드·iOS 앱에서 큐 돌리기, 모드/포지션 선택, 밴픽 현황/룬·스펠 확인, 챔피언 선택과 확정을 제어할 수 있어요.",
            font=font(11),
            text_color=GRAY,
            wraplength=330,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 8))

        pin_row = ctk.CTkFrame(card2, fg_color="transparent")
        pin_row.pack(fill="x", padx=18, pady=(0, 8))
        ctk.CTkLabel(pin_row, text="접속 PIN", font=font(12), text_color=TEXT).pack(side="left")
        self.pin_entry = ctk.CTkEntry(
            pin_row, width=120, height=32, fg_color=CARD2, border_color=BORDER, text_color=TEXT
        )
        self.pin_entry.insert(0, str(self.cfg.get("remote_pin", "")))
        self.pin_entry.pack(side="right")

        port_row = ctk.CTkFrame(card2, fg_color="transparent")
        port_row.pack(fill="x", padx=18, pady=(0, 10))
        ctk.CTkLabel(port_row, text="포트 번호", font=font(12), text_color=TEXT).pack(side="left")
        self.port_entry = ctk.CTkEntry(
            port_row, width=120, height=32, fg_color=CARD2, border_color=BORDER, text_color=TEXT
        )
        self.port_entry.insert(0, str(self.cfg.get("remote_port", DEFAULT_REMOTE_PORT)))
        self.port_entry.pack(side="right")

        self.remote_save_hint = ctk.CTkLabel(
            card2, text="", font=font(11), text_color=GREEN, wraplength=330, justify="left"
        )
        self.remote_save_hint.pack(anchor="w", padx=18, pady=(0, 6))
        self._btn(
            card2, "원격 설정 저장 및 재시작", self.save_remote_settings, primary=True, width=165
        ).pack(anchor="w", padx=18, pady=(0, 14))

    def _build_settings(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        card = self._card(body)
        self._title(card, "알림", pady=(14, 4))
        self._switch(card, "수락 시 알림음", "sound")
        self._switch(card, "수락 시 토스트 알림", "toast")
        self._btn(card, "알림 테스트", self.test_alert).pack(
            anchor="w", padx=18, pady=(6, 14)
        )

        card = self._card(body)
        self._title(card, "롤 설치 경로", pady=(14, 2))
        self.path_label = ctk.CTkLabel(
            card, text="", font=font(12), text_color=TEXT, wraplength=330, justify="left"
        )
        self.path_label.pack(anchor="w", padx=18, pady=(2, 2))
        self.path_hint = ctk.CTkLabel(
            card, text="", font=font(11), text_color=GRAY, wraplength=330, justify="left"
        )
        self.path_hint.pack(anchor="w", padx=18, pady=(0, 6))
        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(anchor="w", padx=18, pady=(0, 14))
        self._btn(btns, "폴더 선택", self.choose_path, primary=True, width=100).pack(
            side="left"
        )
        self._btn(btns, "자동 감지로", self.reset_path, width=100).pack(
            side="left", padx=(8, 0)
        )
        self.refresh_path_ui()

        card = self._card(body)
        self._title(card, "옵션", pady=(14, 4))
        self._switch(card, "롤 켜지면 자동 ON", "auto_on_client")
        self._switch(card, "롤 켜지면 창 띄우기", "show_on_client")
        self._switch(card, "롤 꺼지면 트레이로 숨기기", "hide_on_client_close")
        self._switch(card, "X 버튼 누르면 트레이로", "close_to_tray")
        self._switch(card, "윈도우 시작 시 자동 실행", "startup", set_startup)
        ctk.CTkLabel(
            card,
            text="롤과 함께 쓰려면 '윈도우 시작 시 자동 실행'을 켜 두세요. "
            "트레이에 상주하다가 롤이 켜지면 자동으로 동작해요.",
            font=font(11),
            text_color=GRAY,
            wraplength=330,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 6))
        self._switch(
            card,
            "항상 위에 표시",
            "topmost",
            lambda v: self.root.attributes("-topmost", v),
        )
        self._switch(card, "시작할 때 업데이트 확인", "auto_update_check")
        ctk.CTkLabel(card, text="", height=4).pack()

    def _build_info(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        card = self._card(body)
        self._title(card, "버전", pady=(14, 2))
        ctk.CTkLabel(
            card, text=f"{APP_NAME}  v{__version__}", font=font(13), text_color=TEXT
        ).pack(anchor="w", padx=18)
        self.update_status = ctk.CTkLabel(
            card, text="", font=font(11), text_color=GRAY, wraplength=330, justify="left"
        )
        self.update_status.pack(anchor="w", padx=18, pady=(4, 6))
        self._btn(card, "업데이트 확인", lambda: self.check_updates(manual=True), True).pack(
            anchor="w", padx=18, pady=(0, 14)
        )

        card = self._card(body)
        self._title(card, "문제 해결", pady=(14, 2))
        ctk.CTkLabel(
            card,
            text="동작이 이상하면 로그 파일(app.log)을 확인해 보세요.",
            font=font(11),
            text_color=GRAY,
            wraplength=330,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 6))
        self._btn(card, "로그 폴더 열기", lambda: open_folder(CONFIG_DIR), width=130).pack(
            anchor="w", padx=18, pady=(0, 14)
        )

        card = self._card(body)
        self._title(card, "안내", pady=(14, 4))
        ctk.CTkLabel(
            card,
            text=(
                f"{APP_NAME}은(는) 팬이 만든 비공식 프로그램이며 Riot Games가 "
                "보증하거나 후원하지 않습니다. 이 프로그램은 PC 안의 롤 클라이언트와만 "
                "통신하고 개인정보를 수집하지 않아요."
            ),
            font=font(11),
            text_color=GRAY,
            wraplength=330,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 14))

    def _switch(self, parent, text, key, extra=None):
        var = ctk.BooleanVar(value=bool(self.cfg[key]))
        self._vars.append(var)

        def cb():
            self.cfg[key] = var.get()
            self.cfg.save()
            if extra:
                extra(var.get())

        ctk.CTkSwitch(
            parent,
            text=text,
            variable=var,
            command=cb,
            progress_color=GREEN,
            button_color="#ffffff",
            fg_color=CARD2_H,
            font=font(13),
            text_color=TEXT,
        ).pack(anchor="w", padx=18, pady=7)

    # ---- 원격 브리지 UI 동작 ----
    def _toggle_remote_bridge(self, enabled):
        if enabled:
            self.engine.bridge.start()
        else:
            self.engine.bridge.stop()
        self._refresh_remote_ui()

    def refresh_local_ip(self):
        self._local_ip = get_local_ip()
        self._refresh_remote_ui()
        self.engine.bridge.broadcast_state()

    def save_remote_settings(self):
        pin_val = self.pin_entry.get().strip()
        port_raw = self.port_entry.get().strip()
        try:
            port_val = int(port_raw)
            if not (1024 <= port_val <= 65535):
                raise ValueError()
        except ValueError:
            self.remote_save_hint.configure(
                text="✖ 포트는 1024~65535 사이 숫자여야 해요", text_color=RED
            )
            return

        self.cfg["remote_pin"] = pin_val
        self.cfg["remote_port"] = port_val
        self.cfg.save()
        if self.cfg.get("remote_enabled", True):
            self.engine.bridge.start()
        self._refresh_remote_ui()
        self.remote_save_hint.configure(
            text="✔ 원격 설정을 저장하고 서버를 재시작했어요", text_color=GREEN
        )

    def copy_remote_info(self):
        port = self.engine.bridge.active_port or self.cfg.get("remote_port", DEFAULT_REMOTE_PORT)
        pin = self.cfg.get("remote_pin", "")
        text = f"http://{self._local_ip}:{port}" + (f" (PIN: {pin})" if pin else "")
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.remote_save_hint.configure(
                text=f"✔ 클립보드에 복사했어요: {text}", text_color=GREEN
            )
        except Exception:
            pass

    def _refresh_remote_ui(self):
        if not hasattr(self, "remote_addr_label"):
            return
        port = self.engine.bridge.active_port or self.cfg.get("remote_port", DEFAULT_REMOTE_PORT)
        pin = str(self.cfg.get("remote_pin", "")).strip()
        host_port = f"{self._local_ip}:{port}"
        ws_url = f"ws://{host_port}/ws" + (f"?pin={quote(pin, safe='')}" if pin else "")

        if self.cfg.get("remote_enabled", True) and self.engine.bridge.active_port:
            self.remote_addr_label.configure(
                text=f"HTTP: http://{host_port}   |   PIN: {pin or '없음'}"
            )
            self.remote_ws_label.configure(
                text=f"WebSocket: ws://{host_port}/ws"
            )
            qr_payload = json.dumps(
                {"host": host_port, "pin": pin, "ws": ws_url}, ensure_ascii=False
            )
            qr_img = self._make_qr_ctk_image(qr_payload)
            if qr_img is not None:
                self._qr_img_ref = qr_img
                self.qr_image_label.configure(image=qr_img, text="")
                self.qr_caption_label.configure(text=f"{host_port} · PIN {pin or '없음'}")
            else:
                self._qr_img_ref = None
                self.qr_image_label.configure(image=None, text="QR 미설치")
                self.qr_caption_label.configure(text="QR 표시: pip install qrcode[pil]")
        elif self.cfg.get("remote_enabled", True):
            self._qr_img_ref = None
            self.qr_image_label.configure(image=None, text="대기 중")
            self.qr_caption_label.configure(text="포트 바인딩 확인 중")
            self.remote_addr_label.configure(
                text=f"포트 {port} 바인딩 대기 중(다른 앱이 사용 중일 수 있어요)"
            )
            self.remote_ws_label.configure(text="")
        else:
            self._qr_img_ref = None
            self.qr_image_label.configure(image=None, text="OFF")
            self.qr_caption_label.configure(text="원격 서버 꺼짐")
            self.remote_addr_label.configure(text="원격 브리지 서버가 꺼져 있어요")
            self.remote_ws_label.configure(text="")

        self.remote_clients_label.configure(
            text=f"접속 중인 기기: {self.engine.bridge.client_count}대"
        )

    # ---- 동작 ----
    def on_delay(self, value, save=True):
        v = round(float(value) * 2) / 2
        self.cfg["delay"] = v
        self.delay_label.configure(text="즉시" if v == 0 else f"{v:.1f}초")
        if save:
            self.cfg.save()

    def on_hotkey(self, value):
        self.cfg["hotkey"] = value.lower()
        self.cfg.save()
        self.register_hotkey()

    def register_hotkey(self):
        ok, reason = self.hotkeys.register(self.cfg["hotkey"])
        self.hotkey_hint.configure(text="" if ok else reason)

    def set_enabled(self, value):
        was = self.engine.enabled.is_set()
        if value:
            self.engine.enabled.set()
        else:
            self.engine.enabled.clear()
        self.refresh_toggle()
        self.engine.bridge.broadcast_state()
        log.info("자동수락 %s", "ON" if value else "OFF")
        if value and not was:
            self.engine.kick()

    def toggle(self):
        self.set_enabled(not self.engine.enabled.is_set())

    def refresh_toggle(self):
        on = self.engine.enabled.is_set()
        self.toggle_btn.configure(
            text="ON" if on else "OFF",
            fg_color=GREEN if on else RED,
            hover_color=GREEN_D if on else RED_D,
        )
        try:
            self.tray.icon = make_tray_image(on)
            self.tray.update_menu()
        except Exception:
            pass

    def open_site(self, key):
        site = SITES[key]
        info = self.engine.summoner
        if info:
            url = site["profile"](self.engine.region, info[0], info[1])
        else:
            url = site["home"]
        log.info("전적 사이트 열기: %s", url)
        try:
            webbrowser.open(url, new=2)
        except Exception:
            log.exception("브라우저 열기 실패")
            self.toast("브라우저를 열지 못했어요")

    def alert(self, message):
        if self.cfg["sound"]:
            play_sound()
        if self.cfg["toast"]:
            try:
                self.tray.notify(message, APP_NAME)
            except Exception:
                pass

    def toast(self, message):
        if self.cfg["toast"]:
            try:
                self.tray.notify(message, APP_NAME)
            except Exception:
                pass

    def test_alert(self):
        self.alert("알림 테스트예요. 이렇게 알려드릴게요!")

    def refresh_path_ui(self):
        path = self.cfg["lol_path"]
        if path:
            ok = normalize_lol_dir(path) is not None
            self.path_label.configure(text=path)
            self.path_hint.configure(
                text="✔ 롤 클라이언트를 찾았어요" if ok else "✖ 이 폴더에서 롤을 찾을 수 없어요",
                text_color=GREEN if ok else RED,
            )
        else:
            self.path_label.configure(text="자동 감지")
            self.path_hint.configure(
                text="자동 감지가 안 될 때만 폴더를 직접 지정하세요. "
                "('League of Legends' 폴더)",
                text_color=GRAY,
            )

    def choose_path(self):
        initial = self.cfg["lol_path"] or r"C:\Riot Games"
        d = filedialog.askdirectory(
            title="League of Legends 폴더 선택",
            initialdir=initial if os.path.isdir(initial) else None,
        )
        if not d:
            return
        fixed = normalize_lol_dir(d)
        if fixed is None:
            self.path_label.configure(text=d)
            self.path_hint.configure(
                text="✖ 이 폴더에서 롤 클라이언트를 찾지 못했어요. "
                "'League of Legends' 폴더를 선택해 주세요.",
                text_color=RED,
            )
            return
        self.cfg["lol_path"] = fixed
        self.cfg.save()
        self.refresh_path_ui()

    def reset_path(self):
        self.cfg["lol_path"] = ""
        self.cfg.save()
        self.refresh_path_ui()

    # ---- 업데이트 ----
    def _periodic_update_check(self):
        if self.cfg["auto_update_check"]:
            self.check_updates(manual=False)
        self.root.after(6 * 3600 * 1000, self._periodic_update_check)

    def set_update_status(self, text):
        self.update_status.configure(text=text)

    def check_updates(self, manual=False):
        if not GITHUB_REPO:
            if manual:
                self.set_update_status(
                    "업데이트 저장소가 설정되지 않았어요 (코드 상단의 GITHUB_REPO)"
                )
            return
        if self._update_busy:
            return
        self._update_busy = True
        if manual:
            self.set_update_status("확인 중…")

        def work():
            info, err = None, None
            try:
                info = fetch_latest_release()
            except Exception as e:
                log.warning("업데이트 확인 실패: %s", e)
                err = str(e)
            self.q.put(lambda: self._on_update_checked(info, err, manual))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_update_checked(self, info, err, manual):
        self._update_busy = False
        if err:
            if manual:
                self.set_update_status("확인에 실패했어요. 인터넷 연결을 확인해 주세요.")
            return
        if info and info["newer"]:
            self.update_info = info
            frozen = getattr(sys, "frozen", False) and bool(info.get("url"))
            self.update_label.configure(text=f"새 버전 {info['version']}이(가) 나왔어요")
            self.update_btn.configure(
                text="업데이트" if frozen else "다운로드 페이지", state="normal"
            )
            self.update_bar.pack(fill="x", padx=24, pady=(0, 8), after=self.head)
            self.set_update_status(f"새 버전 {info['version']} 사용 가능")
            log.info("새 버전 발견: %s", info["version"])
        elif manual:
            self.set_update_status(f"최신 버전이에요 (v{__version__})")

    def start_update(self):
        info = self.update_info
        if not info or self._update_busy:
            return
        if not (getattr(sys, "frozen", False) and info.get("url")):
            webbrowser.open(info["page"], new=2)
            return
        self._update_busy = True
        self.update_btn.configure(state="disabled", text="받는 중…")
        self.update_progress.set(0)
        self.update_progress.pack(fill="x", padx=28, pady=(0, 8), after=self.update_bar)

        def work():
            try:
                path = download_update(
                    info["url"],
                    info.get("size"),
                    lambda p: self.q.put(lambda: self.update_progress.set(p)),
                )
                self.q.put(lambda: self._finish_update(path))
            except Exception as e:
                log.exception("업데이트 다운로드 실패")
                self.q.put(lambda: self._update_failed(str(e)))

        threading.Thread(target=work, name="update-dl", daemon=True).start()

    def _finish_update(self, path):
        try:
            log.info("업데이트 적용: %s", path)
            apply_update(path)
        except Exception:
            log.exception("업데이트 적용 실패")
            self._update_failed("적용 실패")
            return
        self.quit()

    def _update_failed(self, msg):
        self._update_busy = False
        self.update_progress.pack_forget()
        self.update_btn.configure(state="normal", text="다시 시도")
        self.set_update_status(f"업데이트 실패: {msg}")

    # ---- 창/트레이 ----
    def on_unmap(self, event):
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(50, self.hide)

    def hide(self):
        self.root.withdraw()

    def show(self, focus=True):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        if focus:
            self.root.focus_force()

    def on_close(self):
        if self.cfg["close_to_tray"]:
            self.hide()
        else:
            self.quit()

    def quit(self):
        log.info("종료")
        try:
            self.hotkeys.unregister()
        except Exception:
            pass
        self.engine.stop()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.destroy()

    # ---- 주기적 UI 갱신 ----
    def tick(self):
        try:
            while True:
                item = self.q.get_nowait()
                if callable(item):
                    item()
                elif isinstance(item, tuple) and item[0] == "set_enabled":
                    self.set_enabled(bool(item[1]))
                elif item == "client_opened":
                    if self.cfg["auto_on_client"]:
                        self.set_enabled(True)
                        self.toast("롤 클라이언트를 감지해서 자동수락을 켰어요")
                    else:
                        self.toast("롤 클라이언트를 감지했어요")
                    if self.cfg["show_on_client"]:
                        self.show(focus=False)
                elif item == "client_closed":
                    if self.cfg["hide_on_client_close"]:
                        self.hide()
                elif item == "accepted":
                    self.alert("매칭을 수락했어요!")
                elif item == "champ_select":
                    pass
        except queue.Empty:
            pass
        except Exception:
            log.exception("tick 처리 오류")

        try:
            self.update_status_ui()
            self._refresh_remote_ui()
        except Exception:
            log.exception("상태 갱신 오류")
        self.root.after(150, self.tick)

    def _set(self, key, widget, **kw):
        sig = tuple(sorted(kw.items()))
        if self._last.get(key) != sig:
            self._last[key] = sig
            widget.configure(**kw)

    def update_status_ui(self):
        e = self.engine
        if e.client_up:
            self._set("conn", self.conn_label, text="● 연결됨", text_color=GREEN)
        else:
            self._set("conn", self.conn_label, text="● 대기 중", text_color=YELLOW)

        if not e.enabled.is_set():
            text, color = ("꺼져 있음", GRAY)
        elif e.state == "waiting_client":
            text, color = ("롤 클라이언트를 기다리는 중…", YELLOW)
        elif e.state == "connecting":
            text, color = ("연결 중…", YELLOW)
        elif e.state == "countdown":
            text, color = (f"수락까지 {e.detail}초", BLUE)
        elif e.state == "accepted":
            text, color = ("✔ 수락 완료!" if not e.detail else e.detail, GREEN)
        elif e.state == "idle":
            text, color = (e.detail or "대기 중", TEXT)
        else:
            text, color = ("…", GRAY)
        self._set("status", self.status_label, text=text, text_color=color)
        self._set("count", self.count_label, text=f"이번 실행 수락 {e.accept_count}회")

        info = e.summoner
        if info:
            name, tag = info
            self._set(
                "summ", self.summoner_label,
                text=f"{name}#{tag}" if tag else name, text_color=TEXT,
            )
            hint = f"내 전적({e.region})을 기본 웹브라우저로 열어요"
        else:
            self._set(
                "summ", self.summoner_label,
                text="롤 클라이언트 대기 중" if not e.client_up else "로그인 정보 확인 중…",
                text_color=GRAY,
            )
            hint = "클라이언트에 로그인하면 내 전적으로 바로 열려요 (지금은 사이트 메인)"
        self._set("hint", self.site_hint, text=hint)

    def run(self):
        self.root.mainloop()


def main():
    setup_logging()
    holder = {}

    def _show():
        app = holder.get("app")
        if app:
            app.q.put(app.show)

    if not single_instance(_show):
        return

    app = App(start_hidden="--tray" in sys.argv)
    holder["app"] = app
    app.run()


if __name__ == "__main__":
    main()