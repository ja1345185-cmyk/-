"""
Queue Accepter  (LCU API 방식)

기능
- ON/OFF 토글, 전역 단축키(F6~F12, RegisterHotKey), 수락 대기 시간(0~7초)
- LCU WebSocket 이벤트 기반 감지 (폴링 X) + 수락 실패 시 자동 재시도
- 수락 시 알림음 + 윈도우 토스트, 롤 설치 경로 직접 지정
- 트레이 상주 + 단일 실행, 롤 클라이언트 연동(켜지면 자동 ON)
- OP.GG / DeepLoL / Fow.lol 버튼 (기본 웹브라우저로 열기)
- 파일 로그(%APPDATA%/QueueAccepter/app.log), GitHub Releases 자동 업데이트

설치:  pip install -r requirements.txt
실행:  python lol_auto_accept.py        (트레이로 시작: python lol_auto_accept.py --tray)
"""

import base64
import ctypes
import json
import logging
import os
import queue
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from tkinter import filedialog
from urllib.parse import quote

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

__version__ = "1.1.0"

# 자동 업데이트용 GitHub 저장소. "내아이디/저장소이름" 형태로 채우세요. 비우면 업데이트 기능이 꺼집니다.
GITHUB_REPO = "ja1345185-cmyk/-"

APP_NAME = "Queue Accepter"
RUN_KEY_NAME = "QueueAccepter"
LEGACY_RUN_KEY_NAME = "LoLAutoAccept"
_APPDATA = os.environ.get("APPDATA", os.path.expanduser("~"))
CONFIG_DIR = os.path.join(_APPDATA, "QueueAccepter")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "app.log")
LEGACY_CONFIG_PATH = os.path.join(_APPDATA, "LoLAutoAccept", "config.json")

MAX_DELAY = 7.0  # 수락창이 약 10초라 이 이상은 막는다

DEFAULTS = {
    "delay": 2.0,               # 수락 대기 시간(초)
    "hotkey": "f9",             # ON/OFF 단축키
    "sound": True,              # 수락 시 알림음
    "toast": True,              # 수락 시 토스트 알림
    "lol_path": "",             # 롤 설치 폴더 (비우면 자동 감지)
    "auto_on_client": True,     # 롤 클라이언트가 켜지면 자동 ON
    "show_on_client": True,     # 롤 클라이언트가 켜지면 창 띄우기
    "hide_on_client_close": True,  # 롤 클라이언트가 꺼지면 트레이로 숨기기
    "close_to_tray": True,      # X 버튼을 누르면 트레이로
    "startup": True,            # 윈도우 시작 시 자동 실행 (트레이 상주)
    "topmost": False,           # 항상 위
    "auto_update_check": True,  # 시작할 때 업데이트 확인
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

    def save(self):
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)  # 저장 도중 종료돼도 파일이 깨지지 않게
        except Exception:
            log.exception("설정 저장 실패")


def set_startup(enabled):
    """윈도우 시작 프로그램 등록/해제 (HKCU Run)."""
    if winreg is None:
        return
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )
        try:  # 예전 이름으로 등록된 항목 정리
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
    """수락 알림음 (Windows). 소리 재생이 UI를 막지 않도록 스레드로 실행."""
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
    """PyInstaller exe 안/밖 모두에서 리소스 경로를 찾는다."""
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
    """Windows 작업 표시줄에서 별도 앱 아이콘으로 인식되도록 AppUserModelID를 지정한다."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def apply_window_icon(window, ico_filename="icon.ico"):
    """창 제목 표시줄 및 작업 표시줄 아이콘에 .ico 파일을 적용한다."""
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
_single_srv = None  # 소켓이 GC되지 않도록 보관


def single_instance(on_show):
    """중복 실행 방지. 이미 실행 중이면 그쪽 창을 열게 하고 False를 반환한다."""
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
        return True  # 다른 프로그램이 포트를 쓰는 경우: 잠금 없이 계속 실행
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
    """선택한 폴더에서 실제 롤 설치 폴더를 찾아 반환. 못 찾으면 None."""
    if not path:
        return None
    for cand in (path, os.path.join(path, "League of Legends")):
        if os.path.exists(os.path.join(cand, "LeagueClientUx.exe")) or os.path.exists(
            os.path.join(cand, "lockfile")
        ):
            return os.path.normpath(cand)
    return None


def riot_install_dirs():
    """Riot이 기록해 둔 설치 경로(RiotClientInstalls.json)에서 롤 폴더 후보를 읽는다."""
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
    """'f9', 'ctrl+alt+q' 같은 문자열을 (modifiers, vk)로. 잘못된 값이면 None."""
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
    """관리자 권한 없이 동작하는 전역 단축키. 전용 스레드의 메시지 루프를 쓴다."""

    def __init__(self, callback):
        self._cb = callback
        self._thread = None
        self._tid = None

    def register(self, spec):
        """성공하면 (True, ""), 실패하면 (False, 이유)."""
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
            user32.PeekMessageW(ctypes.byref(msg), None, WM_USER, WM_USER, 0)  # 큐 생성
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
    """최신 릴리스 정보를 dict로 반환. 저장소가 비어 있으면 None."""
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
    """새 exe를 임시 폴더에 받는다. progress(0~1) 콜백 호출."""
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
    """실행 중인 exe는 스스로 덮어쓸 수 없어서, 종료를 기다렸다 교체하는 배치를 띄운다."""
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
        creationflags=0x08000000 | 0x00000008,  # NO_WINDOW | DETACHED_PROCESS
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ───────────────────────── LCU 연결 ─────────────────────────


def find_credentials(custom_dir=""):
    """실행 중인 롤 클라이언트에서 (port, password, pid)를 찾는다."""
    for proc in psutil.process_iter(["name", "cmdline"]):
        name = (proc.info.get("name") or "").lower()
        if name.startswith("leagueclientux"):
            cmd = " ".join(proc.info.get("cmdline") or [])
            port = re.search(r"--app-port=(\d+)", cmd)
            token = re.search(r"--remoting-auth-token=([\w-]+)", cmd)
            if port and token:
                return port.group(1), token.group(1), proc.pid

    # 프로세스 정보를 못 읽는 경우(관리자 권한 등) lockfile로 시도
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
    """현재 로그인된 소환사 이름#태그를 가져온다. 실패하면 None."""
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


def _q(s):
    return quote(s, safe="")


def _slug(name, tag):
    return f"{_q(name)}-{_q(tag)}" if tag else _q(name)


# 전적 사이트: 로그인돼 있으면 내 전적, 아니면 사이트 메인을 연다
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


class Engine:
    """백그라운드에서 롤 클라이언트에 연결해 게임 단계 이벤트를 받고 ReadyCheck를 수락한다."""

    def __init__(self, cfg, notify):
        self.cfg = cfg
        self.notify = notify  # notify("client_opened" / "client_closed" / "accepted")
        self.enabled = threading.Event()
        self.client_up = False
        self.state = "waiting_client"  # waiting_client / connecting / idle / countdown / accepted
        self.detail = ""
        self.accept_count = 0
        self.phase = "None"
        self.region = "KR"
        self.summoner = None  # (name, tag) — 연결돼 있을 때만 채워짐
        self._running = True
        self._session = None
        self._base = None
        self._ws = None
        self._lock = threading.Lock()
        self._rc_gen = 0  # 수락 작업을 취소하기 위한 세대 번호
        self._last_err = None
        threading.Thread(target=self._loop, name="engine", daemon=True).start()

    # ---- 제어 ----
    def stop(self):
        self._running = False
        self._cancel_ready()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def kick(self):
        """ON으로 바뀌었을 때 이미 수락창이 떠 있다면 바로 처리."""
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
        self.phase = "None"

    # ---- 연결 루프 ----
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
        ):
            ws.send(json.dumps([5, ev]))  # 5 = SUBSCRIBE
        threading.Thread(target=self._bootstrap, name="bootstrap", daemon=True).start()

    def _on_error(self, ws, error):
        msg = str(error)
        if msg != self._last_err:  # 재시도 때 같은 오류가 로그를 도배하지 않도록
            self._last_err = msg
            log.warning("WebSocket 오류: %s", msg)

    def _on_close(self, ws, code, reason):
        log.info("LCU WebSocket 종료 (%s)", code)

    def _bootstrap(self):
        """연결 직후 현재 상태(단계/지역/소환사)를 한 번 읽어온다."""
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
        for _ in range(20):  # 로그인 직후엔 소환사 정보가 늦게 준비될 수 있다
            if self._session is not s or self.summoner:
                break
            self.summoner = current_summoner(s, base)
            if self.summoner:
                break
            time.sleep(3)

    def _on_message(self, ws, message):
        if not message:
            return
        try:
            data = json.loads(message)
        except ValueError:
            return
        if not (isinstance(data, list) and len(data) >= 3 and data[0] == 8):
            return  # 8 = EVENT
        payload = data[2] or {}
        uri = payload.get("uri", "")
        deleted = payload.get("eventType") == "Delete"
        if uri == "/lol-gameflow/v1/gameflow-phase":
            self._on_phase("None" if deleted else str(payload.get("data")))
        elif uri == "/lol-summoner/v1/current-summoner":
            self.summoner = None if deleted else parse_summoner(payload.get("data"))

    # ---- 수락 처리 ----
    def _on_phase(self, phase):
        prev, self.phase = self.phase, phase
        if prev != phase:
            log.info("gameflow: %s → %s", prev, phase)
        if phase == "ReadyCheck":
            if self.enabled.is_set():
                self._start_ready_worker()
            return
        self._cancel_ready()
        self.state = "idle"
        self.detail = PHASE_LABEL.get(phase, phase)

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
            time.sleep(0.3)  # 실패 → 재시도
        if self._alive(gen):
            log.error("수락 실패 (재시도 %d회 모두 실패)", attempts)
            self.state, self.detail = "idle", "수락 실패 — 직접 눌러주세요"

    def _try_accept(self):
        """'ok' / 'already'(이미 응답함) / 'fail'."""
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
        self.q = queue.Queue()  # 다른 스레드 → UI 스레드 전달용
        self.engine = Engine(self.cfg, lambda name: self.q.put(name))
        self.hotkeys = HotkeyManager(lambda: self.q.put(self.toggle))
        self._vars = []
        self._last = {}  # 라벨 갱신 캐시 (같은 값이면 configure 생략)
        self.update_info = None
        self._update_busy = False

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
            set_startup(True)  # 경로가 바뀌었을 수 있어 갱신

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

    # ---- UI 구성 ----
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

        r.after(250, lambda: apply_window_icon(r, "icon.ico"))  # customtkinter가 기본 아이콘을 덮어쓰는 것을 방지

        # 헤더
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

        # 업데이트 배너 (새 버전이 있을 때만 표시)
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

        # 탭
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
        self._build_settings(tabs.add("설정"))
        self._build_info(tabs.add("정보"))

    def _build_main(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        # 토글 카드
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

        # 전적 사이트 카드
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

        # 대기 시간 + 단축키 카드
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

    def _build_settings(self, parent):
        body = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        body.pack(fill="both", expand=True)

        # 알림 카드
        card = self._card(body)
        self._title(card, "알림", pady=(14, 4))
        self._switch(card, "수락 시 알림음", "sound")
        self._switch(card, "수락 시 토스트 알림", "toast")
        self._btn(card, "알림 테스트", self.test_alert).pack(
            anchor="w", padx=18, pady=(6, 14)
        )

        # 설치 경로 카드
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

        # 옵션 카드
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
        log.info("자동수락 %s", "ON" if value else "OFF")
        if value and not was:
            self.engine.kick()  # 이미 떠 있는 수락창이 있으면 바로 처리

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

    # ---- 전적 검색 (기본 웹브라우저로 열기) ----
    def open_site(self, key):
        site = SITES[key]
        info = self.engine.summoner
        if info:
            url = site["profile"](self.engine.region, info[0], info[1])
        else:
            url = site["home"]  # 로그인 전에는 사이트 메인
        log.info("전적 사이트 열기: %s", url)
        try:
            webbrowser.open(url, new=2)
        except Exception:
            log.exception("브라우저 열기 실패")
            self.toast("브라우저를 열지 못했어요")

    # ---- 알림 ----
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

    # ---- 설치 경로 ----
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
            webbrowser.open(info["page"], new=2)  # 소스 실행/자산 없음 → 릴리스 페이지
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
        self.quit()  # 종료 후 배치 스크립트가 교체 + 재실행

    def _update_failed(self, msg):
        self._update_busy = False
        self.update_progress.pack_forget()
        self.update_btn.configure(state="normal", text="다시 시도")
        self.set_update_status(f"업데이트 실패: {msg}")

    # ---- 창/트레이 ----
    def on_unmap(self, event):
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(50, self.hide)  # 최소화 → 트레이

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
                elif item == "client_opened":
                    if self.cfg["auto_on_client"]:
                        self.set_enabled(True)
                        self.toast("롤 클라이언트를 감지해서 자동수락을 켰어요")
                    else:
                        self.toast("롤 클라이언트를 감지했어요")
                    if self.cfg["show_on_client"]:
                        self.show(focus=False)  # 롤 창의 포커스를 뺏지 않음
                elif item == "client_closed":
                    if self.cfg["hide_on_client_close"]:
                        self.hide()
                elif item == "accepted":
                    self.alert("매칭을 수락했어요!")
        except queue.Empty:
            pass
        except Exception:
            log.exception("tick 처리 오류")

        try:
            self.update_status_ui()
        except Exception:
            log.exception("상태 갱신 오류")
        self.root.after(150, self.tick)

    def _set(self, key, widget, **kw):
        """값이 바뀐 때만 configure (CustomTkinter는 configure가 무거움)."""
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
        return  # 이미 실행 중이면 기존 창을 열고 종료

    app = App(start_hidden="--tray" in sys.argv)
    holder["app"] = app
    app.run()


if __name__ == "__main__":
    main()