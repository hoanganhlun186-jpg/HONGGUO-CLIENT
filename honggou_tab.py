import base64 as _base64
import sys
import time
import json
import requests
import os
import re
import tempfile
import subprocess
import uuid
import shutil
from datetime import datetime
from urllib.parse import urlparse, parse_qs, unquote

# [CHỐNG CRASH TẬN GỐC] Đã bỏ khóa cứng CUDA_VISIBLE_DEVICES để cho phép tự động nhận diện GPU qua tiến trình con (Subprocess) an toàn.
# os.environ["CUDA_VISIBLE_DEVICES"] = ""

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLineEdit, 
    QTableWidget, QTableWidgetItem, QLabel, QMessageBox, 
    QHeaderView, QListWidget, QListWidgetItem, QApplication, QMainWindow, QStackedWidget,
    QFileDialog, QProgressDialog, QProgressBar, QComboBox, QSpinBox,
    QCheckBox, QTextEdit, QTabWidget, QSplitter, QAbstractItemView,
    QTreeWidget, QTreeWidgetItem, QDoubleSpinBox, QScrollArea, QFrame, QSizePolicy, QDialog
)
from PyQt6.QtCore import Qt, QThread, QObject, pyqtSignal, pyqtSlot, QSize, QSettings, QTimer, QMetaObject
from PyQt6.QtGui import QIcon, QPixmap, QImage, QFont, QColor, QPainter, QPainterPath, QBrush, QPen

# Giới hạn dùng chung cho pipeline nhận dạng/tách phụ đề trong tab Hongguo.
MAX_PARALLEL_STT = 10

# Tab Render (chỉnh sửa & khắc sub/hiệu ứng lên video). Import an toàn: nếu
# thiếu file render_tab.py hoặc lỗi import thì app VẪN chạy bình thường, chỉ
# không hiện tab Render (RenderWidget = None).
try:
    from render_tab import RenderWidget
except Exception as _re_err:
    RenderWidget = None
    print(f"[WARN] Không nạp được tab Render: {_re_err}")

# Ẩn cửa sổ đen (console) khi pydub/ffmpeg chạy subprocess trên Windows.
# QUAN TRỌNG: patch này PHẢI chạy TRƯỚC khi import pydub bên dưới, vì pydub
# tự làm "from subprocess import Popen" ngay lúc import -> nếu patch sau,
# pydub vẫn giữ tham chiếu Popen GỐC (chưa ẩn cửa sổ) -> cmd đen flash lên
# mỗi khi lồng tiếng gọi ffmpeg ghép audio qua pydub.
def _patch_subprocess_no_window():
    if os.name != "nt":
        return
    try:
        import subprocess as _subp
        _CNW = 0x08000000  # CREATE_NO_WINDOW
        _orig_popen = _subp.Popen
        class _QuietPopen(_orig_popen):
            def __init__(self, *args, **kwargs):
                if "creationflags" not in kwargs:
                    kwargs["creationflags"] = _CNW
                else:
                    kwargs["creationflags"] |= _CNW
                super().__init__(*args, **kwargs)
        _subp.Popen = _QuietPopen
    except Exception:
        pass

_patch_subprocess_no_window()

# === Cấu hình ffmpeg cho pydub (tránh WinError 2 khi lồng tiếng) ===
def _setup_ffmpeg_pydub():
    _here = os.path.dirname(os.path.abspath(__file__))
    cand = [os.path.join(_here, "ffmpeg.exe"), os.path.join(_here, "ffmpeg"),
            os.path.join(_here, "bin", "ffmpeg.exe")]
    fp = next((p for p in cand if os.path.exists(p)), None) or shutil.which("ffmpeg")
    try:
        from pydub import AudioSegment as _AS
        if fp:
            _AS.converter = fp
            _AS.ffmpeg = fp
            probe = os.path.join(os.path.dirname(fp), "ffprobe.exe")
            _AS.ffprobe = probe if os.path.exists(probe) else fp  # không có ffprobe thì trỏ tạm ffmpeg
            os.environ["PATH"] = os.path.dirname(fp) + os.pathsep + os.environ.get("PATH", "")
        # An toàn 2 lớp: dù thứ tự import có bị đảo lại (vd import pydub ở module
        # khác từ trước), vẫn ép pydub.utils dùng đúng Popen đã patch ẩn cửa sổ.
        try:
            import pydub.utils as _pydub_utils
            import subprocess as _subp2
            _pydub_utils.Popen = _subp2.Popen
        except Exception:
            pass
    except Exception:
        pass
    return fp

FFMPEG_PATH = _setup_ffmpeg_pydub()

def _get_capcut_device():
    s = QSettings("BoomStudio", "ClientApp")
    did = s.value("capcut_device_id", "")
    if not did:
        did = "".join(str(uuid.uuid4().int)[:20])
        s.setValue("capcut_device_id", did)
    return {"device_id": did, "iid": did, "tdid": did}

# Đồng bộ Gemini: tái dùng login + prompt presets từ tab dịch (nếu có)
try:
    from translate_tab import GoogleManualLoginThread, PROMPT_PRESETS, AUTH_FILE, GeminiTranslateThread, DeepSeekTranslateThread
    _GEMINI_AVAILABLE = True
except Exception:
    GoogleManualLoginThread = None
    PROMPT_PRESETS = {}
    AUTH_FILE = "gemini_auth.json"
    GeminiTranslateThread = None
    DeepSeekTranslateThread = None
    _GEMINI_AVAILABLE = False

# Quản lý cài đặt Demucs tự động (lazy install)
try:
    from demucs_manager import ensure_demucs_installed_ui, get_demucs_python
    _DEMUCS_MANAGER_OK = True
except Exception:
    _DEMUCS_MANAGER_OK = False

# "Cổng" giới hạn số Demucs chạy song song DÙNG CHUNG TOÀN APP - khác Lock()
# cứng ở chỗ giới hạn (limit) có thể ĐỔI ĐƯỢC lúc đang chạy (khách chỉnh ô
# "Tách nhạc song song" 1-5), áp dụng cho MỌI nơi gọi Demucs (DubThread nhiều
# video CapCut, BgmPrecomputeThread chạy nền, BgmStandaloneThread...).
# Mặc định = 1 (an toàn nhất, giống Lock() cũ). Khách tự chọn cao hơn (kể cả
# khi dùng GPU) thì tự chịu rủi ro tràn VRAM nếu máy yếu.
import threading as _threading_global

class _DemucsConcurrencyGate:
    def __init__(self, limit=1):
        self._cond = _threading_global.Condition()
        self._active = 0
        self.limit = max(1, int(limit))

    def acquire(self):
        with self._cond:
            while self._active >= self.limit:
                self._cond.wait()
            self._active += 1

    def release(self):
        with self._cond:
            self._active -= 1
            self._cond.notify()

    def __enter__(self):
        self.acquire(); return self

    def __exit__(self, *exc):
        self.release()

_GLOBAL_DEMUCS_GATE = _DemucsConcurrencyGate(limit=1)

def _get_vocals_cache_path(video_path):
    """Đường dẫn file cache lưu vocals.wav đã tách sẵn cho 1 video, để
    BgmPrecomputeThread tách trước (chạy ngầm song song lúc dịch) và
    DubThread dùng lại khi tới lượt lồng tiếng - khỏi tách lại từ đầu."""
    base = os.path.splitext(video_path)[0]
    return base + ".vocals_cache.wav"

def _separate_vocals_demucs(video_path, use_gpu, dest_vocals_path, progress_cb=None):
    """Tách vocals (giọng gốc, không nhạc nền) cho 1 video bằng Demucs, lưu
    kết quả vào dest_vocals_path. Trả về True/False. Tự xin phép qua
    _GLOBAL_DEMUCS_GATE (giới hạn số Demucs chạy song song theo cấu hình
    khách chọn). Dùng chung cho BgmPrecomputeThread và BgmStandaloneThread."""
    import subprocess as _sp, sys as _sys, tempfile, shutil
    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        return False
    si = None
    if _sys.platform == "win32":
        si = _sp.STARTUPINFO()
        si.dwFlags |= _sp.STARTF_USESHOWWINDOW
    temp_dir = tempfile.mkdtemp(prefix="bgm_sep_")
    try:
        with _GLOBAL_DEMUCS_GATE:
            if progress_cb:
                progress_cb(f"🎵 Đang tách: {os.path.basename(video_path)}...")
            raw_wav = os.path.join(temp_dir, "orig_audio.wav")
            _sp.run([ffmpeg, "-y", "-i", video_path, "-vn", "-acodec", "pcm_s16le", raw_wav],
                    startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)

            demucs_out = os.path.join(temp_dir, "demucs_out")
            model_name = "mdx_extra"
            _demucs_py = _resolve_demucs_python()
            env = _clean_subprocess_env(_demucs_py)
            env["KMP_DUPLICATE_LIB_OK"] = "TRUE"

            device_chain = (["cuda", "cpu"] if use_gpu else ["cpu"])
            stem_name = os.path.splitext(os.path.basename(raw_wav))[0]
            vocals_path = os.path.join(demucs_out, model_name, stem_name, "vocals.wav")

            ok_sep = False
            for device in device_chain:
                env2 = dict(env)
                if device == "cuda":
                    env2.pop("CUDA_VISIBLE_DEVICES", None)
                else:
                    env2["CUDA_VISIBLE_DEVICES"] = "-1"
                    n_threads = str(max(1, int(os.cpu_count() * 0.3)))
                    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
                        env2[k] = n_threads

                cmd = [_demucs_py, "-m", "demucs.separate", "-n", model_name,
                       "--two-stems", "vocals", "-d", device, "--out", demucs_out, raw_wav]
                res = _sp.run(cmd, env=env2, startupinfo=si, stdout=_sp.PIPE, stderr=_sp.PIPE)
                if res.returncode == 0 and os.path.exists(vocals_path):
                    ok_sep = True
                    break
                else:
                    try:
                        if os.path.isdir(demucs_out):
                            shutil.rmtree(demucs_out, ignore_errors=True)
                    except Exception:
                        pass

            if ok_sep:
                shutil.copy2(vocals_path, dest_vocals_path)
                return True
            return False
    except Exception:
        return False
    finally:
        try: shutil.rmtree(temp_dir)
        except Exception: pass

def _resolve_demucs_python():
    """Trả về đường dẫn python.exe THẬT SỰ có torch/demucs đã cài, luôn xác
    minh file tồn tại trước khi dùng - không tin mù quáng vào việc import
    demucs_manager có thành công hay không (module có thể fail-import trong
    1 số bản build Nuitka vì lý do khác, nhưng python_portable vẫn có sẵn
    trên máy). Nếu mọi cách đều không tìm thấy, fallback về sys.executable
    (Python của chính app - sẽ không có torch, chỉ dùng khi thực sự bó tay)."""
    candidates = []
    if _DEMUCS_MANAGER_OK:
        try:
            candidates.append(get_demucs_python())
        except Exception:
            pass
    # Fallback cứng: đường dẫn portable python chuẩn, phòng khi
    # demucs_manager không import được nhưng python_portable vẫn có sẵn.
    appdata = os.getenv('APPDATA', '')
    if appdata:
        candidates.append(os.path.join(appdata, 'BoomStudio', 'python_portable', 'python.exe'))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return sys.executable


def _clean_subprocess_env(python_exe_path):
    """Trả về dict env() an toàn để gọi python_portable làm subprocess từ
    bên trong app Nuitka. QUAN TRỌNG: app Nuitka tự thêm thư mục giải nén
    tạm của chính nó vào đầu PATH -> nếu copy nguyên PATH đó cho tiến trình
    con, python_portable có thể nạp NHẦM DLL của app cha (vd python3xx.dll,
    hoặc DLL CUDA/torch khác version) thay vì DLL đúng trong thư mục của
    chính nó -> import torch chết lặng lẽ, không báo lỗi rõ, GPU luôn bị
    detect sai "không có". Fix: đưa thư mục chứa python_portable lên ĐẦU
    PATH để nó luôn ưu tiên nạp đúng DLL của chính mình trước."""
    env = os.environ.copy()
    env.pop("CUDA_VISIBLE_DEVICES", None)
    py_dir = os.path.dirname(python_exe_path)
    if py_dir and os.path.isdir(py_dir):
        old_path = env.get("PATH", "")
        env["PATH"] = py_dir + os.pathsep + old_path
    return env

# ==========================================
# GIỌNG EDGE TTS (Online, miễn phí) - port nguyên từ workflow_tab.py
# Mỗi giọng: (voice_id Edge, pitch, rate offset %) - dùng cùng 1 giọng gốc
# NamMinh/HoaiMy nhưng chỉnh pitch/rate khác nhau để tạo nhiều "chất giọng".
# ==========================================
EDGE_TTS_VOICES = {
    "VN - Nam Minh (Nam - Truyền cảm)":      ("vi-VN-NamMinhNeural", "+0Hz",  "+0%"),
    "VN - Đạo Hữu (Nam - Recap/Tu Tiên)":    ("vi-VN-NamMinhNeural", "+15Hz", "+15%"),
    "VN - Hùng Dũng (Nam - Trầm/Lạnh đạm)": ("vi-VN-NamMinhNeural", "-15Hz", "+0%"),
    "VN - Bá Vương (Nam - Oai phong)":       ("vi-VN-NamMinhNeural", "-25Hz", "+0%"),
    "VN - Thiếu Niên (Nam - Trẻ/Vui)":      ("vi-VN-NamMinhNeural", "+25Hz", "+20%"),
    "VN - Hoài My (Nữ - Nhẹ nhàng)":        ("vi-VN-HoaiMyNeural", "+0Hz",  "+0%"),
    "VN - Vy Vy (Nữ - Review Phim)":         ("vi-VN-HoaiMyNeural", "+15Hz", "+30%"),
    "VN - Hạ Mây (Nữ - Tâm sự/Chữa lành)": ("vi-VN-HoaiMyNeural", "-5Hz",  "+0%"),
    "VN - Băng Nhi (Nữ - Lạnh/Kiêu)":       ("vi-VN-HoaiMyNeural", "-20Hz", "+0%"),
    "VN - Tiểu Yến (Nữ - Trẻ con/Cute)":    ("vi-VN-HoaiMyNeural", "+30Hz", "+25%"),
    "VN - Tố Nương (Nữ - Cổ trang/Đài)":    ("vi-VN-HoaiMyNeural", "+8Hz",  "+0%"),
}

def _clamp_edge_pitch(pitch_str):
    """Giới hạn pitch trong khoảng an toàn Edge TTS chấp nhận, y hệt
    validate_edge_tts_kwargs bên workflow_tab.py."""
    try:
        val = int(str(pitch_str).replace('Hz', '').replace('+', ''))
        val = max(-200, min(200, val))
        return f"{val:+d}Hz" if val != 0 else None
    except Exception:
        return None

def _clamp_edge_rate(rate_pct):
    """Giới hạn rate % trong khoảng an toàn Edge TTS chấp nhận."""
    try:
        val = int(rate_pct)
        val = max(-50, min(100, val))
        return f"{val:+d}%" if val != 0 else None
    except Exception:
        return None

# ==========================================
# CẤU HÌNH SERVER & PHIÊN BẢN
# ==========================================
APP_VERSION = "1.0.105"
SERVER_URL = "http://163.61.182.119:8000"
GITHUB_REPO = "anhstudiovn/hongguo-downloader"  # đổi thành repo thật của bạn

# ── PEKKA TTS ────────────────────────────────────────────────────────────────
# Tích hợp giọng Pekka. Khách tự nhập api_key trong app.
PEKKA_TTS_URL = "https://voice.getpekka.com/api/v1/tts/sync"
PEKKA_PREFIX = "pekka:"

def _pekka_synthesize(text, voice_code, api_key, out_path, speed_rate="1.0", log=None):
    import requests, time

    def _log(m):
        if log: log(m)

    # Thẻ bài (Headers) dùng chung cho cả lúc gửi Text và lúc tải Audio
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    
    body = {
        "text": text,
        "voiceId": voice_code,
        "speed": float(speed_rate)
    }

    # Vòng lặp chống lỗi: Thử tối đa 10 lần nếu bị chặn do quá tải API (Rate Limit 429)
    for attempt in range(1, 11):
        try:
            # 1. Gọi API tạo audio (Dùng endpoint /sync cho văn bản ngắn)
            r = requests.post("https://voice.getpekka.com/api/v1/tts/sync", json=body, headers=headers, timeout=30)
            
            if r.status_code == 429:
                wait_time = attempt * 2
                _log(f"⏳ Quá tải API Pekka, chờ {wait_time}s rồi thử lại...")
                time.sleep(wait_time)
                continue
                
            data = r.json()
            
            if r.status_code != 200 or "url" not in data:
                _log(f"❌ Pekka API Error: {data.get('error', r.status_code)}")
                return False

            # Lấy URL kết quả
            audio_link = data["url"]
            if audio_link.startswith("/"):
                audio_link = "https://voice.getpekka.com" + audio_link

            # 2. Thực hiện lệnh GET để tải file mp3 về (Mang theo header có API Key để không bị 403)
            dl_req = requests.get(audio_link, headers=headers, timeout=30)
            
            if dl_req.status_code == 200:
                with open(out_path, 'wb') as f:
                    f.write(dl_req.content)
                return True
            else:
                _log(f"❌ Pekka: Không thể tải file (Lỗi {dl_req.status_code})")
                return False
            
        except Exception as e:
            _log(f"⚠️ Lỗi mạng (Thử lại lần {attempt}/10): {str(e)[:40]}")
            time.sleep(2)
            
    _log("❌ Đã thử 10 lần nhưng vẫn thất bại do máy chủ Pekka.")
    return False

# ==========================================
# FFMPEG HELPER VÀ LUỒNG GỘP FILE (MERGE)
# ==========================================
def _natural_episode_sort_key(path):
    """Sort tên tập theo số tự nhiên: Tap_2 < Tap_10 < Tap_100.
    Dùng chung cho video gốc và *_dubbed.mp4 để concat luôn đúng thứ tự tập.
    """
    name = os.path.basename(str(path))
    parts = re.split(r'(\d+)', name.lower())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts)

def get_ffmpeg_path():
    if sys.platform == "win32":
        if os.path.exists("ffmpeg.exe"): 
            return os.path.abspath("ffmpeg.exe")
    else:
        if os.path.exists("ffmpeg"): 
            return os.path.abspath("ffmpeg")
    
    ffmpeg_system = shutil.which("ffmpeg")
    return ffmpeg_system if ffmpeg_system else None

def get_ffprobe_path():
    """Tìm ffprobe. Nếu không có, trả None (sẽ fallback dùng ffmpeg để dò)."""
    cands = []
    if sys.platform == "win32":
        cands = ["ffprobe.exe", os.path.join("bin", "ffprobe.exe")]
    else:
        cands = ["ffprobe", os.path.join("bin", "ffprobe")]
    for c in cands:
        if os.path.exists(c):
            return os.path.abspath(c)
    return shutil.which("ffprobe")

def _run_hidden(cmd):
    """Chạy subprocess, ẩn cửa sổ console trên Windows, trả (returncode, stdout, stderr)."""
    si = None
    flags = 0
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        flags = 0x08000000  # CREATE_NO_WINDOW
    try:
        res = subprocess.run(cmd, startupinfo=si, creationflags=flags,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return (res.returncode,
                res.stdout.decode("utf-8", errors="ignore"),
                res.stderr.decode("utf-8", errors="ignore"))
    except Exception as e:
        return (-1, "", str(e))

def probe_stream(file_path, ffprobe_path=None):
    info = {"vcodec": "", "acodec": "", "sample_rate": "", "channels": "", "has_audio": False}
    ffprobe = ffprobe_path or get_ffprobe_path()
    if ffprobe:
        cmd = [ffprobe, "-v", "error", "-show_entries",
               "stream=codec_type,codec_name,sample_rate,channels",
               "-of", "json", file_path]
        rc, out, err = _run_hidden(cmd)
        if rc == 0 and out.strip():
            try:
                data = json.loads(out)
                for st in data.get("streams", []):
                    ct = st.get("codec_type", "")
                    if ct == "video" and not info["vcodec"]:
                        info["vcodec"] = st.get("codec_name", "")
                    elif ct == "audio" and not info["acodec"]:
                        info["acodec"] = st.get("codec_name", "")
                        info["sample_rate"] = str(st.get("sample_rate", ""))
                        info["channels"] = str(st.get("channels", ""))
                        info["has_audio"] = True
                return info
            except Exception:
                pass
    ff = get_ffmpeg_path()
    if ff:
        rc, out, err = _run_hidden([ff, "-i", file_path])
        text = err or out
        mv = re.search(r"Video:\s*([a-zA-Z0-9_]+)", text)
        if mv:
            info["vcodec"] = mv.group(1)
        # Bắt codec + Hz + channel trong 1 lần, từng nhóm optional riêng
        ma_codec = re.search(r"Audio:\s*([a-zA-Z0-9_.]+)", text)
        ma_hz    = re.search(r"(\d+)\s*Hz", text)
        # Bắt channel sau Hz (stereo/mono/N channels) — phải search sau Hz để tránh nhầm số Hz
        ma_ch    = re.search(r"Hz\s*,\s*(mono|stereo|\d+)\s*(?:channels?)?", text, re.IGNORECASE)
        if ma_codec:
            info["acodec"] = ma_codec.group(1).split(".")[0]  # chuẩn hoá mp4a.40.2 → mp4a
            info["has_audio"] = True
            if ma_hz:
                info["sample_rate"] = ma_hz.group(1)
            if ma_ch:
                ch = ma_ch.group(1).lower()
                info["channels"] = "1" if ch == "mono" else ("2" if ch == "stereo" else ch)
    return info

def _streams_uniform(infos):
    if not infos:
        return (False, False, False, "")
    vcodecs = {i["vcodec"] for i in infos}
    acodecs = {i["acodec"] for i in infos if i["has_audio"]}
    srates  = {i["sample_rate"] for i in infos if i["has_audio"]}
    chans   = {i["channels"] for i in infos if i["has_audio"]}
    all_have_audio = all(i["has_audio"] for i in infos)
    any_have_audio = any(i["has_audio"] for i in infos)
    # uniform: chỉ cần video đồng nhất + audio đồng nhất (bỏ qua tập probe fail)
    # Nếu phần lớn có audio thì coi như uniform audio (tránh encode lại không cần)
    uniform = (len(vcodecs) == 1 and len(acodecs) <= 1 and
               len(srates) <= 1 and len(chans) <= 1 and
               (all_have_audio or not any_have_audio))
    all_aac = acodecs == {"aac"} and any_have_audio
    vcodec = next(iter(vcodecs)) if len(vcodecs) == 1 else ""
    return (uniform, all_have_audio, all_aac, vcodec)

class HonggouMergeThread(QThread):
    progress_msg = pyqtSignal(str)
    finished_signal = pyqtSignal()
    error_signal = pyqtSignal(str)

    def __init__(self, movie_folder, merge_tasks):
        super().__init__()
        self.movie_folder = movie_folder
        self.merge_tasks = merge_tasks
        self._gpu_enc_cache = {}   # cache encoder GPU theo họ codec (h264/hevc)

    # ─────────────────────────────────────────────────────────────
    #  DÒ THÔNG SỐ TỪNG TẬP (fps + resolution) — không cần ffprobe,
    #  đọc trực tiếp từ stderr của ffmpeg -i để luôn dùng được.
    # ─────────────────────────────────────────────────────────────
    def _probe_res_fps(self, ffmpeg, filepath):
        """Trả về (width, height, fps). Thiếu cái nào -> None ở vị trí đó."""
        w = h = fps = None
        try:
            si = None; cf = 0
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                cf = 0x08000000
            r = subprocess.run([ffmpeg, "-i", filepath],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               startupinfo=si, creationflags=cf)
            txt = r.stderr.decode("utf-8", errors="ignore")
            mres = re.search(r"Stream.*Video.*?(\d{3,5})x(\d{3,5})", txt)
            if mres:
                w, h = int(mres.group(1)), int(mres.group(2))
            mfps = re.search(r"Stream.*Video.*?([\d.]+)\s*fps", txt)
            if mfps:
                fps = round(float(mfps.group(1)), 3)
        except Exception:
            pass
        return w, h, fps

    def _probe_duration_ms(self, ffmpeg, ffprobe, filepath):
        """Đo ĐỘ DÀI LUỒNG VIDEO (ms), không lấy format/container duration.

        Timeline concat và timeline SRT bắt buộc dùng cùng video-duration.
        Nếu lấy format duration của MPEG-TS, AAC priming/audio tail có thể dư
        vài chục ms mỗi tập và dồn thành vài giây ở cuối bộ phim.

        Thứ tự: stream=duration -> quét packet video -> ffmpeg stream-copy null.
        Tuyệt đối không fallback sang format=duration.
        """
        si = None; cf = 0
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            cf = 0x08000000

        fps_hint = None
        if ffprobe:
            # 1) Nhanh và chính xác khi container có duration cho video stream.
            try:
                r = subprocess.run(
                    [ffprobe, '-v', 'error', '-select_streams', 'v:0',
                     '-show_entries', 'stream=duration,avg_frame_rate', '-of', 'json', filepath],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    startupinfo=si, creationflags=cf)
                if r.returncode == 0 and r.stdout:
                    data = json.loads(r.stdout.decode('utf-8', errors='ignore') or '{}')
                    streams = data.get('streams') or []
                    if streams:
                        st = streams[0]
                        dur_s = st.get('duration')
                        try:
                            if dur_s not in (None, '', 'N/A') and float(dur_s) > 0:
                                return int(round(float(dur_s) * 1000))
                        except Exception:
                            pass
                        afr = str(st.get('avg_frame_rate') or '')
                        if '/' in afr:
                            try:
                                n, d = afr.split('/', 1)
                                if float(d) != 0:
                                    fps_hint = float(n) / float(d)
                            except Exception:
                                fps_hint = None
            except Exception:
                pass

            # 2) TS/container lạ: quét packet VIDEO, không decode hình.
            try:
                p = subprocess.Popen(
                    [ffprobe, '-v', 'error', '-select_streams', 'v:0',
                     '-show_entries', 'packet=pts_time,duration_time',
                     '-of', 'csv=p=0', filepath],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    startupinfo=si, creationflags=cf, text=True, errors='ignore')
                first_pts = None
                max_pts = None
                dur_at_max = None
                last_good_dur = None
                if p.stdout is not None:
                    for line in p.stdout:
                        vals = [v.strip() for v in line.strip().split(',')]
                        if not vals:
                            continue
                        try:
                            pts = float(vals[0])
                        except Exception:
                            continue
                        pdur = None
                        if len(vals) > 1:
                            try:
                                if vals[1] and vals[1].upper() != 'N/A':
                                    pdur = float(vals[1])
                            except Exception:
                                pdur = None
                        if first_pts is None or pts < first_pts:
                            first_pts = pts
                        if max_pts is None or pts > max_pts:
                            max_pts = pts
                            dur_at_max = pdur
                        if pdur and pdur > 0:
                            last_good_dur = pdur
                p.wait()
                if first_pts is not None and max_pts is not None and max_pts >= first_pts:
                    tail = dur_at_max or last_good_dur
                    if not tail and fps_hint and fps_hint > 0:
                        tail = 1.0 / fps_hint
                    span = (max_pts - first_pts) + (tail or 0.0)
                    if span > 0:
                        return int(round(span * 1000))
            except Exception:
                pass

        # 3) Máy thiếu ffprobe: packet-copy video sang null và đọc out_time.
        if ffmpeg:
            try:
                r = subprocess.run(
                    [ffmpeg, '-v', 'error', '-fflags', '+genpts',
                     '-progress', 'pipe:1', '-nostats', '-i', filepath,
                     '-map', '0:v:0', '-an', '-c:v', 'copy', '-f', 'null', '-'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    startupinfo=si, creationflags=cf)
                progress = r.stdout.decode('utf-8', errors='ignore')
                out_time = None
                for line in progress.splitlines():
                    if line.startswith('out_time='):
                        out_time = line.split('=', 1)[1].strip()
                if out_time and out_time != 'N/A':
                    m = re.match(r'(\d+):(\d+):(\d+(?:\.\d+)?)', out_time)
                    if m:
                        h, mn, sec = m.groups()
                        total_s = int(h)*3600 + int(mn)*60 + float(sec)
                        if total_s > 0:
                            return int(round(total_s * 1000))
            except Exception:
                pass
        return None

    def _detect_gpu_encoder(self, ffmpeg, family):
        """Dò encoder GPU THẬT SỰ chạy được, không chỉ nhìn tên trong `ffmpeg -encoders`.

        Bản cũ dễ chọn nhầm NVENC chỉ vì FFmpeg có build encoder này, dù máy không
        có NVIDIA. Khi NVENC fail nó rớt thẳng CPU và bỏ qua QSV/AMF -> re-encode
        mỗi tập cực chậm. Bản này test encode 1 frame rất nhỏ và cache kết quả.
        """
        cache = getattr(self, "_gpu_enc_cache", None)
        if cache is None:
            cache = {}
            self._gpu_enc_cache = cache
        if family in cache:
            return cache[family] or None

        if family == "hevc":
            order = ["hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_videotoolbox"]
        else:
            order = ["h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox"]

        si = None; cf = 0
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            cf = 0x08000000

        # Chỉ test những encoder có trong build FFmpeg trước.
        enc_txt = ""
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               startupinfo=si, creationflags=cf, timeout=10)
            enc_txt = (r.stdout.decode("utf-8", errors="ignore")
                       + r.stderr.decode("utf-8", errors="ignore"))
        except Exception:
            pass

        found = ""
        for enc in order:
            if enc_txt and enc not in enc_txt:
                continue
            try:
                # Test 1 frame 64x64: rất nhanh nhưng đủ biết driver/GPU có dùng được không.
                cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                       "-f", "lavfi", "-i", "color=c=black:s=64x64:r=30",
                       "-frames:v", "1", "-an", "-pix_fmt", "yuv420p",
                       "-c:v", enc, "-f", "null", "-"]
                rr = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    startupinfo=si, creationflags=cf, timeout=12)
                if rr.returncode == 0:
                    found = enc
                    break
            except Exception:
                continue

        cache[family] = found
        return found or None

    def _enc_args_video(self, ffmpeg, use_gpu, family, gop):
        """Cờ encode video theo họ codec ĐÍCH (family = 'h264' | 'hevc') để KHÔNG
        trộn codec trong file ghép (nguyên nhân lag/lỗi decode khi tua). gop = số
        frame giữa 2 keyframe -> ép keyframe đều cho tua mượt (tắt scenecut)."""
        g = str(max(1, int(gop)))
        if use_gpu:
            enc = self._detect_gpu_encoder(ffmpeg, family)
            if enc and "nvenc" in enc:
                return ["-c:v", enc, "-preset", "p1", "-cq", "23",
                        "-g", g, "-no-scenecut", "1", "-pix_fmt", "yuv420p"] \
                       + (["-tag:v", "hvc1"] if family == "hevc" else [])
            if enc and "qsv" in enc:
                return ["-c:v", enc, "-global_quality", "22",
                        "-g", g, "-pix_fmt", "yuv420p"] \
                       + (["-tag:v", "hvc1"] if family == "hevc" else [])
            if enc and "amf" in enc:
                return ["-c:v", enc, "-quality", "speed", "-qp_i", "23",
                        "-qp_p", "23", "-g", g, "-pix_fmt", "yuv420p"] \
                       + (["-tag:v", "hvc1"] if family == "hevc" else [])
            if enc and "videotoolbox" in enc:
                return ["-c:v", enc, "-q:v", "55", "-g", g, "-pix_fmt", "yuv420p"] \
                       + (["-tag:v", "hvc1"] if family == "hevc" else [])
        # CPU fallback. Khi merge đang chạy 4 tập song song, KHÔNG để mỗi
        # tiến trình x264/x265 tự ăn toàn bộ CPU (4 x all-cores sẽ nghẽn ngược).
        # Chia số thread CPU tương đối đều theo số worker merge hiện tại.
        _mw = max(1, int(getattr(self, "_merge_parallel_workers", 1) or 1))
        _cpu_threads = max(1, int((os.cpu_count() or 4) / _mw))
        if family == "hevc":
            return ["-c:v", "libx265", "-preset", "ultrafast", "-crf", "24",
                    "-threads", str(_cpu_threads),
                    "-x265-params", f"keyint={g}:min-keyint={g}:scenecut=0:log-level=none",
                    "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]
        return ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "21",
                "-threads", str(_cpu_threads),
                "-g", g, "-keyint_min", g, "-sc_threshold", "0",
                "-pix_fmt", "yuv420p"]

    def _bsf_for_vcodec(self, vcodec):
        vc = (vcodec or "").lower()
        if vc in ("hevc", "h265"):
            return "hevc_mp4toannexb"
        return "h264_mp4toannexb"

    def _verify_output(self, ffmpeg_path, ffprobe_path, final_output, any_have_audio):
        """
        Verify NHẸ — chỉ bắt lỗi khiến file THẬT SỰ hỏng (không mở được, thiếu
        stream, mất tiếng, quá ngắn). KHÔNG decode toàn bộ để bắt từng packet:
        concat các tập .ts thường có 1-2 packet cảnh báo 'Invalid data' ở CHỖ NỐI
        giữa 2 tập — hoàn toàn vô hại, video vẫn phát bình thường. Bắt lỗi đó là
        false alarm, sẽ giết oan cả bản ghép tốt.
        """
        # 1) Kích thước tối thiểu
        try:
            if os.path.getsize(final_output) < 100 * 1024:  # < 100KB chắc chắn hỏng
                return False, "File output qua nho"
        except Exception:
            return False, "Khong doc duoc file output"

        # 2) Mở được file + có video stream (moov atom OK). Dùng ffprobe nếu có.
        out_info = probe_stream(final_output, ffprobe_path)
        if not out_info.get("vcodec"):
            # Không đọc nổi codec video -> file có thể hỏng header. Xác nhận lại
            # bằng ffmpeg -i (đọc riêng phần header, KHÔNG decode toàn bộ).
            si = None; cf = 0
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                cf = 0x08000000
            r = subprocess.run([ffmpeg_path, '-i', final_output],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               startupinfo=si, creationflags=cf)
            head = r.stderr.decode('utf-8', errors='ignore')
            if 'moov atom not found' in head.lower() or 'Invalid data found when processing input' in head:
                return False, "File output hong header (moov atom)"
            if 'Video:' not in head:
                return False, "File output khong co luong video"

        # 3) Có tiếng không (nếu input có tiếng)
        if any_have_audio and not out_info.get("has_audio"):
            # probe_stream có thể miss audio ở .ts remux -> xác nhận lại bằng ffmpeg -i
            si = None; cf = 0
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                cf = 0x08000000
            r = subprocess.run([ffmpeg_path, '-i', final_output],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               startupinfo=si, creationflags=cf)
            head = r.stderr.decode('utf-8', errors='ignore')
            if 'Audio:' not in head:
                return False, "File output khong co tieng"

        return True, "OK"

    # ─────────────────────────────────────────────────────────────
    #  CHUẨN HÓA 1 TẬP LỆCH -> scale LẤP ĐẦY + crop về (tw,th) + fps.
    #  Xuất thẳng ra .ts (mpegts, video đã encode, audio AAC) để bước
    #  concat cuối cùng chỉ cần -c copy. GPU trước, lỗi thì fallback CPU.
    # ─────────────────────────────────────────────────────────────
    def _fix_episode_to_ts(self, ffmpeg, fp, ts_path, tw, th, tfps, has_audio, _run,
                           family="h264"):
        # scale lấp đầy khung rồi crop phần thừa -> KHÔNG viền đen
        vf = (f"scale={tw}:{th}:force_original_aspect_ratio=increase,"
              f"crop={tw}:{th},setsar=1")
        if tfps:
            vf += f",fps={tfps:g}"

        # GOP = ~2 giây theo fps đích (mặc định 30 nếu không rõ) -> keyframe đều,
        # tua mượt. family = codec ĐÍCH (đồng bộ với cả bộ, tránh trộn codec).
        gop = int(round((tfps or 30) * 2))

        def _build(video_args):
            cmd = [ffmpeg, '-y', '-fflags', '+genpts', '-i', fp,
                   '-vf', vf, '-video_track_timescale', '90000', *video_args]
            if has_audio:
                cmd += ['-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                        '-af', 'aresample=async=1']
            else:
                cmd += ['-an']
            cmd += ['-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', ts_path]
            return cmd

        # 1) GPU
        res = _run(_build(self._enc_args_video(ffmpeg, True, family, gop)))
        if res.returncode == 0 and os.path.exists(ts_path) and os.path.getsize(ts_path) > 1024:
            return True
        # 2) fallback CPU (libx264 / libx265 tùy family)
        res = _run(_build(self._enc_args_video(ffmpeg, False, family, gop)))
        return res.returncode == 0 and os.path.exists(ts_path) and os.path.getsize(ts_path) > 1024

    def _remux_episode_to_ts(self, ffmpeg, fp, ts_path, vcodec, has_audio, _run):
        """Tập ĐÚNG chuẩn -> chỉ remux .ts (video copy, audio ép AAC). Nhanh."""
        bsf = self._bsf_for_vcodec(vcodec)
        if has_audio:
            cmd = [ffmpeg, '-y', '-fflags', '+genpts', '-i', fp,
                   '-c:v', 'copy', '-bsf:v', bsf,
                   '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                   '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', ts_path]
        else:
            cmd = [ffmpeg, '-y', '-fflags', '+genpts', '-i', fp,
                   '-c:v', 'copy', '-bsf:v', bsf, '-an', '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', ts_path]
        res = _run(cmd)
        if res.returncode == 0 and os.path.exists(ts_path):
            return True
        # fallback bỏ bsf
        if has_audio:
            cmd2 = [ffmpeg, '-y', '-fflags', '+genpts', '-i', fp, '-c:v', 'copy',
                    '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                    '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', ts_path]
        else:
            cmd2 = [ffmpeg, '-y', '-fflags', '+genpts', '-i', fp,
                    '-c:v', 'copy', '-an', '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', ts_path]
        res = _run(cmd2)
        return res.returncode == 0 and os.path.exists(ts_path)

    def run(self):
        ffmpeg_path = get_ffmpeg_path()
        if not ffmpeg_path:
            self.error_signal.emit("Khong tim thay FFmpeg de gop file! Vui long tai ffmpeg.exe dat cung thu muc app.")
            return
        ffprobe_path = get_ffprobe_path()

        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = 0x08000000

        def _run(cmd):
            return subprocess.run(cmd, startupinfo=startupinfo, creationflags=creationflags,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        total_tasks = len(self.merge_tasks)
        try:
            os.makedirs(self.movie_folder, exist_ok=True)
        except Exception as _mk_e:
            self.error_signal.emit(f"Khong tao duoc thu muc ghep '{self.movie_folder}': {_mk_e}")
            return

        for i, task in enumerate(self.merge_tasks):
            out_name = task["output_name"]
            files_to_merge = task["files"]
            if not files_to_merge:
                continue

            final_output = os.path.join(self.movie_folder, out_name)
            list_txt_path = os.path.join(self.movie_folder, f"merge_list_{i}.txt")
            temp_files = []
            success = False

            try:
                # ── 1) QUÉT TOÀN BỘ TẬP TRƯỚC ─────────────────────────
                self.progress_msg.emit(f"🔎 Quét toàn bộ {len(files_to_merge)} tập (Phần {i+1}/{total_tasks})...")
                probes = []   # mỗi phần tử: dict(fp, w, h, fps, vcodec, has_audio)
                for j, fp in enumerate(files_to_merge):
                    w, h, fps = self._probe_res_fps(ffmpeg_path, fp)
                    sinfo = probe_stream(fp, ffprobe_path)
                    probes.append({
                        "fp": fp, "w": w, "h": h, "fps": fps,
                        "vcodec": sinfo.get("vcodec", ""),
                        "has_audio": sinfo.get("has_audio", False),
                    })

                any_have_audio = any(p["has_audio"] for p in probes)

                # ── 2) BẦU "SỐ ĐÔNG" cho resolution và fps ────────────
                from collections import Counter
                res_counter = Counter((p["w"], p["h"]) for p in probes
                                      if p["w"] and p["h"])
                fps_counter = Counter(p["fps"] for p in probes if p["fps"])

                if res_counter:
                    # nhiều phiếu nhất; hòa -> chọn khung lớn hơn (nét hơn)
                    top = max(res_counter.items(),
                              key=lambda kv: (kv[1], kv[0][0]*kv[0][1]))
                    tw, th = top[0]
                    tw = (tw // 2) * 2
                    th = (th // 2) * 2
                else:
                    tw = th = None

                if fps_counter:
                    topf = max(fps_counter.items(), key=lambda kv: (kv[1], kv[0]))
                    tfps = topf[0]
                else:
                    tfps = None

                # Codec ĐÍCH = họ codec số đông của bộ. Tập lệch sẽ được encode
                # về ĐÚNG họ này (h264 hay hevc) -> file ghép KHÔNG trộn codec,
                # hết lag/lỗi 'Invalid data' khi tua tới đoạn tập được sửa.
                vcodec_counter = Counter(
                    ("hevc" if (p["vcodec"] or "").lower() in ("hevc", "h265") else "h264")
                    for p in probes if p["vcodec"])
                if vcodec_counter:
                    target_family = max(vcodec_counter.items(), key=lambda kv: kv[1])[0]
                else:
                    target_family = "h264"

                # đếm số tập lệch để báo cho người dùng
                mismatched = 0
                for p in probes:
                    res_off = (tw and th and p["w"] and p["h"]
                               and (p["w"], p["h"]) != (tw, th))
                    fps_off = (tfps and p["fps"] and abs(p["fps"] - tfps) > 0.05)
                    if res_off or fps_off:
                        mismatched += 1

                if tw and th:
                    msg = f"🎯 Chuẩn số đông: {tw}×{th}"
                    if tfps:
                        msg += f" @ {tfps:g}fps"
                    if mismatched:
                        msg += f" · {mismatched} tập lệch sẽ được sửa riêng"
                    else:
                        msg += " · tất cả đồng nhất, ghép nhanh"
                    self.progress_msg.emit(msg)

                # ── 3) CHUẨN HÓA ĐA LUỒNG -> .ts ────────────────────────
                # Đã quét HẾT metadata ở bước 1/2 rồi mới xử lý. Các tập độc lập
                # nên có thể remux / re-encode song song mà KHÔNG ảnh hưởng thứ tự
                # concat: kết quả được đặt lại vào ts_files đúng index gốc.
                #
                # 4 worker là mức cân bằng tốt: tận dụng NVENC/QSV/AMF nhưng không
                # dồn I/O/VRAM quá mạnh như 8-10 tiến trình FFmpeg cùng lúc.
                from concurrent.futures import ThreadPoolExecutor, as_completed

                PARALLEL_FIX_WORKERS = 4
                worker_count = max(1, min(PARALLEL_FIX_WORKERS, len(probes)))
                self._merge_parallel_workers = worker_count

                # Warm-up GPU encoder 1 lần TRƯỚC khi mở pool để tránh 4 thread
                # cùng lúc chạy bài test encoder và tranh ghi _gpu_enc_cache.
                gpu_encoder = self._detect_gpu_encoder(ffmpeg_path, target_family)
                _gpu_label = gpu_encoder if gpu_encoder else "CPU fallback"
                self.progress_msg.emit(
                    f"🚀 Chuẩn hoá đa luồng: {worker_count} tập/lần · {_gpu_label} · "
                    f"{mismatched} tập cần re-encode — Phần {i+1}/{total_tasks}")

                ts_files = [None] * len(probes)

                def _normalize_one(j, p):
                    fp = p["fp"]
                    ts_path = fp + ".ts"
                    res_off = (tw and th and p["w"] and p["h"]
                               and (p["w"], p["h"]) != (tw, th))
                    fps_off = (tfps and p["fps"] and abs(p["fps"] - tfps) > 0.05)
                    kind = "remux"
                    detail = ""
                    try:
                        if res_off or fps_off:
                            kind = "fix"
                            detail = (("res" if res_off else "")
                                      + ("+fps" if (res_off and fps_off)
                                         else ("fps" if fps_off else "")))
                            self.progress_msg.emit(
                                f"🛠 [{j+1}/{len(probes)}] Bắt đầu sửa {detail}...")
                            ok = self._fix_episode_to_ts(
                                ffmpeg_path, fp, ts_path,
                                tw or (p["w"] or 1920), th or (p["h"] or 1080),
                                tfps, p["has_audio"], _run, family=target_family)
                        else:
                            self.progress_msg.emit(
                                f"⚡ [{j+1}/{len(probes)}] Bắt đầu remux nhanh...")
                            ok = self._remux_episode_to_ts(
                                ffmpeg_path, fp, ts_path, p["vcodec"], p["has_audio"], _run)
                        return j, ts_path, bool(ok), kind, detail, ""
                    except Exception as ex:
                        return j, ts_path, False, kind, detail, str(ex)

                done_count = 0
                with ThreadPoolExecutor(max_workers=worker_count,
                                        thread_name_prefix="merge_fix") as ex:
                    futs = {ex.submit(_normalize_one, j, p): j
                            for j, p in enumerate(probes)}
                    for fut in as_completed(futs):
                        j, ts_path, ok, kind, detail, err = fut.result()
                        if not ok:
                            # Hủy các task chưa chạy; FFmpeg đang chạy sẽ tự kết thúc.
                            for other in futs:
                                other.cancel()
                            _name = os.path.basename(probes[j]["fp"])
                            raise Exception(
                                f"Khong xu ly duoc tap {j+1} ({_name})"
                                + (f": {err[:160]}" if err else ""))
                        ts_files[j] = ts_path
                        done_count += 1
                        if kind == "fix":
                            self.progress_msg.emit(
                                f"✅ [{done_count}/{len(probes)}] Xong tập {j+1} (đã sửa {detail})")
                        else:
                            self.progress_msg.emit(
                                f"✅ [{done_count}/{len(probes)}] Xong tập {j+1} (remux)")

                # type guard: nếu vì lý do bất thường thiếu 1 slot thì dừng, không
                # concat thiếu tập rồi tạo file trọn bộ sai.
                if any(not x for x in ts_files):
                    raise Exception("Thieu file TS sau buoc chuan hoa da luong")

                # ── 3b) MASTER TIMELINE: VIDEO duration của từng .ts ─────────
                # Cùng một dãy duration dùng cho BOTH:
                #   1) ffconcat đặt mốc bắt đầu tập kế tiếp
                #   2) durations.json để cộng offset SRT.
                # Không dùng format duration của TS vì AAC thường dư ~20ms/tập.
                durations_map = {}
                episode_durations_ms = []
                for p, ts_path in zip(probes, ts_files):
                    dms = self._probe_duration_ms(ffmpeg_path, ffprobe_path, ts_path)
                    if not dms or dms <= 0:
                        raise Exception(
                            f"Khong doc duoc VIDEO duration cua {os.path.basename(p['fp'])}. "
                            "Can ffprobe.exe canh ffmpeg.exe de gop timeline chinh xac.")
                    dms = int(dms)
                    durations_map[os.path.basename(p["fp"])] = dms
                    episode_durations_ms.append(dms)

                dur_json = os.path.join(
                    self.movie_folder, os.path.splitext(out_name)[0] + ".durations.json")
                with open(dur_json, "w", encoding="utf-8") as _df:
                    json.dump(durations_map, _df, ensure_ascii=False, indent=2)

                temp_files = list(ts_files)

                # ── 4) GHÉP: ffconcat dùng CHÍNH duration của video stream ─────
                with open(list_txt_path, 'w', encoding='utf-8') as f:
                    f.write("ffconcat version 1.0\n")
                    for tp, dms in zip(ts_files, episode_durations_ms):
                        _p = tp.replace(os.sep, '/').replace("'", "'\\''")
                        f.write(f"file '{_p}'\n")
                        f.write(f"duration {dms / 1000.0:.6f}\n")
                temp_files.append(list_txt_path)

                self.progress_msg.emit(f"⚡ Ráp mạch phim phần {i+1}/{total_tasks}: {out_name}...")
                # Video vẫn stream-copy (nhanh, không giảm chất lượng). Audio AAC
                # được encode lại 1 lần để xử lý sạch packet audio dư ở ranh giới
                # khi ffconcat dùng video-duration; tránh Non-monotonic DTS/glitch.
                if any_have_audio:
                    cmd = [ffmpeg_path, '-y', '-f', 'concat', '-safe', '0', '-i', list_txt_path,
                           '-c:v', 'copy',
                           '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                           '-af', 'aresample=async=1:first_pts=0',
                           '-movflags', '+faststart', final_output]
                else:
                    cmd = [ffmpeg_path, '-y', '-f', 'concat', '-safe', '0', '-i', list_txt_path,
                           '-c:v', 'copy', '-an', '-movflags', '+faststart', final_output]
                result = _run(cmd)

                if result.returncode == 0 and os.path.exists(final_output):
                    self.progress_msg.emit("🔍 Đang kiểm tra chất lượng file...")
                    ok_verify, reason = self._verify_output(
                        ffmpeg_path, ffprobe_path, final_output, any_have_audio)
                    if ok_verify:
                        expected_ms = sum(episode_durations_ms)
                        actual_ms = self._probe_duration_ms(ffmpeg_path, ffprobe_path, final_output)
                        if actual_ms:
                            drift_ms = int(actual_ms) - int(expected_ms)
                            self.progress_msg.emit(
                                f"🧭 Timeline check: dự kiến {expected_ms/1000:.3f}s · "
                                f"video {actual_ms/1000:.3f}s · lệch {drift_ms:+d}ms")
                            # Chỉ chặn khi sai lớn; vài frame cuối là bình thường.
                            if abs(drift_ms) > max(1000, len(episode_durations_ms) * 20):
                                raise Exception(
                                    f"Timeline output lech {drift_ms}ms so voi manifest; "
                                    "dung de tranh tao SRT tron bo sai.")
                        success = True
                    else:
                        raise Exception(f"Ghep xong nhung file loi: {reason}")
                else:
                    err = result.stderr.decode('utf-8', errors='ignore')[-200:]
                    raise Exception(f"concat loi. Code {result.returncode}: {err}")

            except Exception as e:
                for t in temp_files:
                    try:
                        if os.path.exists(t): os.remove(t)
                    except Exception: pass
                self.error_signal.emit(f"Loi ghep phan {i+1} ({out_name}): {str(e)[:180]}")
                return

            # dọn temp .ts + list
            for t in temp_files:
                try:
                    if os.path.exists(t): os.remove(t)
                except Exception: pass

            if success:
                for fp in files_to_merge:
                    try:
                        if os.path.exists(fp): os.remove(fp)
                    except Exception: pass
            else:
                self.error_signal.emit(f"FFmpeg that bai o file {out_name}.")
                return

        self.finished_signal.emit()


class HonggouNormalizeSeriesThread(HonggouMergeThread):
    """Chuẩn hóa cả bộ về H.264 + AAC 48 kHz, không ghép file."""

    def __init__(self, files):
        files = sorted([os.path.abspath(p) for p in files], key=_natural_episode_sort_key)
        super().__init__(os.path.dirname(files[0]) if files else "", [])
        self.files = files

    def run(self):
        ffmpeg = get_ffmpeg_path()
        ffprobe = get_ffprobe_path()
        if not ffmpeg:
            self.error_signal.emit("Không tìm thấy ffmpeg.exe để chuẩn hóa bộ phim.")
            return

        si = None
        cf = 0
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            cf = 0x08000000

        def _run(cmd):
            return subprocess.run(cmd, startupinfo=si, creationflags=cf,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        temp_paths = []
        try:
            self.progress_msg.emit(f"🔎 Đã tải đủ {len(self.files)} tập · đang đọc chuẩn chung toàn bộ...")
            probes = []
            for fp in self.files:
                w, h, fps = self._probe_res_fps(ffmpeg, fp)
                stream = probe_stream(fp, ffprobe)
                probes.append({"fp": fp, "w": w, "h": h, "fps": fps,
                               "vcodec": stream.get("vcodec", ""),
                               "has_audio": bool(stream.get("has_audio"))})

            from collections import Counter
            rc = Counter((p["w"], p["h"]) for p in probes if p["w"] and p["h"])
            fc = Counter(p["fps"] for p in probes if p["fps"])
            if not rc:
                raise RuntimeError("Không đọc được độ phân giải video của bộ phim.")
            tw, th = max(rc.items(), key=lambda kv: (kv[1], kv[0][0] * kv[0][1]))[0]
            tw, th = (tw // 2) * 2, (th // 2) * 2
            tfps = max(fc.items(), key=lambda kv: (kv[1], kv[0]))[0] if fc else None
            # Render Sub Mềm xuất H.264, vì vậy chuẩn hóa trước luôn dùng H.264.
            # Không chọn codec theo số đông: nguồn HEVC/H.265 sẽ được chuyển sang
            # H.264 ngay tại đây để bước render sau không phải đổi codec lần nữa.
            family = "h264"
            self.progress_msg.emit(
                f"🎯 Chuẩn chung: {tw}×{th}" + (f" @ {tfps:g}fps" if tfps else "")
                + " · H.264/AVC · AAC 48 kHz stereo")

            # Dò encoder một lần trước khi chạy nhiều luồng.
            self._detect_gpu_encoder(ffmpeg, family)
            self._merge_parallel_workers = max(1, min(4, len(probes)))
            from concurrent.futures import ThreadPoolExecutor, as_completed

            def _one(index, p):
                fp = p["fp"]
                stem = fp + ".presync"
                ts_path = stem + ".ts"
                mp4_path = stem + ".mp4"
                temp_paths.extend([ts_path, mp4_path])
                source_codec = str(p["vcodec"] or "").strip().lower()
                current_family = "h264" if source_codec in ("h264", "avc", "avc1") else "other"
                mismatch = ((p["w"], p["h"]) != (tw, th)
                            or (tfps and p["fps"] and abs(p["fps"] - tfps) > 0.05)
                            or current_family != family)
                if mismatch:
                    ok = self._fix_episode_to_ts(ffmpeg, fp, ts_path, tw, th, tfps,
                                                 p["has_audio"], _run, family=family)
                else:
                    ok = self._remux_episode_to_ts(ffmpeg, fp, ts_path, p["vcodec"],
                                                   p["has_audio"], _run)
                if not ok:
                    raise RuntimeError(f"Không chuẩn hóa được {os.path.basename(fp)}")
                cmd = [ffmpeg, "-y", "-i", ts_path, "-c", "copy",
                       "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", mp4_path]
                result = _run(cmd)
                if (result.returncode != 0 or not os.path.isfile(mp4_path)
                        or os.path.getsize(mp4_path) <= 1024
                        or not SingleDriveDownloadThread._looks_like_mp4(mp4_path)):
                    raise RuntimeError(f"Không đóng gói lại được {os.path.basename(fp)}")
                check = probe_stream(mp4_path, ffprobe)
                if not check.get("vcodec") or (p["has_audio"] and not check.get("has_audio")):
                    raise RuntimeError(f"File chuẩn hóa thiếu luồng: {os.path.basename(fp)}")
                output_codec = str(check.get("vcodec") or "").strip().lower()
                if output_codec not in ("h264", "avc", "avc1"):
                    raise RuntimeError(
                        f"File chuẩn hóa chưa về H.264: {os.path.basename(fp)} ({output_codec})")
                return index, fp, ts_path, mp4_path

            completed = 0
            ready_outputs = []
            with ThreadPoolExecutor(max_workers=self._merge_parallel_workers,
                                    thread_name_prefix="presync") as pool:
                futures = [pool.submit(_one, i, p) for i, p in enumerate(probes)]
                for future in as_completed(futures):
                    index, fp, ts_path, mp4_path = future.result()
                    ready_outputs.append((index, fp, ts_path, mp4_path))
                    completed += 1
                    self.progress_msg.emit(
                        f"✅ Chuẩn hóa trước render: {completed}/{len(probes)} tập")

            # Chỉ thay file gốc sau khi TẤT CẢ tập đều chuẩn hóa thành công.
            # Nếu một tập lỗi, finally dọn file tạm và cả bộ gốc còn nguyên.
            for index, fp, ts_path, mp4_path in sorted(ready_outputs):
                os.replace(mp4_path, fp)
                try: os.remove(ts_path)
                except Exception: pass

            self.finished_signal.emit()
        except Exception as exc:
            self.error_signal.emit(f"Chuẩn hóa trước render thất bại: {exc}")
        finally:
            for path in temp_paths:
                try:
                    if os.path.exists(path): os.remove(path)
                except Exception:
                    pass

# ==========================================
# CÁC LUỒNG XỬ LÝ NỀN (THREADS)
# ==========================================
def _upsize_duju_cover(url):
    """Nâng độ phân giải poster byteimg/duju để KHÔNG bị mờ.
    Ảnh duju hay ở bản thu nhỏ (tplv-shrink:128w, :192w...) -> phóng to lên
    card bị nhòe. Đổi sang bản lớn ~540px cho nét.
    Ví dụ: ...~tplv-shrink:128w -> ...~tplv-shrink:540:0
           ...-tplv-shrink:192w.webp -> ...-tplv-shrink:540:0.webp"""
    if not url:
        return url
    try:
        # dạng shrink:128w / shrink:192w (chỉ rộng) -> shrink:360:0
        url = re.sub(r'shrink:\d+w', 'shrink:360:0', url)
        # dạng shrink:128:0 (rộng nhỏ) -> shrink:360:0 nếu số < 300
        def _bump(m):
            w = int(m.group(1))
            return f'shrink:{max(w,360)}:0' if w < 300 else m.group(0)
        url = re.sub(r'shrink:(\d+):0', _bump, url)
    except Exception:
        pass
    return url

class DujuRankThread(QThread):
    """Lấy phim BXH từ duju.info (nguồn THAM KHẢO) để hiện card đẹp.
    API: https://duju.info/api/rank?sub_id=<bxh>&offset=<n>&limit=<n>
    Mỗi item.series: slug(=series_id chung hongguo), title_vi, cover,
    episode_cnt, video_tag_info_vi. item: score, play_cnt.
    Bấm phim -> ghép series_id sang hongguo để quét & tải."""
    item_loaded_signal = pyqtSignal(dict)
    finished_signal = pyqtSignal()

    def __init__(self, genre_tag, max_movies=40, sub_id=None):
        super().__init__()
        self.genre_tag = genre_tag
        self.max_movies = max_movies
        # sub_id truyền thẳng từ UI (loại + BXH). Nếu không có, suy từ genre_tag
        # cũ (tương thích ngược cho các nút chưa đổi).
        self.sub_id = sub_id or {
            "DUJU_prestige": "ranklist_hot_sc",
            "DUJU_hot":      "ranklist_prestige",
            "DUJU_play":     "ranklist_hot_play_sc",
            "DUJU_search":   "ranklist_hot_search_sc",
            "DUJU_new":      "ranklist_new_rank_sc",
            "DUJU_must":     "ranklist_must_watch",
            "DUJU_followed": "ranklist_followed",
        }.get(genre_tag)

    @staticmethod
    def _fmt_count(n):
        """1402334 -> '1.4M', 92000 -> '92k'."""
        try:
            n = int(n)
        except Exception:
            return ""
        if n >= 1_000_000:
            return f"{n/1_000_000:.1f}M".replace(".0M", "M")
        if n >= 1_000:
            return f"{n/1_000:.0f}k"
        return str(n)

    def run(self):
        sub_id = self.sub_id
        if not sub_id:
            self.finished_signal.emit(); return
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/125.0.0.0 Safari/537.36"),
            "Accept": "application/json",
        }
        seen = set()
        try:
            offset, limit = 0, 30
            while len(seen) < self.max_movies:
                url = (f"https://duju.info/api/rank?sub_id={sub_id}"
                       f"&offset={offset}&limit={limit}")
                res = requests.get(url, headers=headers, timeout=15)
                if res.status_code != 200:
                    break
                items = (res.json() or {}).get("items") or []
                if not items:
                    break
                for it in items:
                    series = it.get("series") or {}
                    sid = str(series.get("slug") or it.get("item_id") or "")
                    if not sid or sid in seen:
                        continue
                    seen.add(sid)
                    tags = series.get("video_tag_info_vi") or ""
                    tag_list = [t.strip() for t in re.split(r'[,·]', tags) if t.strip()][:3]
                    self.item_loaded_signal.emit({
                        "title": (series.get("title_vi") or series.get("title_zh")
                                  or it.get("title") or "Không rõ tên"),
                        "series_id": sid,
                        "total_episodes": int(series.get("episode_cnt") or 0),
                        "cover_url": _upsize_duju_cover(series.get("cover") or ""),
                        "score": str(series.get("score") or it.get("score") or "").strip(),
                        "play_str": self._fmt_count(series.get("play_cnt") or it.get("play_cnt")),
                        "tags": tag_list,
                        "is_local": True,
                        "from_duju": True,
                    })
                    if len(seen) >= self.max_movies:
                        break
                if len(items) < limit:
                    break
                offset += limit
            self.finished_signal.emit()
        except Exception:
            self.finished_signal.emit()

class DujuScheduleThread(QThread):
    """Lấy LỊCH phim sắp ra mắt từ duju.info/schedule (SSR trong HTML).
    Chia theo <section data-day="YYYY-MM-DD">. Mỗi phim: /schedule/<id>,
    cardTitle/alt=tên Việt, img=poster, posterTime=giờ chiếu.
    Phim sắp ra mắt CHƯA có trên hongguo -> chỉ xem trước, không tải."""
    days_ready = pyqtSignal(list)      # [(date, label, count), ...]
    item_loaded_signal = pyqtSignal(dict)
    finished_signal = pyqtSignal()

    def __init__(self, want_date=None):
        super().__init__()
        self.want_date = want_date

    def run(self):
        headers = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")}
        try:
            r = requests.get("https://duju.info/schedule", headers=headers, timeout=20)
            if r.status_code != 200:
                self.finished_signal.emit(); return
            html = r.text

            days = []
            for m in re.finditer(
                r'data-chip="(\d{4}-\d{2}-\d{2})"[\s\S]{0,200}?dayChipDay">([^<]+)</span>'
                r'[\s\S]{0,120}?dayChipCount">(\d+)', html):
                days.append((m.group(1), m.group(2).strip(), int(m.group(3))))
            if not days:
                seen_d = set()
                for m in re.finditer(r'data-day="(\d{4}-\d{2}-\d{2})"', html):
                    if m.group(1) not in seen_d:
                        seen_d.add(m.group(1)); days.append((m.group(1), m.group(1), 0))
            self.days_ready.emit(days)

            sections = {}
            for p in re.split(r'<section\b', html)[1:]:
                md = re.search(r'data-day="(\d{4}-\d{2}-\d{2})"', p[:300])
                if md:
                    sections[md.group(1)] = p

            target = self.want_date or (days[0][0] if days else None)
            sec = sections.get(target, "")
            if not sec:
                self.finished_signal.emit(); return

            # Nếu ngày đang xem LÀ HÔM NAY (theo giờ máy) -> ẩn phim đã qua giờ
            # chiếu, chỉ hiện phim sắp tới (giống duju). Ngày tương lai: hiện đủ.
            from datetime import datetime
            now = datetime.now()
            is_today = (target == now.strftime("%Y-%m-%d"))
            cur_minutes = now.hour * 60 + now.minute

            seen = set()
            for m in re.finditer(r'href="/schedule/(\d+)"([\s\S]*?)</a>', sec):
                sid = m.group(1)
                if sid in seen:
                    continue
                seen.add(sid)
                blk = m.group(2)
                mt = re.search(r'cardTitle[^>]*>([^<]+)<', blk) or re.search(r'\balt="([^"]+)"', blk)
                title = mt.group(1).strip() if mt else "Phim sắp ra mắt"
                mi = re.search(r'<img\b[^>]*\bsrc="([^"]+)"', blk)
                poster = _upsize_duju_cover(mi.group(1)) if mi else ""
                mtime = re.search(r'posterTime[^>]*>([^<]+)<', blk)
                showtime = mtime.group(1).strip() if mtime else ""

                # Lọc phim đã qua giờ (chỉ áp dụng cho hôm nay, và chỉ khi đọc
                # được giờ chiếu dạng HH:MM).
                if is_today and showtime:
                    mm = re.match(r'(\d{1,2}):(\d{2})', showtime)
                    if mm:
                        show_minutes = int(mm.group(1)) * 60 + int(mm.group(2))
                        if show_minutes < cur_minutes:
                            continue  # đã qua giờ chiếu -> bỏ

                self.item_loaded_signal.emit({
                    "title": title, "series_id": sid, "total_episodes": 0,
                    "cover_url": poster, "score": "", "play_str": "",
                    "tags": [showtime] if showtime else [],
                    "is_local": True, "from_duju": True,
                    "from_schedule": True, "showtime": showtime,
                })
            self.finished_signal.emit()
        except Exception:
            self.finished_signal.emit()

_DUJU_DETAIL_CACHE = {}


def _duju_parse_info(html, series_id):
    """Đọc nội dung phim chính; không lấy tên/tóm tắt từ phim liên quan."""
    from html import unescape
    from html.parser import HTMLParser
    class DetailParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.info = {'series_id': str(series_id)}
            self.capture = None
            self.end_tag = None
            self.parts = []
            self.meta = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            cls = attrs.get('class', '')
            if tag == 'meta':
                self.meta[attrs.get('property') or attrs.get('name')] = attrs.get('content', '')
            if tag == 'h1' and 'title' not in self.info:
                self.capture, self.end_tag, self.parts = 'title', tag, []
            elif 'descText' in cls and 'intro' not in self.info:
                self.capture, self.end_tag, self.parts = 'intro', tag, []
            elif tag == 'br' and self.capture:
                self.parts.append('\n')
            if tag == 'img' and 'posterImg' in cls and 'cover_url' not in self.info:
                self.info['cover_url'] = unescape(attrs.get('src', ''))
            label = attrs.get('aria-label', '')
            if label.startswith('Bấm để chép tên tiếng Trung:'):
                self.info['original_title'] = label.split(':', 1)[1].strip()

        def handle_data(self, data):
            if self.capture:
                self.parts.append(data)

        def handle_endtag(self, tag):
            if self.capture and tag == self.end_tag:
                self.info[self.capture] = ''.join(self.parts).strip()
                self.capture = None

    parser = DetailParser()
    parser.feed(html)
    info = parser.info
    # H1 xác nhận đây là trang phim, không dùng tiêu đề của trang lỗi/đăng nhập.
    if not info.get('title') or not (info.get('cover_url') or info.get('intro')):
        return {}
    info['intro'] = info.get('intro') or parser.meta.get('description') or parser.meta.get('og:description') or ''
    info['summary_source'] = f'https://duju.info/series/{series_id}'
    return info


def _duju_get_info(series_id):
    sid = str(series_id)
    if not sid.isdigit():
        return {}
    cached = _DUJU_DETAIL_CACHE.get(sid)
    if cached and time.time() - cached[0] < 1800:
        return dict(cached[1])
    try:
        response = requests.get(f'https://duju.info/series/{sid}',
                                headers={'User-Agent': 'Mozilla/5.0'}, timeout=15)
        response.raise_for_status()
        info = _duju_parse_info(response.text, sid)
        if info:
            _DUJU_DETAIL_CACHE[sid] = (time.time(), dict(info))
        return info
    except Exception:
        return {}


class MovieMetadataThread(QThread):
    ready = pyqtSignal(dict)

    def __init__(self, data):
        super().__init__()
        self.data = dict(data)

    def run(self):
        data = dict(self.data)
        info = _duju_get_info(data.get('series_id', ''))
        data.update({key: value for key, value in info.items() if value})
        self.ready.emit(data)


class DujuDetailThread(QThread):
    """Lấy thông tin chi tiết 1 phim từ duju.info/series/<id> (SSR trong HTML).
    Ngày phát hành: aria-label="Lên sóng ngày DD/MM/YYYY".
    Mô tả: <meta name="description">. Diễn viên: actorName/actorRole.
    Thể loại: các tag. Trả 1 dict info qua signal."""
    detail_ready = pyqtSignal(dict)

    def __init__(self, series_id):
        super().__init__()
        self.series_id = str(series_id)

    def run(self):
        info = {"series_id": self.series_id}
        try:
            headers = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")}
            r = requests.get(f"https://duju.info/series/{self.series_id}",
                             headers=headers, timeout=15)
            if r.status_code == 200:
                t = r.text
                # Tên phim (title)
                mt = re.search(r'<title>([^<|]+)', t)
                if mt: info["title"] = mt.group(1).strip()
                # Ngày phát hành (aria-label "Lên sóng ngày ...")
                md = re.search(r'aria-label="[^"]*ngày\s*([\d/\-]+)"', t)
                if not md:
                    md = re.search(r'(\d{2}/\d{2}/\d{4})', t)
                if md: info["release_date"] = md.group(1)
                # Điểm số + độ hot (nếu có)
                msc = re.search(r'"score"\s*:\s*"?([\d.]+)', t) or re.search(r'>([\d.]+)</[^>]*>\s*(?:điểm|<)', t)
                # Mô tả (meta description)
                mdesc = re.search(r'<meta name="description" content="([^"]+)"', t)
                if mdesc: info["intro"] = mdesc.group(1).strip()
                # Ưu tiên tóm tắt đầy đủ trong descText thay vì meta bị rút gọn.
                parsed_info = _duju_parse_info(t, self.series_id)
                info.update(parsed_info)
                if parsed_info:
                    _DUJU_DETAIL_CACHE[self.series_id] = (time.time(), dict(parsed_info))
                # Thể loại: các tag trong detail
                tags = re.findall(r'(?:tag|genre|category)[^"]*"[^>]*>([^<]{2,20})<', t, re.I)
                # dự phòng: lấy các chip thể loại phổ biến
                if not tags:
                    tags = re.findall(r'chip[^>]*>([^<]{2,18})</', t)
                if tags:
                    info["tags"] = [x.strip() for x in tags[:6] if x.strip()]
                # Diễn viên: actorName + actorRole theo cặp
                actors = []
                for mm in re.finditer(
                    r'actorName[^>]*>([^<]+)</div>[\s\S]{0,120}?actorRole[^>]*>([^<]+)</div>', t):
                    actors.append((mm.group(1).strip(), mm.group(2).strip()))
                if actors:
                    info["actors"] = actors[:8]
        except Exception:
            pass
        self.detail_ready.emit(info)

class HotMoviesLoadThread(QThread):
    item_loaded_signal = pyqtSignal(dict)
    finished_signal = pyqtSignal()

    def __init__(self, genre=None):
        super().__init__()
        self.genre = genre

    def run(self):
        try:
            url = f"{SERVER_URL}/api/client/hot_movies"
            params = {}
            if self.genre: params["genre"] = self.genre

            res = requests.get(url, params=params, timeout=20)
            if res.status_code == 200:
                movies = res.json()
                seen_titles = set()
                for m in movies:
                    title = m.get("title", "")
                    if isinstance(title, str) and "\\u" in title:
                        try:
                            title = title.encode('utf-8').decode('unicode_escape')
                            m["title"] = title
                        except: pass

                    key = (m.get("title") or "").strip()
                    if key and key in seen_titles: continue
                    if key: seen_titles.add(key)

                    cover_b64 = m.get("cover_base64")
                    if cover_b64:
                        try: m["img_data"] = _base64.b64decode(cover_b64)
                        except: pass

                    self.item_loaded_signal.emit(m)
            self.finished_signal.emit()
        except Exception:
            self.finished_signal.emit()

class HistoryCoverThread(QThread):
    cover_ready = pyqtSignal(int, bytes)

    def __init__(self, jobs, covers_dir, auth_token=""):
        super().__init__()
        self.jobs = jobs  
        self.covers_dir = covers_dir
        self.auth_token = auth_token

    def _fetch_one(self, job):
        """Tải cover 1 phim. Trả (row, content) hoặc None."""
        row, sid, url = job
        # 0) Cache: đã tải trước đó -> đọc file, khỏi tải lại (nhanh nhất).
        try:
            cpath = os.path.join(self.covers_dir, f"{sid}.img")
            if os.path.exists(cpath) and os.path.getsize(cpath) > 500:
                with open(cpath, 'rb') as f:
                    return (row, f.read())
        except Exception:
            pass

        content = None
        # 1) Poster từ url web (duju/byteimg) -> ưu tiên nếu có url (nhanh, khỏi
        #    hỏi server cho phim không có trong kho).
        if url:
            cu = url
            if cu.startswith("//"):
                cu = "https:" + cu
            if cu.startswith("http"):
                try:
                    rs = requests.get(cu, timeout=8, headers={
                        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                                       "Chrome/125.0.0.0 Safari/537.36"),
                        "Referer": "https://duju.info/",
                        "Accept": "image/webp,image/*,*/*;q=0.8"})
                    if rs.status_code == 200 and rs.content and len(rs.content) > 500:
                        content = rs.content
                except Exception:
                    pass
        # 2) Không có url / tải url lỗi -> thử server (phim trong kho).
        if not content and sid and self.auth_token:
            try:
                rs = requests.get(
                    f"{SERVER_URL}/api/client/cover/{sid}",
                    headers={"Authorization": f"Bearer {self.auth_token}"},
                    timeout=15)
                if rs.status_code == 200 and rs.content and len(rs.content) > 500:
                    content = rs.content
            except Exception:
                pass
        if content:
            try:
                with open(os.path.join(self.covers_dir, f"{sid}.img"), 'wb') as f:
                    f.write(content)
            except Exception:
                pass
            return (row, content)
        return None

    def run(self):
        # Tải SONG SONG nhiều poster cùng lúc (8 luồng) cho nhanh, thay vì tuần
        # tự từng cái (18 ảnh × ~1s = quá lâu). Ảnh xong cái nào emit cái đó.
        from concurrent.futures import ThreadPoolExecutor, as_completed
        try:
            with ThreadPoolExecutor(max_workers=16) as ex:
                futs = [ex.submit(self._fetch_one, j) for j in self.jobs]
                for fu in as_completed(futs):
                    try:
                        res = fu.result()
                    except Exception:
                        res = None
                    if res:
                        self.cover_ready.emit(res[0], res[1])
        except Exception:
            # Dự phòng: nếu ThreadPool lỗi -> tải tuần tự.
            for j in self.jobs:
                res = self._fetch_one(j)
                if res:
                    self.cover_ready.emit(res[0], res[1])


class SearchMoviesThread(QThread):
    results_signal = pyqtSignal(list)
    error_signal = pyqtSignal(str)

    def __init__(self, keyword, auth_token):
        super().__init__()
        self.keyword = keyword
        self.auth_token = auth_token

    # ── Fallback: tìm trực tiếp trên web hongguoduanju.com ────────────────
    # Dùng khi server nội bộ lỗi HOẶC trả về rỗng. Web hongguo nhúng sẵn JSON
    # từng phim trong HTML (SSR) nên requests đọc được, không cần Playwright.
    def _search_duju_vietnamese(self, keyword, timeout=15):
        """Tìm phim trên duju.info bằng tên TIẾNG VIỆT (SSR trong HTML).
        URL: duju.info/search?q=<tên>. Mỗi phim: <a class="search-module_..._card"
        href="/series/<id>">, img=poster, cardTitle=tên Việt.
        series_id chung hongguo -> tải được. Trả list dict đúng format app."""
        from urllib.parse import quote
        url = f"https://duju.info/search?q={quote(keyword)}"
        headers = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")}
        r = requests.get(url, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        html = r.text
        results = []
        seen = set()
        # Tìm TẤT CẢ vị trí "/series/<id>" rồi lấy 1 CỬA SỔ text quanh nó
        # (không dựa vào </a> vì thẻ <a> có thể lồng/đóng sớm -> mất cardTitle).
        for m in re.finditer(r'/series/(\d+)', html):
            sid = m.group(1)
            if sid in seen:
                continue
            seen.add(sid)
            # cửa sổ ~1500 ký tự quanh vị trí để gom đủ img + cardTitle + tags
            win = html[m.start(): m.start() + 1500]

            # Title theo cấu trúc THẬT của duju:
            #  1) <p class="search-module__<hash>_cardTitle">Tên đầy đủ</p>
            #  2) alt của posterImg: <img alt="Tên" class="...posterImg">
            #     (KHÔNG lấy alt="" của posterNen / aria-hidden)
            mt = re.search(
                r'class="[^"]*cardTitle[^"]*"[^>]*>\s*([^<]+?)\s*<', win)
            if not mt:
                # alt của đúng thẻ posterImg (bỏ posterNen alt rỗng)
                mt = re.search(
                    r'alt="([^"]+)"[^>]*class="[^"]*posterImg[^"]*"', win)
            if not mt:
                # dự phòng: alt="..." bất kỳ nhưng phải có nội dung
                mt = re.search(r'alt="([^"]+)"', win)
            title = (mt.group(1).strip() if mt else "")
            if not title or len(title) <= 1:
                title = "Phim"

            # Poster: ưu tiên src của posterImg; nếu không có thì img src đầu tiên
            mi = (re.search(r'class="[^"]*posterImg[^"]*"[^>]*\bsrc="([^"]+)"', win)
                  or re.search(r'\bsrc="([^"]+)"[^>]*class="[^"]*posterImg[^"]*"', win)
                  or re.search(r'<img\b[^>]*\bsrc="(https?://[^"]+)"', win))
            poster = _upsize_duju_cover(mi.group(1)) if mi else ""

            # Số tập: dò nếu duju có nhúng (episode_cnt / "N tập" / "Tập N")
            eps = 0
            me = (re.search(r'"episode_cnt"\s*:\s*"?(\d+)"?', win)
                  or re.search(r'(\d+)\s*[Tt]ập', win)
                  or re.search(r'[Tt]ập\s*(\d+)', win))
            if me:
                try:
                    eps = int(me.group(1))
                except Exception:
                    eps = 0

            results.append({
                "series_id": sid,
                "title": title,
                "total_episodes": eps,
                "cover_url": poster,
                "is_local": True,
                "from_duju": True,
            })
        return results

    def _search_web_hongguo(self, keyword, timeout=15):
        from urllib.parse import quote
        url = f"https://hongguoduanju.com/search/{quote(keyword)}"
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/125.0.0.0 Safari/537.36"),
            "Accept-Language": "vi,en;q=0.9,zh-CN;q=0.8",
        }
        r = requests.get(url, headers=headers, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"web HTTP {r.status_code}")
        return self._parse_hongguo_html(r.text)

    def _parse_hongguo_html(self, html):
        """Bóc list phim từ JSON video_data nhúng trong HTML search.
        Mỗi phim: "series_id":"..","episode_cnt":N,"series_title":"..",
        "series_cover":"..". episode_cnt đi ĐÚNG cặp series_id -> số tập chuẩn.
        Trả về list dict đúng format app cần (title/series_id/total_episodes/
        cover_url/is_local)."""
        def _unescape(s):
            if not s:
                return s
            try:
                return json.loads('"' + s + '"')
            except Exception:
                return s.replace('\\u002F', '/').replace('\\/', '/')

        results = []
        seen = set()
        for m in re.finditer(r'"series_id"\s*:\s*"(\d+)"', html):
            sid = m.group(1)
            if sid in seen:
                continue
            win = html[m.start(): m.start() + 900]
            m_ttl = re.search(r'"series_title"\s*:\s*"([^"]+)"', win)
            if not m_ttl:
                continue  # object không phải phim
            m_cnt = re.search(r'"episode_cnt"\s*:\s*"?(\d+)"?', win)
            m_cov = re.search(r'"series_cover"\s*:\s*"([^"]+)"', win)
            seen.add(sid)
            results.append({
                "series_id": sid,
                "title": _unescape(m_ttl.group(1)),
                "total_episodes": int(m_cnt.group(1)) if m_cnt else 0,
                "cover_url": _unescape(m_cov.group(1)) if m_cov else "",
                # Đánh dấu để khách CHƯA VIP (test) vẫn thấy phim tìm từ web.
                "is_local": True,
                "from_web": True,   # cờ nội bộ: biết phim đến từ fallback web
            })
        return results

    def run(self):
        # 1) Thử server nội bộ trước
        server_results = None
        server_ok = False
        try:
            url = f"{SERVER_URL}/api/client/search"
            params = {"keyword": self.keyword}
            headers = {"Authorization": f"Bearer {self.auth_token}"}
            res = requests.get(url, params=params, headers=headers, timeout=15)
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success":
                    server_results = data.get("data", [])
                    server_ok = True
        except Exception:
            server_ok = False

        # 2) Server OK và CÓ kết quả -> trả luôn
        if server_ok and server_results:
            self.results_signal.emit(server_results)
            return

        # 3) Server lỗi HOẶC rỗng -> tìm trên DUJU (tên Việt) + HONGGUO (tên Trung),
        #    gộp lại, lọc trùng theo series_id. Gõ Việt hay Trung đều ra.
        combined = []
        seen_sid = set()
        by_sid = {}          # sid -> dict item (để bổ sung số tập chéo nguồn)
        # 3a) duju - tên tiếng Việt
        try:
            for it in self._search_duju_vietnamese(self.keyword):
                sid = str(it.get("series_id"))
                if sid and sid not in seen_sid:
                    seen_sid.add(sid); combined.append(it); by_sid[sid] = it
        except Exception:
            pass
        # 3b) hongguo - tên tiếng Trung. Cùng series_id -> LẤY SỐ TẬP bù cho duju
        #     (duju hay thiếu số tập). Khác series_id -> thêm mới.
        try:
            for it in self._search_web_hongguo(self.keyword):
                sid = str(it.get("series_id"))
                if not sid:
                    continue
                if sid in seen_sid:
                    # đã có (từ duju): bù số tập nếu duju đang 0
                    prev = by_sid.get(sid)
                    if prev and not prev.get("total_episodes"):
                        prev["total_episodes"] = it.get("total_episodes", 0)
                else:
                    seen_sid.add(sid); combined.append(it); by_sid[sid] = it
        except Exception:
            pass

        if combined:
            self.results_signal.emit(combined)
            return

        # 4) Cả hai đều không có -> báo theo tình huống
        if server_ok:
            # server chạy nhưng không có phim, web cũng không -> thực sự rỗng
            self.results_signal.emit([])
        else:
            self.error_signal.emit("Máy chủ đang quá tải. Vui lòng chờ 1-2 phút rồi bấm lại nhé!")


def _hg_find_detail(data, expected_id):
    """Only accept named series matching the requested ID, never recommendations."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            sid = item.get('series_id')
            if (isinstance(sid, str) and sid == expected_id
                    and isinstance(item.get('series_name'), str)
                    and item['series_name'].strip()):
                return item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


def _hg_parse_html(html, expected_id):
    decoder = json.JSONDecoder()
    for match in re.finditer(r'(?:window\s*\.\s*)?_ROUTER_DATA\s*=\s*', html):
        try:
            data, _ = decoder.raw_decode(html[match.end():].lstrip())
            detail = _hg_find_detail(data, expected_id)
            if detail:
                return detail
        except (ValueError, TypeError):
            continue
    return None


def _hg_browser_detail(url, expected_id):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError('Thiếu Playwright trong Python chạy ứng dụng. '
                           'Cài bằng: python -m pip install playwright') from exc
    found = []
    with sync_playwright() as pw:
        browser = None
        for channel in ('chrome', 'msedge', None):
            try:
                options = {'headless': True}
                if channel:
                    options['channel'] = channel
                browser = pw.chromium.launch(**options)
                break
            except Exception:
                continue
        if browser is None:
            raise RuntimeError('Không khởi động được Chrome/Edge. Cài Chrome hoặc chạy: '
                               'python -m playwright install chromium')
        try:
            context = browser.new_context(locale='zh-CN')
            page = context.new_page()
            page.set_default_timeout(5000)

            def collect(response):
                host = (urlparse(response.url).hostname or '').lower()
                if not (host == 'hongguoduanju.com' or host.endswith('.hongguoduanju.com')):
                    return
                if response.request.resource_type not in ('xhr', 'fetch'):
                    return
                try:
                    detail = _hg_find_detail(response.json(), expected_id)
                    if detail:
                        found.append(detail)
                except Exception:
                    pass

            page.on('response', collect)
            deadline = time.monotonic() + 60
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=30000)
            except Exception:
                # A slow optional resource must not discard already received data.
                pass
            while time.monotonic() < deadline:
                if found:
                    return found[0]
                try:
                    detail = _hg_parse_html(page.content(), expected_id)
                    if detail:
                        return detail
                    # Serialize in the page to preserve string IDs and avoid handles.
                    raw = page.evaluate('() => JSON.stringify(window._ROUTER_DATA || null)')
                    detail = _hg_find_detail(json.loads(raw), expected_id)
                    if detail:
                        return detail
                    page.wait_for_timeout(500)
                except Exception:
                    if page.is_closed():
                        break
            raise RuntimeError('Trang đã mở nhưng chưa trả dữ liệu phim sau 60 giây. '
                               'Hãy mở link trong Chrome kiểm tra đăng nhập/xác minh '
                               'hoặc phim còn khả dụng, rồi thử lại. Không tạo lượt tải khi thiếu dữ liệu.')
        finally:
            browser.close()


def _hg_episode_count(detail):
    info = detail.get('series_episode_info') or {}
    # Released count takes precedence over planned total for ongoing series.
    for value in (info.get('episode_cnt'), info.get('episode_total_cnt'), detail.get('episode_cnt')):
        try:
            count = int(value)
            if count > 0:
                return count
        except (ValueError, TypeError):
            pass
    match = re.search(r'(\d+)', str(detail.get('episode_right_text') or ''))
    if match:
        return int(match.group(1))
    videos = detail.get('vid_list')
    return len(videos) if isinstance(videos, list) else 0


def _hg_safe_name(value, fallback="Phim"):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(value or '')).strip().rstrip('. ')
    name = name[:120].rstrip('. ') or fallback
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', name, re.I):
        name = '_' + name
    return name


def _hg_movie_folder(root, series_id, title):
    sid = _hg_safe_name(series_id, 'unknown')
    return os.path.join(root, sid)


def _hg_episode_filename(folder, title, episode_number):
    number = int(episode_number)
    name = f"{_hg_safe_name(title)} - Tập {number:02d}.mp4"
    # Nhận diện tập cũ để không tải trùng hoặc làm hỏng quy trình xử lý tiếp.
    legacy = f"Tap_{number:02d}.mp4"
    legacy_path = os.path.join(folder, legacy)
    if not os.path.exists(os.path.join(folder, name)) and os.path.isfile(legacy_path) and os.path.getsize(legacy_path) > 1024:
        return legacy
    return name


def _hg_summary(detail):
    from html import unescape
    for key in ('series_intro', 'series_description', 'series_desc', 'description',
                'intro', 'abstract', 'summary', 'synopsis'):
        value = detail.get(key)
        if isinstance(value, str) and value.strip():
            value = re.sub(r'<br\s*/?>|</p>', '\n', value, flags=re.I)
            return unescape(re.sub(r'<[^>]+>', '', value)).strip()
    return ''


class MovieAssetsThread(QThread):
    message = pyqtSignal(str)

    def __init__(self, folder, data, save_cover=True, save_summary=True, covers_dir=''):
        super().__init__()
        self.folder = folder
        self.data = dict(data)  # Không phụ thuộc tab đang xem khi chuyển phim.
        self.save_cover = save_cover
        self.save_summary = save_summary
        self.covers_dir = covers_dir

    def run(self):
        data = self.data
        title = data.get('title') or data.get('series_id') or 'Phim'
        sid = str(data.get('series_id') or '')
        safe_title = _hg_safe_name(title)
        headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://hongguoduanju.com/'}
        try:
            os.makedirs(self.folder, exist_ok=True)
            summary = _hg_summary(data)
            cover_url = data.get('cover_url') or ''
            if sid.isdigit() and ((self.save_summary and not summary) or (self.save_cover and not cover_url)):
                try:
                    response = requests.get('https://hongguoduanju.com/detail',
                        params={'series_id': sid}, headers=headers, timeout=20)
                    response.raise_for_status()
                    detail = _hg_parse_html(response.text, sid) or {}
                    summary = summary or _hg_summary(detail)
                    cover_url = cover_url or detail.get('series_cover') or ''
                except Exception:
                    pass
            if self.save_summary:
                try:
                    if not summary and sid.isdigit():
                        info = _duju_get_info(sid)
                        summary = info.get('intro') or ''
                        if summary:
                            data['summary_source'] = info.get('summary_source', '')
                    if summary:
                        path = os.path.join(self.folder, f'{safe_title} - Tom tat.txt')
                        with open(path, 'w', encoding='utf-8-sig') as out:
                            origin = data.get('original_title') or title
                            source_url = data.get('summary_source') or f'https://hongguoduanju.com/detail?series_id={sid}'
                            out.write(f'{title}\nTên gốc: {origin}\nID: {sid}\nNguồn: {source_url}\n\n{summary}\n')
                        self.message.emit(f'📝 {title}: đã lưu tóm tắt.')
                    else:
                        self.message.emit(f'⚠️ {title}: nguồn chưa có nội dung tóm tắt.')
                except Exception as exc:
                    self.message.emit(f'⚠️ {title}: chưa lưu được tóm tắt ({exc}).')
            if self.save_cover:
                try:
                    for ext in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
                        path = os.path.join(self.folder, safe_title + ext)
                        if os.path.isfile(path) and os.path.getsize(path) > 0:
                            return
                    content = data.get('cover_bytes')
                    if not content and self.covers_dir:
                        cache = os.path.join(self.covers_dir, _hg_safe_name(sid) + '.img')
                        if os.path.isfile(cache):
                            with open(cache, 'rb') as cached:
                                content = cached.read()
                    if not content:
                        if not cover_url:
                            raise ValueError('nguồn chưa có ảnh bìa')
                        if cover_url.startswith('//'):
                            cover_url = 'https:' + cover_url
                        for attempt in range(3):
                            try:
                                response = requests.get(cover_url, headers=headers, timeout=15)
                                response.raise_for_status()
                                content = response.content
                                break
                            except requests.RequestException:
                                if attempt == 2:
                                    raise
                                time.sleep(attempt + 1)
                    if content[4:8] == b'ftyp' or content[:4] == b'\x1a\x45\xdf\xa3':
                        ffmpeg = get_ffmpeg_path()
                        if not ffmpeg:
                            raise ValueError('không tìm thấy ffmpeg để lấy ảnh từ bìa động')
                        with tempfile.TemporaryDirectory(prefix='hongguo_cover_') as temp:
                            video = os.path.join(temp, 'cover.mp4')
                            frame = os.path.join(temp, 'cover.jpg')
                            with open(video, 'wb') as out:
                                out.write(content)
                            subprocess.run([ffmpeg, '-y', '-i', video, '-vframes', '1', '-q:v', '2', frame],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           check=True, timeout=60)
                            with open(frame, 'rb') as out:
                                content = out.read()
                    if content[:8] == b'\x89PNG\r\n\x1a\n': ext = '.png'
                    elif content[:4] == b'RIFF' and content[8:12] == b'WEBP': ext = '.webp'
                    elif content[:6] in (b'GIF87a', b'GIF89a'): ext = '.gif'
                    elif content[:3] == b'\xff\xd8\xff': ext = '.jpg'
                    else: raise ValueError('dữ liệu trả về không phải ảnh hợp lệ')
                    path = os.path.join(self.folder, safe_title + ext)
                    fd, pending = tempfile.mkstemp(prefix='.cover_', dir=self.folder)
                    try:
                        with os.fdopen(fd, 'wb') as out:
                            out.write(content)
                        os.replace(pending, path)
                    finally:
                        if os.path.exists(pending): os.remove(pending)
                    self.message.emit(f'🖼️ {title}: đã lưu ảnh bìa.')
                except Exception as exc:
                    self.message.emit(f'⚠️ {title}: chưa tải được ảnh bìa ({exc}). Bấm tải lại để thử lại.')
        except Exception as exc:
            self.message.emit(f'⚠️ {title}: không lưu được thông tin phim ({exc}).')

class HonggouScanThread(QThread):
    scan_result = pyqtSignal(dict)
    error_signal = pyqtSignal(str)
    url_resolved_signal = pyqtSignal(str) 

    def __init__(self, url, auth_token=""):
        super().__init__()
        self.url = url
        self.auth_token = auth_token  

    def _resolve_to_detail_url(self, url):
        match = re.search(r"(?:https?://)?(?:www\.)?duju\.info/series/(\d+)", url)
        if match:
            return f"https://hongguoduanju.com/detail?series_id={match.group(1)}"
        if "hongguoduanju.com/detail" in url or "hongguoduanju.com/player" in url: return url
        if re.search(r'novelquickapp\.com/s/', url):
            try:
                headers = {"User-Agent": "Mozilla/5.0"}
                resp = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
                url = resp.url
            except: pass 

        decoded = url
        for _ in range(4):
            new_decoded = unquote(decoded)
            if new_decoded == decoded: break
            decoded = new_decoded

        match = re.search(r'"video_series_id"\s*:\s*"(\d+)"', decoded)
        if match: return f"https://hongguoduanju.com/detail?series_id={match.group(1)}"

        try:
            parsed = urlparse(url)
            params = parse_qs(parsed.query)
            zlink = params.get("zlink", [None])[0]
            if zlink:
                zlink_decoded = unquote(zlink)
                zlink_parsed = urlparse(zlink_decoded)
                zlink_params = parse_qs(zlink_parsed.query)
                scheme_raw = zlink_params.get("schemeParams", [None])[0]
                if scheme_raw:
                    scheme_json = json.loads(unquote(scheme_raw))
                    vid = str(scheme_json.get("video_series_id", ""))
                    if vid: return f"https://hongguoduanju.com/detail?series_id={vid}"
        except: pass

        match = re.search(r'video_series_id[=%22":]+(\d{15,25})', decoded)
        if match: return f"https://hongguoduanju.com/detail?series_id={match.group(1)}"
        return url  

    def run(self):
        try:
            self.url = self._resolve_to_detail_url(self.url)
            self.url_resolved_signal.emit(self.url) 

            headers = {"User-Agent": "Mozilla/5.0"}
            html = None
            last_err = None
            for attempt in range(1, 4):
                try:
                    resp = requests.get(self.url, headers=headers, timeout=30)
                    resp.raise_for_status()
                    html = resp.text
                    break
                except Exception as e:
                    last_err = e
                    if attempt < 3:
                        time.sleep(attempt * 2)
            if html is None:
                self.error_signal.emit(
                    f"Web nguồn đang lỗi (đã thử 3 lần): {str(last_err)}\n"
                    f"Web hongguoduanju có thể đang bận. Hãy thử lại sau ít phút.")
                return

            parsed = urlparse(self.url)
            expected_id = parse_qs(parsed.query).get("series_id", [""])[0]
            if not expected_id:
                match = re.search(r"/(?:detail|player)/(\d+)", parsed.path)
                expected_id = match.group(1) if match else ""
            if not expected_id.isdigit():
                self.error_signal.emit("Link chưa có mã phim hợp lệ (series_id). Hãy sao chép link trang chi tiết phim.")
                return
            detail = _hg_parse_html(html, expected_id)
            if not detail:
                try:
                    loader_response = requests.get(
                        "https://hongguoduanju.com/detail",
                        params={"series_id": expected_id, "__loader": "detail_page", "__ssrDirect": "true"},
                        headers={"User-Agent": "Mozilla/5.0", "Referer": self.url}, timeout=25)
                    loader_response.raise_for_status()
                    detail = _hg_find_detail(loader_response.json(), expected_id)
                except (requests.exceptions.RequestException, ValueError):
                    pass
            if not detail:
                try:
                    detail = _hg_browser_detail(self.url, expected_id)
                except Exception as exc:
                    self.error_signal.emit(f"Không đọc được dữ liệu phim: {exc}")
                    return

            series_id = str(detail.get("series_id") or "")
            title = detail.get("series_name") or "Phim không rõ tên"
            cover_url = detail.get("series_cover") or ""
            duju_info = _duju_get_info(series_id)
            original_title = title
            title = duju_info.get("title") or title
            cover_url = duju_info.get("cover_url") or cover_url

            total_episodes = _hg_episode_count(detail)

            # Luồng Hongguo trực tiếp: không tạo job, không poll job_status và
            # không đụng vào kho/R2 hay các cổng BOOM. Số tập lấy từ chính web nguồn;
            # khi bấm tải, link được Momigo cấp trực tiếp cho các tập đã chọn.
            self.scan_result.emit({
                "status": "direct_ready", "job_id": "", "series_id": series_id,
                "title": title, "cover_url": cover_url,
                "intro": duju_info.get("intro") or _hg_summary(detail),
                "original_title": original_title,
                "summary_source": (duju_info.get("summary_source") if duju_info.get("intro") else self.url),
                "total_episodes": total_episodes, "episodes": []
            })

        except requests.exceptions.RequestException as e: 
            self.error_signal.emit("Máy chủ đang quá tải. Vui lòng chờ 1-2 phút rồi bấm lại nhé!")
        except Exception:
            self.error_signal.emit("Máy chủ đang quá tải. Vui lòng chờ 1-2 phút rồi bấm lại nhé!")

class JobStatusMonitorThread(QThread):
    update_signal = pyqtSignal(dict)

    def __init__(self, job_id, auth_token=""):
        super().__init__()
        self.job_id = job_id
        self.auth_token = auth_token  
        self.running = True

    def run(self):
        # Hongguo dung che do tai truc tiep. Khong duoc poll job_status nua,
        # ke ca voi tab cu co job_id duoc khoi phuc luc mo ung dung.
        self.running = False
        return

    def stop(self): self.running = False

class StreamDownloadThread(QThread):
    link_ready_signal = pyqtSignal(dict)  
    error_signal = pyqtSignal(str)
    all_done_signal = pyqtSignal()

    def __init__(self, payload, auth_token, endpoint="/api/honggou/direct_download_links"):
        super().__init__()
        self.payload = payload
        self.auth_token = auth_token
        self.endpoint = endpoint

    def run(self):
        try:
            url = f"{SERVER_URL}{self.endpoint}"
            headers = {"Authorization": f"Bearer {self.auth_token}", "Content-Type": "application/json"}
            
            with requests.post(url, json=self.payload, headers=headers, timeout=(15, 300), stream=True) as resp:
                if resp.status_code != 200:
                    try: 
                        err_data = resp.json()
                        err_msg = err_data.get("message") or err_data.get("detail", "Lỗi thanh toán hoặc lấy link")
                    except: 
                        err_msg = f"Máy chủ trả về lỗi: {resp.status_code}"
                    self.error_signal.emit(err_msg)
                    return

                for line in resp.iter_lines():
                    if line:
                        decoded_line = line.decode('utf-8').strip()
                        if decoded_line.startswith("data: "):
                            json_str = decoded_line[6:] 
                            try:
                                data = json.loads(json_str)
                                
                                if data.get("error"):
                                    self.error_signal.emit(data.get("error"))
                                    return
                                    
                                if data.get("status") == "stream_finished":
                                    break
                                    
                                if ("url" in data or data.get("status") == "error") and "episode_number" in data:
                                    self.link_ready_signal.emit(data)
                            except json.JSONDecodeError:
                                continue
                                
            self.all_done_signal.emit()
            
        except Exception as e:
            self.error_signal.emit("Máy chủ đang quá tải. Vui lòng chờ 1-2 phút rồi bấm lại nhé!")

class RetryDeadLinkThread(QThread):
    new_link_signal = pyqtSignal(dict)
    
    def __init__(self, username, job_id, series_id, episode_number, auth_token, direct_mode=True):
        super().__init__()
        self.username = username
        self.job_id = job_id
        self.series_id = series_id
        self.episode_number = episode_number
        self.auth_token = auth_token
        self.direct_mode = direct_mode
        
    def run(self):
        try:
            if self.direct_mode:
                payload = {
                    "username": self.username, "series_id": self.series_id,
                    "episodes": [self.episode_number], "num_episodes": 1,
                    "job_id": ""
                }
                res = requests.post(
                    f"{SERVER_URL}/api/honggou/direct_download_links", json=payload,
                    headers={"Authorization": f"Bearer {self.auth_token}", "Accept": "text/event-stream"},
                    timeout=(15, 300), stream=True)
                if res.status_code != 200:
                    self.new_link_signal.emit({"status": "error", "episode_number": self.episode_number,
                                                "message": f"Server lỗi {res.status_code}"})
                    return
                for raw_line in res.iter_lines():
                    if not raw_line:
                        continue
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line.startswith("data: "):
                        continue
                    try:
                        data = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    if data.get("url"):
                        data["status"] = "success"
                        self.new_link_signal.emit(data)
                        return
                    if data.get("error"):
                        self.new_link_signal.emit({"status": "error", "episode_number": self.episode_number,
                                                    "message": data["error"]})
                        return
                self.new_link_signal.emit({"status": "error", "episode_number": self.episode_number,
                                            "message": "Nguồn không trả link mới."})
                return
            url = f"{SERVER_URL}/api/client/retry_dead_link"
            payload = {
                "username": self.username,
                "job_id": self.job_id,
                "series_id": self.series_id,
                "episode_number": self.episode_number
            }
            res = requests.post(url, json=payload, headers={"Authorization": f"Bearer {self.auth_token}"}, timeout=60)
            if res.status_code == 200:
                self.new_link_signal.emit(res.json())
            else:
                self.new_link_signal.emit({"status": "error", "episode_number": self.episode_number, "message": f"Server lỗi {res.status_code}"})
        except Exception as e:
            self.new_link_signal.emit({"status": "error", "episode_number": self.episode_number, "message": str(e)[:30]})

class BulkQuoteThread(QThread):
    result_signal = pyqtSignal(dict)
    error_signal = pyqtSignal(str)
    def __init__(self, mode, username, auth_token, num_series=0, exclude_ids=None, series_ids=None):
        super().__init__()
        self.mode = mode  
        self.username = username
        self.auth_token = auth_token
        self.num_series = num_series
        self.exclude_ids = exclude_ids or []
        self.series_ids = series_ids or []
    def run(self):
        try:
            hdr = {"Authorization": f"Bearer {self.auth_token}"}
            if self.mode == 'random':
                res = requests.post(f"{SERVER_URL}/api/client/bulk/random_quote",
                    json={"username": self.username, "num_series": self.num_series, "exclude_series_ids": self.exclude_ids},
                    headers=hdr, timeout=30)
            else:
                res = requests.post(f"{SERVER_URL}/api/client/bulk/pick_quote",
                    json={"username": self.username, "series_ids": self.series_ids},
                    headers=hdr, timeout=30)
            data = res.json()
            if res.status_code == 200 and data.get("status") == "success":
                self.result_signal.emit(data)
            else:
                self.error_signal.emit(data.get("message") or f"Lỗi {res.status_code}")
        except Exception as e:
            self.error_signal.emit(str(e))

class BulkConfirmThread(QThread):
    result_signal = pyqtSignal(dict)
    error_signal = pyqtSignal(str)
    def __init__(self, username, token, auth_token):
        super().__init__()
        self.username = username; self.token = token; self.auth_token = auth_token
    def run(self):
        try:
            res = requests.post(f"{SERVER_URL}/api/client/bulk/confirm",
                json={"username": self.username, "token": self.token},
                headers={"Authorization": f"Bearer {self.auth_token}"}, timeout=90)
            data = res.json()
            if res.status_code == 200 and data.get("status") == "success":
                self.result_signal.emit(data)
            else:
                self.error_signal.emit(data.get("message") or f"Lỗi {res.status_code}")
        except Exception as e:
            self.error_signal.emit(str(e))

# ==========================================
# THREAD TẢI VÀ GIẢI MÃ (DECRYPTION)
# ==========================================
class SingleDriveDownloadThread(QThread):
    progress_signal = pyqtSignal(int, int, float)
    done_signal = pyqtSignal(int, str)
    error_signal = pyqtSignal(int, str)
    dead_link_signal = pyqtSignal(int)

    def __init__(self, ep_data, save_folder, auth_token, session, concurrency=1):
        super().__init__()
        self.ep_data = ep_data
        self.save_folder = save_folder
        self.auth_token = auth_token
        self.session = session
        self.concurrency = max(1, concurrency)

    NUM_PARTS = 4

    def _dl_headers(self, needs_decrypt=False):
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Connection": "keep-alive",
        }

    def _download_multipart(self, url, dest_path, needs_decrypt):
        from concurrent.futures import ThreadPoolExecutor

        headers = self._dl_headers(needs_decrypt)
        ep_num = self.ep_data.get("episode_number")

        try:
            with requests.get(url, headers=headers, stream=True, timeout=(15, 30), allow_redirects=True) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", 0))
                accept_ranges = r.headers.get("Accept-Ranges", "").lower()
        except Exception:
            return None

        if total <= 0 or "bytes" not in accept_ranges:
            return None

        MAX_TOTAL_CONN = 16
        parts = max(1, min(self.NUM_PARTS, MAX_TOTAL_CONN // self.concurrency))
        if total < 2 * 1024 * 1024:
            parts = 1

        part_size = total // parts
        ranges = []
        for i in range(parts):
            start = i * part_size
            end = (start + part_size - 1) if i < parts - 1 else (total - 1)
            ranges.append((start, end))

        tmp_files = [dest_path + f".p{i}" for i in range(parts)]
        downloaded_per = [0] * parts
        import threading as _th
        lock = _th.Lock()
        start_time = time.time()
        last_emit = [0.0]

        def _emit_progress():
            done = sum(downloaded_per)
            now = time.time()
            if now - last_emit[0] >= 0.25:
                last_emit[0] = now
                pct = int(done * 100 / total)
                if pct >= 100:
                    pct = 98
                elapsed = now - start_time
                speed = (done / 1024 / 1024) / elapsed if elapsed > 0 else 0
                self.progress_signal.emit(ep_num, pct, speed)

        def _worker(idx, start, end):
            expected = end - start + 1
            last_reason = "?"
            for tries in range(3):
                got = 0
                try:
                    h = dict(headers)
                    h["Range"] = f"bytes={start}-{end}"
                    with requests.get(url, headers=h, stream=True, timeout=(15, 120)) as r:
                        if r.status_code != 206:
                            last_reason = f"status {r.status_code} (cần 206)"
                            raise Exception(last_reason)
                        with open(tmp_files[idx], "wb") as f:
                            for chunk in r.iter_content(chunk_size=1 << 20):
                                if chunk:
                                    f.write(chunk)
                                    got += len(chunk)
                                    with lock:
                                        downloaded_per[idx] += len(chunk)
                                        _emit_progress()
                    if got != expected:
                        last_reason = f"nhận {got}/{expected} byte"
                        raise Exception(last_reason)
                    return None
                except Exception as ex:
                    last_reason = str(ex)
                    with lock:
                        downloaded_per[idx] -= got
                        if downloaded_per[idx] < 0:
                            downloaded_per[idx] = 0
                    try:
                        if os.path.exists(tmp_files[idx]): os.remove(tmp_files[idx])
                    except: pass
                    if tries < 2:
                        time.sleep(1.5)
            return f"mảnh {idx}: {last_reason}"

        reasons = []
        with ThreadPoolExecutor(max_workers=parts) as ex:
            futs = [ex.submit(_worker, i, s, e) for i, (s, e) in enumerate(ranges)]
            for fu in futs:
                res = fu.result()
                if res:
                    reasons.append(res)

        if reasons:
            for tf in tmp_files:
                try:
                    if os.path.exists(tf): os.remove(tf)
                except: pass
            raise Exception("Tải mảnh lỗi -> " + " | ".join(reasons))

        with open(dest_path, "wb") as out:
            for tf in tmp_files:
                with open(tf, "rb") as pf:
                    while True:
                        buf = pf.read(1 << 20)
                        if not buf:
                            break
                        out.write(buf)
                try: os.remove(tf)
                except: pass

        if os.path.getsize(dest_path) != total:
            try: os.remove(dest_path)
            except: pass
            raise Exception("Ghép mảnh sai dung lượng")

        if not self._looks_like_mp4(dest_path):
            try: os.remove(dest_path)
            except: pass
            raise Exception("File tải về không hợp lệ (thiếu moov)")
        return True

    @staticmethod
    def _looks_like_mp4(path):
        try:
            with open(path, "rb") as f:
                head = f.read(64 * 1024)
                if b"ftyp" not in head:
                    return False
                f.seek(max(0, os.path.getsize(path) - 2 * 1024 * 1024))
                tail = f.read()
            return (b"moov" in head) or (b"moov" in tail)
        except Exception:
            return False

    def _download_single(self, url, dest_path, needs_decrypt):
        headers = self._dl_headers(needs_decrypt)
        ep_num = self.ep_data.get("episode_number")
        with requests.get(url, headers=headers, stream=True, timeout=(15, 120)) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))
            downloaded = 0
            start_time = time.time()
            last_emit = 0.0
            with open(dest_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total > 0:
                            now = time.time()
                            if now - last_emit >= 0.25:
                                last_emit = now
                                pct = int(downloaded * 100 / total)
                                if pct >= 100: pct = 98
                                elapsed = now - start_time
                                speed = (downloaded / 1024 / 1024) / elapsed if elapsed > 0 else 0
                                self.progress_signal.emit(ep_num, pct, speed)
        return True

    def run(self):
        ep_num = self.ep_data.get("episode_number")
        try:
            ep_int = int(ep_num)
            file_name = self.ep_data.get("file_name", f"Tap_{ep_int:02d}.mp4")
        except:
            file_name = self.ep_data.get("file_name", f"Tap_{ep_num}.mp4")
            
        url = self.ep_data.get("drive_link")
        aes_key = self.ep_data.get("aes_key", "")
        needs_decrypt = bool(aes_key)
        
        if not url or "error" in url.lower() or "status" in url.lower():
            self.dead_link_signal.emit(ep_num)
            return
            
        file_path = os.path.join(self.save_folder, file_name)
        
        if needs_decrypt:
            enc_path = file_path.replace(".mp4", ".enc.mp4")
            part_path = enc_path + ".part"
        else:
            enc_path = None
            part_path = file_path + ".part"
        
        max_retries = 3
        for attempt in range(max_retries):
            if (os.path.exists(file_path) and os.path.getsize(file_path) > 1024
                    and self._looks_like_mp4(file_path)):
                self.done_signal.emit(ep_num, file_path)
                return
            elif os.path.exists(file_path):
                # File cũ bị cụt/hỏng không được tính là đã tải thành công.
                try: os.remove(file_path)
                except Exception: pass

            try:
                if attempt > 0:
                    self.progress_signal.emit(ep_num, -2, float(attempt))
                    time.sleep(2)  
                
                self.progress_signal.emit(ep_num, 0, 0.0)

                ok = None
                try:
                    ok = self._download_multipart(url, part_path, needs_decrypt)
                except Exception as multi_err:
                    ok = None

                if ok is None:
                    self._download_single(url, part_path, needs_decrypt)

                if os.path.exists(part_path):
                    if needs_decrypt:
                        os.rename(part_path, enc_path)
                        self.progress_signal.emit(ep_num, 99, 0.0)  
                        
                        try:
                            from cenc_decrypt import decrypt_file
                            decrypt_file(enc_path, aes_key, file_path)
                            if os.path.exists(enc_path):
                                os.remove(enc_path)
                            if not self._looks_like_mp4(file_path):
                                try: os.remove(file_path)
                                except Exception: pass
                                raise Exception("File sau giải mã không phải MP4 hợp lệ")
                            self.done_signal.emit(ep_num, file_path)
                            return
                        except Exception as dec_e:
                            raise Exception(f"Lỗi bẻ khóa video: {str(dec_e)}")
                    else:
                        os.rename(part_path, file_path)
                        if not self._looks_like_mp4(file_path):
                            try: os.remove(file_path)
                            except Exception: pass
                            raise Exception("File tải về không phải MP4 hợp lệ")
                        self.done_signal.emit(ep_num, file_path)
                        return
                else:
                    raise Exception("Không ghi được file hệ thống")
                    
            except Exception as e:
                if os.path.exists(part_path):
                    try: os.remove(part_path)
                    except: pass
                if enc_path and os.path.exists(enc_path):
                    try: os.remove(enc_path)
                    except: pass
                
                if attempt == max_retries - 1:
                    try:
                        print(f"[TẢI LỖI] Tập {ep_num}: {e}")
                    except: pass
                    if "Lỗi bẻ khóa video" in str(e):
                        self.error_signal.emit(ep_num, str(e))
                        return
                    self.dead_link_signal.emit(ep_num)
                    return

class DriveDownloadManager(QObject):
    progress_signal = pyqtSignal(int, int, float)  
    done_signal = pyqtSignal(int, str)              
    error_signal = pyqtSignal(int, str)             
    all_done_signal = pyqtSignal(int)               
    dead_link_signal = pyqtSignal(int)

    def __init__(self, episodes, save_folder, auth_token, parent=None, max_concurrent=None,
                 expected_total=0, external_retry=False):
        super().__init__(parent)
        self._pending = list(episodes)
        self.save_folder = save_folder
        self.auth_token = auth_token
        self._workers = []         
        self._success_count = 0
        self._finished_count = 0
        self._successful_eps = set()
        self._failed_eps = set()
        self._all_done_emitted = False
        self.external_retry = bool(external_retry)
        self._paused = False       # cờ tạm dừng: True = không tung worker mới
        self.expected_total = expected_total  
        self.max_concurrent = max_concurrent or MAX_CONCURRENT_DOWNLOADS
        
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://hongguoduanju.com/",
            "Accept": "*/*",
            "Connection": "keep-alive"
        })

    def start(self):
        for _ in range(min(self.max_concurrent, len(self._pending))):
            self._launch_next()

    def pause(self):
        """Tạm dừng: ngừng tung tập mới. Các tập đang tải vẫn chạy cho xong."""
        self._paused = True

    def resume(self):
        """Tiếp tục: tung lại các tập còn trong hàng đợi."""
        if not self._paused:
            return
        self._paused = False
        running = len([w for w in self._workers if w.isRunning()])
        for _ in range(max(0, self.max_concurrent - running)):
            if self._pending:
                self._launch_next()

    def is_paused(self):
        return self._paused

    def add_and_run_episode(self, ep_data):
        ep_num = ep_data.get("episode_number")
        if ep_num in self._successful_eps or ep_num in self._failed_eps:
            return
        self._pending.append(ep_data)
        if self._paused:
            return  # đang tạm dừng thì chỉ xếp hàng, không tải
        if len([w for w in self._workers if w.isRunning()]) < self.max_concurrent:
            self._launch_next()

    def _launch_next(self):
        if self._paused: return
        if not self._pending: return
        ep_data = self._pending.pop(0)
        worker = SingleDriveDownloadThread(ep_data, self.save_folder, self.auth_token, self.session, concurrency=self.max_concurrent)
        worker.progress_signal.connect(self.progress_signal.emit)
        worker.done_signal.connect(self._on_worker_done)
        worker.error_signal.connect(self._on_worker_error)
        worker.dead_link_signal.connect(self._on_worker_dead_link)
        self._workers.append(worker)
        worker.start()

    def _check_all_done(self):
        terminal_count = len(self._successful_eps) + len(self._failed_eps)
        self._finished_count = terminal_count
        self._success_count = len(self._successful_eps)
        if (not self._all_done_emitted
                and terminal_count >= self.expected_total):
            self._all_done_emitted = True
            self.all_done_signal.emit(self._success_count)

    def _on_worker_done(self, ep_num, file_path):
        if ep_num in self._successful_eps or ep_num in self._failed_eps:
            return
        self._successful_eps.add(ep_num)
        self.done_signal.emit(ep_num, file_path)
        self._launch_next()
        self._check_all_done()

    def _on_worker_error(self, ep_num, error_msg):
        # Widget sẽ xin link mới và xếp lại đúng tập này. Chỉ mark_failed khi
        # đã dùng hết số lần retry, tránh kết thúc cả phiên tải quá sớm.
        self.error_signal.emit(ep_num, error_msg)
        if self.external_retry:
            self._launch_next()
        else:
            self.mark_failed(ep_num)

    def _on_worker_dead_link(self, ep_num):
        self.dead_link_signal.emit(ep_num)
        if self.external_retry:
            self._launch_next()
        else:
            self.mark_failed(ep_num)

    def mark_failed(self, ep_num):
        """Đánh dấu thất bại cuối cùng sau khi đã retry hết link mới."""
        if ep_num in self._successful_eps or ep_num in self._failed_eps:
            return
        self._failed_eps.add(ep_num)
        self._launch_next()
        self._check_all_done()

# ==========================================
# STT BATCH THREAD — Tách sub từ file video
# ==========================================
class SttBatchThread(QThread):
    progress_signal = pyqtSignal(str)       
    pct_signal = pyqtSignal(int)            # % tổng cả mẻ tách sub (done/total)
    finished_signal = pyqtSignal(int, int)  

    def __init__(self, file_paths, src_lang="zh-CN", out_lang="vi-VN", use_trans=True, stt_workers=3):
        super().__init__()
        self.file_paths = file_paths
        self.src_lang   = src_lang
        self.out_lang   = out_lang
        self.use_trans  = False
        self.stt_workers = max(1, int(stt_workers))
        self._stop      = False
        # Để luồng điều phối biết chính xác tập nào CapCut thất bại và chỉ
        # chuyển riêng các tập đó sang Whisper, thay vì chạy lại cả bộ.
        self.successful_paths = []
        self.failed_paths = []

    def stop(self):
        self._stop = True

    @staticmethod
    def _ms_to_srt(ms):
        ms = int(ms)
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms,    60_000)
        s, ms = divmod(ms,     1_000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    def run(self):
        try:
            from capcut_tts_api import CapCutClient
            # Không truyền device cố định nữa - dùng CapCutClient() trần y
            # hệt tool CapCut TTS/STT gốc, tránh 1 device_id bị dùng lặp đi
            # lặp lại quá nhiều lần có thể khiến server giảm ưu tiên xử lý.
            client = CapCutClient()
        except Exception as e:
            self.progress_signal.emit(f"❌ Không khởi tạo được CapCutClient: {e}")
            self.failed_paths = list(self.file_paths)
            self.finished_signal.emit(0, len(self.file_paths))
            return

        SUCCEED = {"succeed", "success", "completed", "done"}
        FAIL    = {"failed",  "error",   "fail"}

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _process_one(i, fp):
            if not os.path.exists(fp):
                self.progress_signal.emit(f"[{i+1}] ⏭ Bỏ qua (chưa có): {os.path.basename(fp)}")
                return False

            bname = os.path.basename(fp)
            out_srt = os.path.splitext(fp)[0] + ".srt"
            out_txt = os.path.splitext(fp)[0] + ".txt"

            last_err = ""
            MAX_RETRY = 5
            MAX_POLL = 70  
            for attempt in range(1, MAX_RETRY + 1):  
                if self._stop:
                    return False
                try:
                    self.progress_signal.emit(f"[{i+1}/{len(self.file_paths)}] ⬆️ Upload: {bname} ..." +
                                              (f" (lần {attempt})" if attempt > 1 else ""))
                    upload = client.upload_audio(fp)
                    self.progress_signal.emit(f"[{i+1}] ✅ Upload xong ({upload.duration_ms}ms) · Đang nhận dạng...")

                    stt_res = client.create_stt_task(
                        audio_vid=upload.vid, audio_md5=upload.md5,
                        duration_ms=upload.duration_ms or 10000,
                        language=self.src_lang,
                        translation_language=self.out_lang,
                        use_translation=self.use_trans)

                    tasks = (stt_res.get("data") or {}).get("tasks") or []
                    if not tasks:
                        raise RuntimeError(f"API không trả về task. Resp: {stt_res}")
                    task_id, token = tasks[0]["id"], tasks[0]["token"]

                    result = None; status = ""
                    for _poll in range(MAX_POLL):
                        if self._stop: break
                        time.sleep(2)
                        q = client.query_stt_task(task_id, token)
                        qt = (q.get("data") or {}).get("tasks") or []
                        if not qt: continue
                        status = qt[0].get("status", "")
                        pct = qt[0].get("progress", "")
                        if pct: self.progress_signal.emit(f"[{i+1}] ⏳ {status} | {pct}%")
                        if status in SUCCEED:
                            result = qt[0]; break
                        elif status in FAIL:
                            raise RuntimeError(f"STT fail: {status}")
                    if result is None:
                        raise RuntimeError(f"Timeout nhận dạng STT")

                    subs = client.extract_subtitles({"data": {"tasks": [result]}})
                    srt_lines = []
                    for j, u in enumerate(subs.utterances, 1):
                        t = (u.translated_text if (self.use_trans
                             and hasattr(u, "translated_text") and u.translated_text)
                             else u.text)
                        srt_lines.append(
                            f"{j}\n{self._ms_to_srt(u.start_time)} --> {self._ms_to_srt(u.end_time)}\n{t}\n"
                        )
                    with open(out_srt, "w", encoding="utf-8") as f: f.write("\n".join(srt_lines))
                    with open(out_txt, "w", encoding="utf-8") as f: f.write(subs.full_text)
                    self.progress_signal.emit(f"[{i+1}] 💾 Đã lưu: {os.path.basename(out_srt)}")
                    return True  
                except Exception as e:
                    last_err = str(e)[:100]
                    if attempt < MAX_RETRY:
                        self.progress_signal.emit(f"[{i+1}] 🔄 Lỗi tách sub, thử lại lần {attempt+1}/{MAX_RETRY}: {last_err}")
                        time.sleep(attempt * 3)
            if not self._stop:
                self.progress_signal.emit(f"[{i+1}] ❌ Tách sub lỗi sau {MAX_RETRY} lần: {last_err}")
            return False

        ok = failed = 0
        self.progress_signal.emit(f"🚀 Tách sub song song {self.stt_workers} luồng ({len(self.file_paths)} tập)...")
        self.pct_signal.emit(0)
        _total = max(1, len(self.file_paths))
        with ThreadPoolExecutor(max_workers=self.stt_workers) as ex:
            futs = {ex.submit(_process_one, i, fp): i for i, fp in enumerate(self.file_paths)}
            for fut in as_completed(futs):
                fp = self.file_paths[futs[fut]]
                if self._stop:
                    self.progress_signal.emit("🛑 Đã dừng bởi người dùng.")
                try:
                    if fut.result():
                        ok += 1
                        self.successful_paths.append(fp)
                    else:
                        failed += 1
                        self.failed_paths.append(fp)
                except Exception as e:
                    failed += 1
                    self.failed_paths.append(fp)
                    self.progress_signal.emit(f"⚠️ Lỗi luồng: {str(e)[:80]}")
                self.pct_signal.emit(int((ok + failed) / _total * 100))

        self.finished_signal.emit(ok, failed)

# ==========================================
# BGM PRECOMPUTE THREAD — Tách nhạc nền NGẦM, chạy SONG SONG với bước dịch,
# lưu kết quả vào cache để DubThread dùng lại sau (khỏi tách lại từ đầu lúc
# lồng tiếng, tiết kiệm phần lớn thời gian chờ ở bước lồng tiếng).
# ==========================================
class BgmPrecomputeThread(QThread):
    progress_signal = pyqtSignal(str)
    finished_signal = pyqtSignal()

    def __init__(self, video_paths, use_gpu=False):
        super().__init__()
        self.video_paths = list(video_paths)
        self.use_gpu = use_gpu
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed

        todo = [v for v in self.video_paths
                if os.path.exists(v) and not os.path.exists(_get_vocals_cache_path(v))]

        def _one(video_path):
            if self._stop:
                return
            cache_path = _get_vocals_cache_path(video_path)
            bname = os.path.basename(video_path)
            try:
                ok = _separate_vocals_demucs(
                    video_path, self.use_gpu, cache_path,
                    progress_cb=lambda m: self.progress_signal.emit(f"[Tách nền ngầm] {m}")
                )
            except Exception:
                ok = False
            if ok:
                self.progress_signal.emit(f"⚡ [Tách nền ngầm] Xong: {bname}")
            else:
                self.progress_signal.emit(f"⚠️ [Tách nền ngầm] Lỗi, bỏ qua: {bname} (sẽ tự tách lại lúc lồng tiếng)")

        # Nộp TẤT CẢ video cùng lúc vào pool 5 luồng - số Demucs THẬT SỰ chạy
        # song song do _GLOBAL_DEMUCS_GATE quyết định (khách chỉnh ô "Tách
        # song song" 1-5), ở đây chỉ là số luồng SẴN SÀNG chờ tới lượt.
        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = [ex.submit(_one, v) for v in todo]
            for _ in as_completed(futs):
                pass

        self.finished_signal.emit()

# ==========================================
# BGM STANDALONE THREAD — Xuất video RIÊNG chỉ có giọng gốc, KHÔNG nhạc nền.
# Dùng khi khách tick "Tách nhạc nền" nhưng KHÔNG tick "Lồng tiếng" - tức chỉ
# muốn bản không nhạc nền, không cần lồng tiếng gì cả. Chạy nhiều video song
# song theo số khách chọn ở ô "Tách song song" (qua _GLOBAL_DEMUCS_GATE).
# ==========================================
class BgmStandaloneThread(QThread):
    progress_signal = pyqtSignal(str)
    finished_signal = pyqtSignal(int, int)

    def __init__(self, video_paths, use_gpu=False, del_original=False):
        super().__init__()
        self.video_paths = list(video_paths)
        self.use_gpu = use_gpu
        self.del_original = del_original
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import subprocess as _sp, sys as _sys

        ffmpeg = get_ffmpeg_path()
        if not ffmpeg:
            self.progress_signal.emit("❌ Không tìm thấy ffmpeg!")
            self.finished_signal.emit(0, len(self.video_paths)); return

        si = None
        if _sys.platform == "win32":
            si = _sp.STARTUPINFO()
            si.dwFlags |= _sp.STARTF_USESHOWWINDOW

        ok_lock = _threading_global.Lock()
        ok = failed = 0

        def _tally(result):
            nonlocal ok, failed
            if result is None:
                return
            with ok_lock:
                if result: ok += 1
                else: failed += 1

        def _one(idx, video_path):
            if self._stop:
                return None
            if not os.path.exists(video_path):
                self.progress_signal.emit(f"[{idx+1}] ⏭ Bỏ qua: thiếu file")
                return False

            bname = os.path.basename(video_path)
            temp_vocals = video_path + ".tmp_vocals.wav"
            try:
                ok_sep = _separate_vocals_demucs(
                    video_path, self.use_gpu, temp_vocals,
                    progress_cb=lambda m: self.progress_signal.emit(f"[{idx+1}] {m}")
                )
                if not ok_sep:
                    self.progress_signal.emit(f"[{idx+1}] ❌ Lỗi tách nhạc nền: {bname}")
                    return False

                out_video = os.path.splitext(video_path)[0] + "_vocals.mp4"
                res = _sp.run(
                    [ffmpeg, "-y", "-i", video_path, "-i", temp_vocals,
                     "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                     "-c:a", "aac", "-b:a", "192k", "-shortest", out_video],
                    startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.PIPE
                )
                if res.returncode != 0 or not os.path.exists(out_video):
                    self.progress_signal.emit(f"[{idx+1}] ❌ Lỗi ghép video: {bname}")
                    return False

                if self.del_original:
                    try:
                        os.remove(video_path)
                        os.rename(out_video, video_path)
                        self.progress_signal.emit(f"[{idx+1}] ✅ Xong! Đã ghi đè: {bname} (không nhạc nền)")
                    except Exception as e:
                        self.progress_signal.emit(f"[{idx+1}] ⚠️ Xong nhưng lỗi ghi đè: {str(e)[:100]}")
                else:
                    self.progress_signal.emit(f"[{idx+1}] ✅ Xong! → {os.path.basename(out_video)}")
                return True
            except Exception as e:
                self.progress_signal.emit(f"[{idx+1}] ❌ Lỗi {bname}: {str(e)[:120]}")
                return False
            finally:
                try:
                    if os.path.exists(temp_vocals): os.remove(temp_vocals)
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = {ex.submit(_one, idx, v): idx for idx, v in enumerate(self.video_paths)}
            for fut in as_completed(futs):
                _tally(fut.result())

        self.finished_signal.emit(ok, failed)

# ==========================================
# DUB THREAD — Lồng tiếng từ SRT vào video
# ==========================================
class DubThread(QThread):
    progress_signal = pyqtSignal(str)
    pct_signal = pyqtSignal(str, int)        # (video_path, % thật 0..100) của 1 tập
    finished_signal = pyqtSignal(int, int)   

    def __init__(self, tasks, voice_type="BV074_streaming", rate="1.0", pitch="+0Hz", mute_original=True, orig_volume=15, remove_bgm=False, use_gpu=False, tts_workers=4, pekka_api_key=""):
        super().__init__()
        self.tasks      = tasks
        self.voice_type = voice_type
        self.rate       = rate
        self.pitch      = pitch
        self.pekka_api_key = pekka_api_key   # Đổi thành Pekka
        self.tts_workers = max(1, int(tts_workers))
        self.mute_original = mute_original
        self.remove_bgm = remove_bgm
        self.use_gpu = use_gpu
        try:
            self.orig_volume = max(0, min(100, int(orig_volume)))
        except Exception:
            self.orig_volume = 15
        self._stop      = False

    def stop(self): self._stop = True

    @staticmethod
    def _ms_to_srt(ms):
        ms = int(ms)
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms,    60_000)
        s, ms = divmod(ms,     1_000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    @staticmethod
    def _parse_srt(srt_path):
        import re
        entries = []
        with open(srt_path, encoding="utf-8", errors="ignore") as f:
            raw = f.read()
        blocks = re.split(r"\n\s*\n", raw.strip())
        for block in blocks:
            lines = block.strip().splitlines()
            if len(lines) < 3: continue
            try:
                time_line = lines[1]
                m = re.match(
                    r"(\d+):(\d+):(\d+)[,\.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,\.](\d+)",
                    time_line)
                if not m: continue
                g = [int(x) for x in m.groups()]
                start_ms = g[0]*3600000 + g[1]*60000 + g[2]*1000 + g[3]
                end_ms   = g[4]*3600000 + g[5]*60000 + g[6]*1000 + g[7]
                text = " ".join(lines[2:]).strip()
                if text: entries.append((start_ms, end_ms, text))
            except Exception: pass
        return entries

    def run(self):
        import urllib.request, shutil, json, threading
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from pydub import AudioSegment
        from pydub.effects import speedup

        is_neural = "Neural" in self.voice_type
        is_pekka = self.voice_type.startswith(PEKKA_PREFIX)   # Sửa is_vbee thành is_pekka

        # QUAN TRỌNG: chỉ khởi tạo CapCutClient khi THẬT SỰ cần dùng giọng
        # CapCut. Nếu khách chọn giọng 🌐 Edge TTS thì không cần CapCut chút
        # nào - Edge TTS phải chạy độc lập, không phụ thuộc CapCut có đăng
        # nhập/còn hạn hay không.
        client = None
        if not is_neural and not is_pekka:
            try:
                from capcut_tts_api import CapCutClient
                # Không truyền device cố định nữa - dùng CapCutClient() trần
                # y hệt tool CapCut TTS/STT gốc, tránh 1 device_id bị dùng
                # lặp đi lặp lại quá nhiều lần có thể khiến server giảm ưu
                # tiên xử lý (nghi vấn chính gây lồng tiếng chậm hơn tool cũ).
                client = CapCutClient()
            except Exception as e:
                self.progress_signal.emit(f"❌ Không khởi tạo được CapCutClient: {e}")
                self.finished_signal.emit(0, len(self.tasks)); return

        ffmpeg = get_ffmpeg_path()
        if not ffmpeg:
            self.progress_signal.emit("❌ Không tìm thấy ffmpeg! Đặt ffmpeg.exe cùng thư mục.")
            self.finished_signal.emit(0, len(self.tasks)); return

        # [SỬA LỖI] Ép thư viện pydub phải sử dụng đúng ffmpeg.exe đang có
        AudioSegment.converter = ffmpeg

        ok = failed = 0
        ok_lock = threading.Lock()
        SUCCEED = {"succeed","success","completed","done","finish"}
        FAIL    = {"failed","error","fail"}

        def _process_one_task(idx, task):
            """Xử lý lồng tiếng cho ĐÚNG 1 video. Trả về True/False (thành
            công/thất bại). Tách thành hàm riêng để có thể gọi tuần tự (Edge
            TTS) hoặc song song nhiều video cùng lúc (CapCut, xem dưới)."""
            if self._stop:
                return None  # bị hủy giữa chừng, không tính thành công/thất bại

            video_path = task["video"]
            srt_path   = task["srt"]
            if not os.path.exists(video_path) or not os.path.exists(srt_path):
                self.progress_signal.emit(f"[{idx+1}] ⏭ Bỏ qua: thiếu file video hoặc SRT")
                return False

            bname = os.path.basename(video_path)
            self.progress_signal.emit(f"[{idx+1}/{len(self.tasks)}] 🎙 Bắt đầu lồng tiếng: {bname}")
            self.pct_signal.emit(video_path, 0)

            entries = self._parse_srt(srt_path)
            if not entries:
                self.progress_signal.emit(f"[{idx+1}] ⚠️ SRT rỗng: {os.path.basename(srt_path)}")
                return False

            temp_dir = tempfile.mkdtemp(prefix="dub_")
            _vocals_from_cache = False  # khai báo sớm nhất có thể, tránh NameError
            # trong finally nếu lỗi xảy ra trước khi tới đoạn tách nhạc nền bên dưới.
            try:
                total_ms = entries[-1][1] + 500

                combined = AudioSegment.silent(duration=total_ms)
                from concurrent.futures import ThreadPoolExecutor, as_completed

                def _make_one_segment(i, start_ms, end_ms, text):
                    if not text.strip():
                        return (i, start_ms, None)
                    target_dur = end_ms - start_ms
                    seg_path = os.path.join(temp_dir, f"seg_{i:04d}.mp3")
                    last_err = ""
                    for attempt in range(1, 4):  
                        if self._stop:
                            return (i, start_ms, None)
                        try:
                            if is_neural:
                                import asyncio, edge_tts
                                r = float(self.rate)
                                pct = int((r-1.0)*100)
                                _rate_clamped = _clamp_edge_rate(pct)
                                _pitch_clamped = _clamp_edge_pitch(self.pitch)
                                _edge_kwargs = {}
                                if _rate_clamped: _edge_kwargs['rate'] = _rate_clamped
                                if _pitch_clamped: _edge_kwargs['pitch'] = _pitch_clamped
                                async def _run_edge():
                                    comm = edge_tts.Communicate(text=text, voice=self.voice_type, **_edge_kwargs)
                                    await comm.save(seg_path)
                                asyncio.run(_run_edge())
                            elif is_pekka:
                                # Giọng Pekka: voice_type dạng "pekka:<voiceId>"
                                voice_code = self.voice_type[len(PEKKA_PREFIX):]
                                ok_pekka = _pekka_synthesize(
                                    text, voice_code,
                                    self.pekka_api_key,
                                    seg_path,
                                    speed_rate=self.rate,
                                    log=lambda m: self.progress_signal.emit(f"[{idx+1}] Dòng {i+1}: {m}"))
                                if not ok_pekka:
                                    raise RuntimeError("Pekka tổng hợp thất bại")
                            else:
                                # Port Y HỆT logic từ capcut_widget.py (_tts_get_url) đã
                                # xác nhận chạy nhanh - đảm bảo 100% giống hệt, không còn
                                # nghi ngờ có khác biệt tinh vi nào. Thêm log chi tiết từng
                                # lần poll để so sánh trực tiếp thời gian với tool gốc.
                                self.progress_signal.emit(f"[{idx+1}] Dòng {i+1}: Gửi request...")
                                create = client.create_tts_task(texts=text, voice=self.voice_type, rate=self.rate)
                                tasks_r = (create.get("data") or {}).get("tasks") or []
                                if not tasks_r: raise RuntimeError("Không có TTS task")
                                tid, tok = tasks_r[0]["id"], tasks_r[0]["token"]
                                self.progress_signal.emit(f"[{idx+1}] Dòng {i+1}: task_id={tid}")

                                url = None
                                st = ""
                                for _poll_attempt in range(60):
                                    time.sleep(2)  # y hệt tool cũ (2s/lần) để so sánh công bằng
                                    q = client.query_tts_task(tid, tok)
                                    qt = (q.get("data") or {}).get("tasks") or []
                                    if not qt: continue
                                    st = qt[0].get("status", "")
                                    prog = qt[0].get("progress", 0)
                                    self.progress_signal.emit(f"[{idx+1}] Dòng {i+1}: Poll {_poll_attempt+1} | status={st!r} | progress={prog}%")
                                    if st in SUCCEED:
                                        raw = qt[0].get("payload", "{}")
                                        pl = json.loads(raw) if isinstance(raw, str) else raw
                                        subs2 = pl.get("audio_subtitles") or []
                                        if subs2:
                                            url = subs2[0].get("speech_url", "")
                                            if url: break
                                        for k in ("audio_list", "url_list"):
                                            for u in (pl.get(k) or []):
                                                url = (u.get("url") or u.get("audio_url") or u.get("speech_url")) if isinstance(u, dict) else str(u)
                                                if url: break
                                            if url: break
                                        if not url:
                                            raise RuntimeError("Task succeed nhưng không tìm thấy URL")
                                        break
                                    elif st in FAIL:
                                        raise RuntimeError(f"TTS fail: {st}")
                                if not url:
                                    raise RuntimeError(f"Timeout 120s. Status cuối: {st!r}")
                                urllib.request.urlretrieve(url, seg_path)

                            try:
                                audio_seg = AudioSegment.from_file(seg_path, format="mp3")
                            except Exception:
                                wav_path = seg_path + ".wav"
                                _flags = 0x08000000 if os.name == "nt" else 0
                                subprocess.run([ffmpeg, "-y", "-i", seg_path, wav_path],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_flags)
                                audio_seg = AudioSegment.from_file(wav_path, format="wav")
                            cur = len(audio_seg)
                            # CHỐNG ÉP CHỮ: câu đọc dài hơn ô SRT thì tua nhanh
                            # lại cho khớp, NHƯNG chỉ tối đa 1.3× (trước là 1.5×).
                            # Khách đã có thể tự tăng tốc độ đọc (rate) bên TTS,
                            # nên tua thêm quá nhiều ở đây làm giọng bị dí/méo.
                            # Câu nào vượt 1.3× thì chỉ tua tới 1.3× rồi để tràn
                            # nhẹ sang khoảng lặng dòng sau (nghe tự nhiên hơn ép kịch).
                            MAX_SPEEDUP = 1.3
                            if cur > target_dur and target_dur > 0:
                                factor = min(cur/target_dur, MAX_SPEEDUP)
                                if factor > 1.01:
                                    try: audio_seg = speedup(audio_seg, playback_speed=factor)
                                    except Exception: pass
                            elif cur < target_dur:
                                audio_seg += AudioSegment.silent(duration=target_dur-cur)
                            return (i, start_ms, audio_seg)  
                        except Exception as seg_e:
                            last_err = str(seg_e)[:60]
                            if attempt < 3:
                                self.progress_signal.emit(f"[{idx+1}] 🔄 Dòng {i+1} lỗi, thử lại lần {attempt+1}/3...")
                                time.sleep(attempt * 2)  
                    self.progress_signal.emit(f"[{idx+1}] ❌ Dòng {i+1} lỗi sau 3 lần: {last_err}")
                    return (i, start_ms, None)
                
                # Edge TTS: dùng đúng số luồng khách chỉnh ở ô "Luồng" (miễn phí,
                # ít giới hạn). CapCut: LUÔN khóa cứng 4 luồng bất kể khách chỉnh
                # gì trong ô "Luồng" - CapCut có giới hạn API riêng, tăng luồng
                # cao dễ bị lỗi/limit tài khoản.
                # Cả Edge TTS lẫn CapCut đều dùng chung số luồng khách chỉnh ở
                # ô "Luồng". Trước đây CapCut bị khóa cứng 4 luồng để an toàn,
                # nhưng thực tế tool CapCut TTS/STT gốc chạy nhiều luồng hơn
                # vẫn ổn định và nhanh hơn hẳn - bỏ khóa cứng, để khách tự
                # điều chỉnh theo tài khoản/giới hạn API thực tế của họ.
                luong_tts = self.tts_workers
                done_cnt = 0
                segments_to_mix = [] 
                
                with ThreadPoolExecutor(max_workers=luong_tts) as ex:
                    futs = [ex.submit(_make_one_segment, i, s, e, t)
                            for i, (s, e, t) in enumerate(entries)]
                    for fut in as_completed(futs):
                        if self._stop: break
                        i, start_ms, seg = fut.result()
                        done_cnt += 1
                        if seg is not None:
                            segments_to_mix.append((start_ms, seg))
                        self.progress_signal.emit(f"[{idx+1}] 🔊 {done_cnt}/{len(entries)} dòng")
                        if entries:
                            self.pct_signal.emit(video_path, int(done_cnt / len(entries) * 70))

                if self._stop:
                    return None
                # Mix theo ĐÚNG mốc thời gian phụ đề: overlay từng câu vào
                # position=start_ms trên nền im lặng dài bằng cả video. Cách này
                # giữ tiếng khớp sub tuyệt đối, kể cả khi 1 câu đọc dài tràn qua
                # khung của nó (câu sau vẫn vào đúng mốc của nó, không bị đẩy).
                #
                # KHÔNG dùng cách nối tiếp (combined += seg) vì khi 1 câu tiếng
                # dài hơn khung sub, current_pos bị đẩy vượt mốc câu kế -> không
                # chèn khoảng lặng -> toàn bộ phần sau chạy sớm dần: "tiếng đi
                # trước, chữ đi sau", lệch tích lũy càng về cuối càng nặng.
                combined = AudioSegment.silent(duration=total_ms)
                segments_to_mix.sort(key=lambda x: x[0])
                for start_ms, seg in segments_to_mix:
                    if self._stop: break
                    combined = combined.overlay(seg, position=start_ms)

                if self._stop:
                    return None

                dub_audio = os.path.join(temp_dir, "dub_final.mp3")
                combined.export(dub_audio, format="mp3")
                self.pct_signal.emit(video_path, 72)
                self.progress_signal.emit(f"[{idx+1}] 🎬 Đang mix vào video bằng ffmpeg...")

                out_video = os.path.splitext(video_path)[0] + "_dubbed.mp4"
                import subprocess as _sp, sys as _sys
                si = None
                if _sys.platform == "win32":
                    si = _sp.STARTUPINFO()
                    si.dwFlags |= _sp.STARTF_USESHOWWINDOW

                # --- TÁCH NHẠC NỀN AN TOÀN BẰNG SUBPROCESS DEMUCS ---------------
                vocals_audio = None
                if getattr(self, "remove_bgm", False):
                    _cache_path = _get_vocals_cache_path(video_path)
                    if os.path.exists(_cache_path):
                        # Đã có sẵn từ BgmPrecomputeThread (tách ngầm song song
                        # lúc đang dịch) -> dùng luôn, khỏi tách lại từ đầu,
                        # tiết kiệm gần như toàn bộ thời gian chờ Demucs ở đây.
                        vocals_audio = _cache_path
                        _vocals_from_cache = True
                        self.progress_signal.emit(f"[{idx+1}] ⚡ Dùng vocals đã tách sẵn (cache), bỏ qua bước tách...")
                    else:
                      with _GLOBAL_DEMUCS_GATE:  # khóa GPU dùng chung toàn app, tránh mọi nơi tranh chấp GPU cùng lúc
                        try:
                            self.progress_signal.emit(f"[{idx+1}] 🎵 Đang tách thoại gốc bằng Demucs (Tiến trình độc lập)...")
                        
                            raw_wav = os.path.join(temp_dir, "orig_audio.wav")
                            _sp.run(
                                [ffmpeg, "-y", "-i", video_path, "-vn",
                                 "-acodec", "pcm_s16le", raw_wav],
                                startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL
                            )

                            demucs_out = os.path.join(temp_dir, "demucs_out")
                            # Dùng mdx_extra (KHÔNG có hậu tố _q) vì bản _q cần gói "diffq"
                            # để giải nén weights, mà diffq không có wheel cho Python 3.11 trên
                            # Windows -> pip phải tự biên dịch, cần Visual Studio Build Tools.
                            # mdx_extra chất lượng tương đương, không cần diffq gì cả.
                            model_name = "mdx_extra"
                            _demucs_py = _resolve_demucs_python()
                            stem_name = os.path.splitext(os.path.basename(raw_wav))[0]
                            vocals_path = os.path.join(demucs_out, model_name, stem_name, "vocals.wav")

                            # Danh sách thiết bị sẽ thử theo thứ tự. Nếu khách muốn GPU và
                            # máy đã detect có card thật -> thử "cuda" trước, LỖI thì TỰ RỚT
                            # về "cpu" (fallback thật sự, không crash). Máy không GPU -> chỉ chạy CPU.
                            _want_gpu = getattr(self, "use_gpu", False) and getattr(self, "_has_real_gpu", False)
                            _device_chain = (["cuda", "cpu"] if _want_gpu else ["cpu"])

                            vocals_audio = None
                            _last_err = ""
                            for _device in _device_chain:
                                env = _clean_subprocess_env(_demucs_py)  # tránh xung đột DLL với app Nuitka
                                env["KMP_DUPLICATE_LIB_OK"] = "TRUE"
                                if _device == "cuda":
                                    env.pop("CUDA_VISIBLE_DEVICES", None)
                                    _dev_label = "GPU"
                                else:
                                    # ép torch không thấy GPU + giới hạn luồng CPU cho an toàn máy khách
                                    env["CUDA_VISIBLE_DEVICES"] = "-1"
                                    _n_threads = str(max(1, int(os.cpu_count() * 0.3)))
                                    env["OMP_NUM_THREADS"] = _n_threads
                                    env["MKL_NUM_THREADS"] = _n_threads
                                    env["NUMEXPR_NUM_THREADS"] = _n_threads
                                    env["OPENBLAS_NUM_THREADS"] = _n_threads
                                    _dev_label = "CPU (30% Công suất - An toàn)"

                                if _device == "cuda":
                                    self.progress_signal.emit(f"[{idx+1}] 🚀 Đang thử tách bằng GPU...")

                                cmd_demucs = [
                                    _demucs_py, "-m", "demucs.separate",
                                    "-n", model_name,
                                    "--two-stems", "vocals",
                                    "-d", _device,
                                    "--out", demucs_out,
                                    raw_wav
                                ]
                                res_d = _sp.run(cmd_demucs, env=env, startupinfo=si,
                                                stdout=_sp.PIPE, stderr=_sp.PIPE)

                                if res_d.returncode == 0 and os.path.exists(vocals_path):
                                    vocals_audio = vocals_path
                                    self.progress_signal.emit(f"[{idx+1}] ✅ Tách thoại xong! ({_dev_label})")
                                    break
                                else:
                                    _last_err = res_d.stderr.decode("utf-8", errors="ignore")[-200:]
                                    if _device == "cuda":
                                        # GPU lỗi (hết VRAM, driver cũ, torch không thấy cuda...) -> báo & rớt về CPU
                                        self.progress_signal.emit(
                                            f"[{idx+1}] ⚠️ GPU tách lỗi, tự chuyển sang CPU..."
                                        )
                                    # xóa output dở của lần GPU để lần CPU chạy sạch
                                    try:
                                        if os.path.isdir(demucs_out):
                                            import shutil as _shutil
                                            _shutil.rmtree(demucs_out, ignore_errors=True)
                                    except Exception:
                                        pass

                            if not vocals_audio:
                                raise RuntimeError(_last_err or "Không tạo được vocals.wav")
                        except ImportError:
                            self.progress_signal.emit(f"[{idx+1}] ⚠️ Chưa cài demucs! Bỏ qua tách nhạc.")
                        except Exception as bgm_e:
                            import traceback
                            full_err = traceback.format_exc()
                            # Log full lỗi ra file để debug
                            try:
                                log_path = os.path.join(
                                    os.environ.get("APPDATA", os.path.expanduser("~")),
                                    "BoomStudio", "demucs_error.log"
                                )
                                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                                with open(log_path, "w", encoding="utf-8") as _lf:
                                    _lf.write(full_err)
                            except Exception:
                                pass
                            short = str(bgm_e)[:200]
                            self.progress_signal.emit(
                                f"[{idx+1}] ⚠️ Lỗi Demucs: {short}\n"
                                r"  Chi tiết lỗi đã lưu tại: AppData\Roaming\BoomStudio\demucs_error.log"
                            )

                # ── MIX & GHÉP VÀO VIDEO ──────────────────────────────────────
                if vocals_audio:
                    # Bước 1: Mix vocals.wav vào video gốc → video_vocals.mp4
                    self.pct_signal.emit(video_path, 90)
                    ov = getattr(self, "orig_volume", 15) / 100.0
                    video_vocals = os.path.join(temp_dir, "video_vocals.mp4")
                    self.progress_signal.emit(f"[{idx+1}] 🎵 Đang ghép nhạc nền đã tách vào video...")
                    cmd_vocals = [ffmpeg, "-y",
                                  "-i", video_path,
                                  "-i", vocals_audio,
                                  "-map", "0:v", "-map", "1:a",
                                  "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                                  "-shortest",
                                  video_vocals]
                    res_v = _sp.run(cmd_vocals, startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.PIPE)
                    if res_v.returncode != 0:
                        err = res_v.stderr.decode("utf-8", errors="ignore")[-200:]
                        raise RuntimeError(f"ffmpeg ghép vocals lỗi: {err}")

                    # Bước 2: Mix dub_audio vào video_vocals.mp4 → out_video
                    self.progress_signal.emit(f"[{idx+1}] 🎙 Đang ghép tiếng lồng vào video...")
                    if getattr(self, "mute_original", True):
                        cmd = [ffmpeg, "-y",
                               "-i", video_vocals,
                               "-i", dub_audio,
                               "-map", "0:v", "-map", "1:a",
                               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                               "-shortest",
                               out_video]
                    else:
                        cmd = [ffmpeg, "-y",
                               "-i", video_vocals,
                               "-i", dub_audio,
                               "-filter_complex",
                               f"[0:a]volume={ov:.3f}[orig];[1:a]volume=1.0[dub];[orig][dub]amix=inputs=2:duration=longest:normalize=0[aout]",
                               "-map", "0:v", "-map", "[aout]",
                               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                               out_video]

                elif getattr(self, "mute_original", True):
                    # Không tách nhạc nền → lồng tiếng bình thường
                    cmd = [ffmpeg, "-y",
                           "-i", video_path,
                           "-i", dub_audio,
                           "-map", "0:v", "-map", "1:a",
                           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                           "-shortest",
                           out_video]
                else:
                    ov = getattr(self, "orig_volume", 15) / 100.0
                    cmd = [ffmpeg, "-y",
                           "-i", video_path,
                           "-i", dub_audio,
                           "-filter_complex",
                           f"[0:a]volume={ov:.3f}[orig];[1:a]volume=1.0[dub];[orig][dub]amix=inputs=2:duration=longest:normalize=0[aout]",
                           "-map", "0:v", "-map", "[aout]",
                           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                           out_video]

                if not vocals_audio:
                    self.pct_signal.emit(video_path, 90)
                    res = _sp.run(cmd, startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.PIPE)
                    if res.returncode != 0:
                        err = res.stderr.decode("utf-8", errors="ignore")[-200:]
                        raise RuntimeError(f"ffmpeg lỗi: {err}")
                else:
                    res = _sp.run(cmd, startupinfo=si, stdout=_sp.DEVNULL, stderr=_sp.PIPE)
                    if res.returncode != 0:
                        err = res.stderr.decode("utf-8", errors="ignore")[-200:]
                        raise RuntimeError(f"ffmpeg ghép lồng tiếng lỗi: {err}")

                self.pct_signal.emit(video_path, 100)
                self.progress_signal.emit(f"[{idx+1}] ✅ Xong! → {os.path.basename(out_video)}")
                return True

            except Exception as e:
                self.progress_signal.emit(f"[{idx+1}] ❌ Lỗi {bname}: {str(e)[:120]}")
                return False
            finally:
                try: shutil.rmtree(temp_dir)
                except: pass
                # Dọn file cache vocals đã dùng xong (dù thành công hay lỗi),
                # tránh để rác .vocals_cache.wav nằm lại cạnh video mãi mãi.
                if _vocals_from_cache:
                    try:
                        _cp = _get_vocals_cache_path(video_path)
                        if os.path.exists(_cp): os.remove(_cp)
                    except Exception:
                        pass

        # ── ĐIỀU PHỐI: Edge TTS chạy TUẦN TỰ từng video (bản thân nó đã đa
        # luồng ở mức từng câu thoại rồi, không cần thêm lớp song song ở đây).
        # CapCut chạy SONG SONG NHIỀU VIDEO cùng lúc (mặc định 4) để tăng tốc
        # tổng thể, vì mỗi video chỉ dùng 4 luồng/segment (khóa cứng phía trên)
        # -> gộp lại vẫn nằm trong giới hạn an toàn cho API CapCut.
        is_neural_outer = "Neural" in self.voice_type

        def _tally(result):
            nonlocal ok, failed
            if result is None:
                return  # bị hủy giữa chừng, không tính
            with ok_lock:
                if result: ok += 1
                else: failed += 1

        if is_neural_outer:
            for idx, task in enumerate(self.tasks):
                if self._stop:
                    self.progress_signal.emit("🛑 Đã dừng."); break
                _tally(_process_one_task(idx, task))
        else:
            VIDEO_PARALLEL_CAPCUT = 4
            with ThreadPoolExecutor(max_workers=VIDEO_PARALLEL_CAPCUT) as vid_ex:
                futs = {vid_ex.submit(_process_one_task, idx, task): idx
                        for idx, task in enumerate(self.tasks)}
                for fut in as_completed(futs):
                    _tally(fut.result())

        self.finished_signal.emit(ok, failed)

class MovieCard(QFrame):
    """Card phim kiểu duju: poster bo góc + badge điểm số/lượt xem overlay +
    tên phim + thể loại. Dùng làm itemWidget trong QListWidget grid.
    Click -> phát clicked_signal(url). Nút Lưu -> phát save_signal(dict)."""
    clicked_signal = pyqtSignal(str)
    save_signal = pyqtSignal(dict)

    CARD_W = 180
    POSTER_H = 240

    def __init__(self, data, parent=None):
        super().__init__(parent)
        self.url = data.get("url", "")
        self.series_id = str(data.get("series_id", ""))
        self._data = dict(data)   # giữ để lưu
        self._is_schedule = bool(data.get("from_schedule"))
        # Card schedule cao thêm 1 chút để chứa nút Lưu.
        extra = 34 if self._is_schedule else 0
        self.setFixedSize(self.CARD_W, self.POSTER_H + 62 + extra)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("movieCard")
        self.setStyleSheet("""
            #movieCard { background: transparent; border-radius: 12px; }
            #movieCard:hover { background: #1e293b; }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        # --- Poster (bo góc, có overlay badge) ---
        self.poster = QLabel()
        self.poster.setFixedSize(self.CARD_W - 12, self.POSTER_H)
        self.poster.setStyleSheet("background:#0f172a; border-radius:10px;")
        self.poster.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.poster.setText("🎬")
        self._score = str(data.get("score") or "").strip()
        self._play = str(data.get("play_str") or "").strip()
        self._eps = data.get("total_episodes", 0)
        lay.addWidget(self.poster)

        # --- Tên phim (2 dòng) ---
        title = data.get("title", "Không rõ tên")
        self.lbl_title = QLabel(title)
        self.lbl_title.setWordWrap(True)
        self.lbl_title.setStyleSheet("color:#f1f5f9; font-size:12px; font-weight:bold;")
        self.lbl_title.setFixedHeight(32)
        self.lbl_title.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self.lbl_title)

        # --- Thể loại / giờ chiếu (badge nhỏ) ---
        tags = data.get("tags") or []
        if tags:
            self.lbl_tags = QLabel(" · ".join(tags[:2]))
            self.lbl_tags.setStyleSheet("color:#94a3b8; font-size:10px;")
            self.lbl_tags.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            lay.addWidget(self.lbl_tags)

        # --- Nút LƯU (chỉ phim sắp ra mắt) ---
        if self._is_schedule:
            self.btn_save = QPushButton("💾 Lưu phim này")
            self.btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_save.setFixedHeight(26)
            self._set_save_style(False)
            self.btn_save.clicked.connect(self._on_save_clicked)
            lay.addWidget(self.btn_save)

    def _set_save_style(self, saved):
        if saved:
            self.btn_save.setText("✅ Đã lưu")
            self.btn_save.setStyleSheet(
                "QPushButton { background:#059669; color:#fff; font-size:11px; "
                "font-weight:bold; border:none; border-radius:6px; padding:3px; }")
        else:
            self.btn_save.setText("💾 Lưu phim này")
            self.btn_save.setStyleSheet(
                "QPushButton { background:#f59e0b; color:#fff; font-size:11px; "
                "font-weight:bold; border:none; border-radius:6px; padding:3px; }"
                "QPushButton:hover { background:#d97706; }")

    def mark_saved(self, saved=True):
        if hasattr(self, 'btn_save'):
            self._set_save_style(saved)

    def _on_save_clicked(self):
        self.save_signal.emit(self._data)
        self.mark_saved(True)

    def set_poster(self, img_bytes):
        """Nhận bytes ảnh -> vẽ bo góc + overlay badge điểm/lượt/tập."""
        pix = QPixmap()
        if not (pix.loadFromData(img_bytes) and not pix.isNull()):
            return
        w, h = self.poster.width(), self.poster.height()
        pix = pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                         Qt.TransformationMode.SmoothTransformation)
        # crop giữa
        if pix.width() > w or pix.height() > h:
            x = (pix.width() - w) // 2; y = (pix.height() - h) // 2
            pix = pix.copy(x, y, w, h)

        out = QPixmap(w, h); out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, w, h, 10, 10)
        p.setClipPath(path)
        p.drawPixmap(0, 0, pix)

        # overlay badge điểm số (góc trên phải)
        if self._score:
            self._draw_badge(p, w-52, 6, 46, 20, f"⭐{self._score}",
                             QColor(0, 0, 0, 160), QColor("#fbbf24"))
        # badge lượt xem (góc trên trái)
        if self._play:
            self._draw_badge(p, 6, 6, 4+len(self._play)*8+16, 20, f"🔥{self._play}",
                             QColor(0, 0, 0, 160), QColor("#f1f5f9"))
        # badge số tập (góc dưới phải)
        if self._eps:
            txt = f"{self._eps} tập"
            self._draw_badge(p, w-4-(len(txt)*7+14), h-26, len(txt)*7+14, 20, txt,
                             QColor(37, 99, 235, 210), QColor("#ffffff"))
        p.end()
        self.poster.setPixmap(out)
        self.poster.setText("")

    def _draw_badge(self, p, x, y, w, h, text, bg, fg):
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(int(x), int(y), int(w), int(h), 6, 6)
        p.setPen(QPen(fg))
        f = QFont(); f.setPointSize(8); f.setBold(True); p.setFont(f)
        p.drawText(int(x), int(y), int(w), int(h),
                   Qt.AlignmentFlag.AlignCenter, text)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.url:
            self.clicked_signal.emit(self.url)
        super().mousePressEvent(e)


class MultiUrlTextEdit(QTextEdit):
    """Ô dán nhiều dòng: Enter xuống dòng, Ctrl+Enter bắt đầu quét."""
    submit_requested = pyqtSignal()

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and (event.modifiers() & Qt.KeyboardModifier.ControlModifier)):
            self.submit_requested.emit()
            return
        super().keyPressEvent(event)


class HonggouWidget(QWidget):
    balance_changed = pyqtSignal(int)
    refresh_stats_signal = pyqtSignal()
    quota_used_signal = pyqtSignal()

    # Map LOẠI phim -> {BXH: sub_id duju}. Mỗi loại có số BXH khác nhau.
    DUJU_CATEGORIES = [
        ("Phim ngắn", "short"),
        ("Người thật", "human"),
        ("Hoạt hình", "comic"),
        ("Phim AI", "ai"),
    ]
    DUJU_BXH_ORDER = [
        ("👍 Đề Cử", "prestige"),
        ("🔴 Hồng Quả", "hot"),
        ("📈 Xem Nhiều", "play"),
        ("🔎 Tìm Kiếm Hot", "search"),
        ("🆕 Phim Mới", "new"),
        ("👀 Đáng Xem", "must"),
        ("❤️ Yêu Thích", "followed"),
    ]
    DUJU_SUBID = {
        "short": {
            "prestige": "ranklist_hot_sc", "hot": "ranklist_prestige",
            "play": "ranklist_hot_play_sc", "search": "ranklist_hot_search_sc",
            "new": "ranklist_new_rank_sc", "must": "ranklist_must_watch",
            "followed": "ranklist_followed",
        },
        "human": {
            "prestige": "human_hot_sc", "play": "human_hot_play",
            "search": "human_hot_search", "new": "human_new_rank",
            "must": "human_must_watch", "followed": "human_followed",
        },
        "comic": {
            "prestige": "comic_series_hot_rank", "play": "comic_series_hot_play",
            "new": "comic_series_new_rank",
        },
        "ai": {
            "prestige": "ai_playlet_hot_sc", "play": "ai_playlet_hot_play",
            "search": "ai_playlet_hot_search", "new": "ai_playlet_new_rank",
            "must": "ai_playlet_must_watch", "followed": "ai_playlet_followed",
        },
    }

    def __init__(self, username, expiry="", vip_unlocked=False, parent=None):
        super().__init__(parent)
        self.username = username
        self.expiry = expiry
        self.vip_unlocked = bool(vip_unlocked)
        self.settings = QSettings("BoomStudio", "ClientApp")
        self.auth_token = self.settings.value("auth_token", "")
        
        self.current_series_id = ""
        # Trạng thái tải hàng loạt nhiều tab (xếp hàng lần lượt)
        self._batch_running = False
        self._batch_advancing = False
        self._batch_tab_queue = []
        self._batch_total = 0
        self._batch_done = 0
        # Tối đa 3 BỘ tách sub nền cùng lúc trong chế độ tải hàng loạt.
        self._bg_stt_series_queue = []
        self._bg_stt_series_active = []
        self._batch_waiting_bg_stt = False
        self.current_job_id = ""
        self.current_episodes = []
        self.current_title = ""
        self.current_cover_url = ""
        self.monitor_thread = None
        self._active_threads = []
        self.current_quota = 20
        self._has_real_gpu = False
        # Cập nhật tooltip sau khi detect xong
        QTimer.singleShot(3000, self._update_gpu_tooltip)
        
        default_dl = os.path.join(os.path.expanduser("~"), "Downloads")
        self.save_folder = self.settings.value(f"download_folder_{self.username}", default_dl)
        if not os.path.exists(self.save_folder):
            try: os.makedirs(self.save_folder)
            except: self.save_folder = default_dl
            
        self._setup_ui()
        self.load_hot_movies_shelf()

    def _keep_thread_alive(self, thread):
        self._active_threads.append(thread)
        # Python 3.14/PyQt6 có thể hủy wrapper QThread ngay giữa lúc Qt đang
        # dispatch finished, gây crash Qt6Core.dll (0xc0000409). Giữ worker
        # thêm một nhịp an toàn rồi mới bỏ reference.
        def _release_later(t=thread):
            QTimer.singleShot(1000, lambda worker=t: self._release_active_thread(worker))
        thread.finished.connect(_release_later)

    def _release_active_thread(self, thread):
        try:
            if thread in self._active_threads:
                self._active_threads.remove(thread)
        except Exception:
            pass

    def _is_vip(self):
        return bool(getattr(self, 'vip_unlocked', False))

    def _refresh_vip_status(self):
        try:
            res = requests.get(f"{SERVER_URL}/api/client/vip_status",
                               headers={"Authorization": f"Bearer {self.auth_token}"}, timeout=5)
            if res.status_code == 200:
                self.vip_unlocked = bool(res.json().get("vip_unlocked", False))
        except Exception:
            pass
        return self.vip_unlocked

    def _build_poster_grid(self, series, checkable=False):
        lw = QListWidget()
        lw.setViewMode(QListWidget.ViewMode.IconMode)
        lw.setIconSize(QSize(150, 200))
        lw.setResizeMode(QListWidget.ResizeMode.Adjust)
        lw.setMovement(QListWidget.Movement.Static)
        lw.setDragEnabled(False)
        lw.setDragDropMode(QListWidget.DragDropMode.NoDragDrop)
        lw.setSpacing(10)
        lw.setWordWrap(True)
        lw.setStyleSheet("QListWidget { background:#0f172a; border:none; } QListWidget::item { color:#e2e8f0; }")
        missing = []
        for s in series:
            sid = str(s.get("series_id"))
            title = s.get("title", "?"); eps = s.get("total_episodes", 0)
            it = QListWidgetItem(f"{title}\n({eps} tập)")
            it.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            it.setSizeHint(QSize(170, 260))
            it.setData(Qt.ItemDataRole.UserRole, {"series_id": sid, "title": title, "total_episodes": eps})
            if checkable:
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked if sid in getattr(self, '_pick_selected', {}) else Qt.CheckState.Unchecked)
            lw.addItem(it)
            row = lw.count() - 1
            done = False
            try:
                cpath = os.path.join(self._get_covers_dir(), f"{sid}.img")
                if os.path.exists(cpath):
                    with open(cpath, 'rb') as f: img = f.read()
                    pm = QPixmap()
                    if pm.loadFromData(img) and not pm.isNull():
                        pm = pm.scaled(150, 200, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                        it.setIcon(QIcon(pm)); done = True
            except Exception: pass
            if not done and sid:
                missing.append((row, sid, s.get("cover_url") or ""))
        thread = None
        if missing:
            thread = HistoryCoverThread(missing, self._get_covers_dir(), self.auth_token)
            def _on_ready(r, content, _lw=lw):
                try:
                    item = _lw.item(r)
                    if not item: return
                    pm = QPixmap()
                    if pm.loadFromData(content) and not pm.isNull():
                        pm = pm.scaled(150, 200, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                        item.setIcon(QIcon(pm))
                except Exception: pass
            thread.cover_ready.connect(_on_ready)
            self._keep_thread_alive(thread)
            thread.start()
        return lw, thread

    # ================= MUA TRỌN BỘ =================
    def _open_bulk_menu(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("📦 Mua Trọn Bộ")
        dlg.setMinimumWidth(420)
        dlg.setStyleSheet("QDialog { background-color: #0f172a; }")
        lay = QVBoxLayout(dlg)
        tt = QLabel("Chọn cách mua trọn bộ phim:")
        tt.setStyleSheet("color:#e2e8f0; font-size:14px; padding:6px;")
        lay.addWidget(tt)

        b1 = QPushButton("🎲 Ngẫu Nhiên  —  2.000đ / bộ")
        b1.setStyleSheet("QPushButton { padding:14px; background:#7c3aed; color:white; font-weight:bold; font-size:14px; border:none; border-radius:10px; } QPushButton:hover { background:#6d28d9; }")
        b1.clicked.connect(lambda: (dlg.accept(), self._bulk_random_choose()))
        lay.addWidget(b1)

        b2 = QPushButton("✅ Tự Chọn  —  2.500đ / bộ")
        b2.setStyleSheet("QPushButton { padding:14px; background:#0ea5e9; color:white; font-weight:bold; font-size:14px; border:none; border-radius:10px; } QPushButton:hover { background:#0284c7; }")
        b2.clicked.connect(lambda: (dlg.accept(), self._bulk_pick_open()))
        lay.addWidget(b2)
        dlg.exec()

    def _bulk_random_choose(self):
        dlg = QDialog(self); dlg.setWindowTitle("🎲 Mua Ngẫu Nhiên"); dlg.setMinimumWidth(360)
        dlg.setStyleSheet("QDialog { background-color: #0f172a; }")
        lay = QVBoxLayout(dlg)
        lab = QLabel("Chọn số bộ muốn mua (2.000đ/bộ):")
        lab.setStyleSheet("color:#e2e8f0; font-size:14px; padding:4px;")
        lay.addWidget(lab)
        combo = QComboBox()
        for n in range(10, 101, 10):
            combo.addItem(f"{n} bộ  —  {n*2000:,}đ", n)
        combo.setStyleSheet("QComboBox { padding:10px; font-size:14px; background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:8px; }")
        lay.addWidget(combo)
        row = QHBoxLayout()
        cancel = QPushButton("Hủy"); cancel.clicked.connect(dlg.reject)
        cancel.setStyleSheet("QPushButton { padding:10px 18px; background:transparent; color:#94a3b8; border:1px solid #374151; border-radius:8px; }")
        ok = QPushButton("Bốc phim →"); 
        ok.setStyleSheet("QPushButton { padding:10px 18px; background:#7c3aed; color:white; font-weight:bold; border:none; border-radius:8px; }")
        ok.clicked.connect(dlg.accept)
        row.addStretch(); row.addWidget(cancel); row.addWidget(ok); lay.addLayout(row)
        if dlg.exec() != QDialog.DialogCode.Accepted: return
        num = combo.currentData()

        excl = []
        try:
            for it in self._load_history():
                if it.get('downloaded'): excl.append(str(it.get('series_id')))
        except Exception: pass

        self.btn_bulk.setEnabled(False); self.btn_bulk.setText("⏳ Đang bốc...")
        self.bulk_quote_thread = BulkQuoteThread('random', self.username, self.auth_token, num_series=num, exclude_ids=excl)
        self._keep_thread_alive(self.bulk_quote_thread)
        self.bulk_quote_thread.result_signal.connect(self._on_bulk_quote)
        self.bulk_quote_thread.error_signal.connect(self._on_bulk_error)
        self.bulk_quote_thread.start()

    def _on_bulk_error(self, msg):
        self.btn_bulk.setEnabled(True); self.btn_bulk.setText("📦 Mua Trọn Bộ")
        QMessageBox.warning(self, "Không thực hiện được", msg)

    def _on_bulk_quote(self, data):
        self.btn_bulk.setEnabled(True); self.btn_bulk.setText("📦 Mua Trọn Bộ")
        token = data.get("token"); series = data.get("series", [])
        cost = data.get("cost", 0); num = data.get("num_series", len(series))

        dlg = QDialog(self); dlg.setWindowTitle("Xác nhận mua"); dlg.setMinimumSize(720, 640)
        dlg.setStyleSheet("QDialog { background-color: #0f172a; }")
        lay = QVBoxLayout(dlg)
        head = QLabel(f"Đã chọn <b>{num}</b> bộ")
        head.setStyleSheet("color:#e2e8f0; font-size:15px; padding:4px;")
        lay.addWidget(head)
        grid, _ = self._build_poster_grid(series, checkable=False)
        lay.addWidget(grid, 1)
        money = QLabel(f"💰 Thành tiền: <span style='color:#f59e0b; font-size:22px;'><b>{cost:,}đ</b></span>")
        money.setStyleSheet("color:#e2e8f0; font-size:15px; padding:8px;")
        lay.addWidget(money)
        warn = QLabel("⚠️ Bấm \"Xác nhận & Tải\" sẽ trừ đúng số tiền trên.")
        warn.setStyleSheet("color:#fca5a5; font-size:12px; padding:0 8px 8px 8px;"); warn.setWordWrap(True)
        lay.addWidget(warn)
        row = QHBoxLayout()
        cancel = QPushButton("Hủy"); cancel.clicked.connect(dlg.reject)
        cancel.setStyleSheet("QPushButton { padding:10px 20px; background:transparent; color:#94a3b8; border:1px solid #374151; border-radius:8px; }")
        ok = QPushButton(f"✅ Xác nhận & Tải ({cost:,}đ)"); ok.clicked.connect(dlg.accept)
        ok.setStyleSheet("QPushButton { padding:10px 20px; background:#16a34a; color:white; font-weight:bold; border:none; border-radius:8px; }")
        row.addStretch(); row.addWidget(cancel); row.addWidget(ok); lay.addLayout(row)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._bulk_confirm(token)

    def _bulk_confirm(self, token):
        self.bulk_confirm_thread = BulkConfirmThread(self.username, token, self.auth_token)
        self._keep_thread_alive(self.bulk_confirm_thread)
        self.bulk_confirm_thread.result_signal.connect(self._on_bulk_confirmed)
        self.bulk_confirm_thread.error_signal.connect(self._on_bulk_error)
        self.bulk_confirm_thread.start()

    def _on_bulk_confirmed(self, data):
        result = data.get("series", [])
        if not result:
            QMessageBox.warning(self, "Lỗi", data.get("message") or "Không lấy được link tải."); return
        try: self._refresh_balance()
        except Exception: pass

        self._bulk_queue = list(result)
        self._bulk_done_count = 0
        self._bulk_failed_series = 0
        self._bulk_total = len(result)
        self._bulk_total_eps = sum(len(s.get("episodes", [])) for s in result)
        self._bulk_eps_done = 0

        self._bulk_dlg = QDialog(self)
        self._bulk_dlg.setWindowTitle("📥 Đang tải trọn bộ")
        self._bulk_dlg.setMinimumWidth(460)
        self._bulk_dlg.setStyleSheet("QDialog { background-color: #0f172a; }")
        v = QVBoxLayout(self._bulk_dlg)
        self._bulk_lbl_series = QLabel("Chuẩn bị...")
        self._bulk_lbl_series.setStyleSheet("color:#e2e8f0; font-size:14px; font-weight:bold; padding:4px;")
        self._bulk_lbl_series.setWordWrap(True)
        v.addWidget(self._bulk_lbl_series)
        self._bulk_bar_series = QProgressBar(); self._bulk_bar_series.setStyleSheet("QProgressBar { border:1px solid #334155; border-radius:6px; background:#1e293b; height:20px; text-align:center; color:#e2e8f0; } QProgressBar::chunk { background:#16a34a; border-radius:5px; }")
        v.addWidget(self._bulk_bar_series)
        self._bulk_lbl_overall = QLabel("")
        self._bulk_lbl_overall.setStyleSheet("color:#94a3b8; font-size:12px; padding:4px;")
        v.addWidget(self._bulk_lbl_overall)
        self._bulk_bar_overall = QProgressBar(); self._bulk_bar_overall.setStyleSheet("QProgressBar { border:1px solid #334155; border-radius:6px; background:#1e293b; height:16px; text-align:center; color:#e2e8f0; } QProgressBar::chunk { background:#7c3aed; border-radius:5px; }")
        self._bulk_bar_overall.setMaximum(max(1, self._bulk_total_eps))
        v.addWidget(self._bulk_bar_overall)
        btn_hide = QPushButton("Ẩn (tải tiếp ở nền)")
        btn_hide.setStyleSheet("QPushButton { padding:8px; background:transparent; color:#94a3b8; border:1px solid #374151; border-radius:8px; }")
        btn_hide.clicked.connect(self._bulk_dlg.hide)
        v.addWidget(btn_hide)
        self._bulk_dlg.show()

        self._start_next_bulk_series()

    def _start_next_bulk_series(self):
        if not getattr(self, '_bulk_queue', None):
            try:
                if getattr(self, '_bulk_dlg', None): self._bulk_dlg.close()
                if self._bulk_eps_done == self._bulk_total_eps:
                    QMessageBox.information(self, "Hoàn tất",
                        f"Đã tải đủ {self._bulk_done_count}/{self._bulk_total} bộ ({self._bulk_eps_done}/{self._bulk_total_eps} tập).")
                else:
                    QMessageBox.warning(self, "Tải chưa đủ",
                        f"Đã tải thực tế {self._bulk_eps_done}/{self._bulk_total_eps} tập.\n"
                        f"Có {self._bulk_failed_series} bộ bị thiếu tập hoặc lỗi file.")
            except Exception: pass
            return
        s = self._bulk_queue.pop(0)
        worker = MovieMetadataThread(s)
        worker.ready.connect(self._start_bulk_series)
        self._keep_thread_alive(worker)
        worker.start()

    def _start_bulk_series(self, s):
        sid = str(s.get("series_id")); title = s.get("title") or sid
        eps = s.get("episodes", [])
        if not eps:
            self._bulk_done_count += 1
            self._start_next_bulk_series(); return
        sub = _hg_movie_folder(self.save_folder, sid, title)
        try: os.makedirs(sub, exist_ok=True)
        except Exception: pass
        self._start_movie_assets(sub, dict(s, series_id=sid, title=title))

        eps = [{
            "episode_number": e.get("episode_number"),
            "drive_link": e.get("url") or e.get("drive_link"),
            "aes_key": e.get("aes_key", ""),
            "source": e.get("source", ""),
            "file_name": _hg_episode_filename(sub, title, e.get("episode_number")),
        } for e in eps]

        cur_idx = self._bulk_done_count + 1
        try:
            self._bulk_lbl_series.setText(f"Bộ {cur_idx}/{self._bulk_total}: {title}")
            self._bulk_bar_series.setMaximum(len(eps)); self._bulk_bar_series.setValue(0)
            self._bulk_series_eps_done = 0
            self._bulk_lbl_overall.setText(f"Tổng: {self._bulk_eps_done}/{self._bulk_total_eps} tập")
        except Exception: pass

        th = DriveDownloadManager(eps, sub, self.auth_token, parent=self, max_concurrent=5, expected_total=len(eps))
        def _on_ep_done(ep_num, file_path):
            try:
                self._bulk_series_eps_done += 1
                self._bulk_eps_done += 1
                self._bulk_bar_series.setValue(self._bulk_series_eps_done)
                self._bulk_bar_overall.setValue(self._bulk_eps_done)
                self._bulk_lbl_overall.setText(f"Tổng: {self._bulk_eps_done}/{self._bulk_total_eps} tập")
            except Exception: pass
        def _series_done(_succ=0):
            self._bulk_done_count += 1
            if int(_succ) != len(eps):
                self._bulk_failed_series += 1
            try: self._save_to_history(sid, title, "", total_eps=s.get("total_episodes", len(eps)), downloaded=True)
            except Exception: pass
            self._start_next_bulk_series()
        th.done_signal.connect(_on_ep_done)
        th.all_done_signal.connect(_series_done)
        self._current_bulk_thread = th
        th.start()

    def _bulk_pick_open(self):
        self._pick_selected = {}
        self._pick_page = 1; self._pick_keyword = ""
        try: self.pick_search.clear()
        except Exception: pass
        self._pick_total_lbl.setText("Chọn theo mức 10, 20, 30... bộ")
        try: self._pick_ok.setEnabled(False)
        except Exception: pass
        self.content_stack.setCurrentWidget(self.page_pick)
        self._load_pick_page()

    def _do_pick_search(self):
        self._pick_keyword = self.pick_search.text().strip()
        self._pick_page = 1
        self._load_pick_page()

    def _pick_change_page(self, delta):
        self._pick_page = max(1, self._pick_page + delta)
        self._load_pick_page()

    def _bulk_pick_submit_page(self):
        n = len(self._pick_selected)
        if n == 0:
            QMessageBox.information(self, "Chưa chọn", "Bạn chưa chọn bộ nào."); return
        if n % 10 != 0:
            thieu = 10 - (n % 10)
            QMessageBox.information(self, "Chưa đủ mức", f"Gói tự chọn phải theo mức 10, 20, 30... bộ.\nBạn đang chọn {n} bộ — hãy chọn thêm {thieu} bộ (đủ {n+thieu}) hoặc bỏ bớt về {n - (n%10)} bộ.")
            return
        ids = list(self._pick_selected.keys())
        self.content_stack.setCurrentWidget(self.page_grid)
        self.bulk_quote_thread = BulkQuoteThread('pick', self.username, self.auth_token, series_ids=ids)
        self._keep_thread_alive(self.bulk_quote_thread)
        self.bulk_quote_thread.result_signal.connect(self._on_bulk_quote)
        self.bulk_quote_thread.error_signal.connect(self._on_bulk_error)
        self.bulk_quote_thread.start()

    def _load_pick_page(self):
        try:
            res = requests.get(f"{SERVER_URL}/api/client/catalog",
                params={"username": self.username, "keyword": self._pick_keyword, "page": self._pick_page, "page_size": 40},
                headers={"Authorization": f"Bearer {self.auth_token}"}, timeout=20)
            data = res.json()
        except Exception as e:
            QMessageBox.warning(self, "Máy chủ đang bận",
                                "Máy chủ đang quá tải.\nVui lòng chờ 1-2 phút rồi bấm lại nhé!"); return
        if data.get("status") != "success":
            QMessageBox.warning(self, "Lỗi", data.get("message", "Có lỗi xảy ra")); return
        series = data.get("series", [])
        total = data.get("total", 0); ps = data.get("page_size", 40)
        pages = max(1, (total + ps - 1) // ps)
        self.pick_page_lbl.setText(f"Trang {self._pick_page}/{pages} ({total} bộ)")

        self._pick_list.blockSignals(True)
        self._pick_list.clear()
        pick_missing = []
        for s in series:
            sid = str(s.get("series_id"))
            it = QListWidgetItem(f"{s.get('title','?')}\n({s.get('total_episodes',0)} tập)")
            it.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            it.setSizeHint(QSize(170, 270))
            it.setData(Qt.ItemDataRole.UserRole, {"series_id": sid, "title": s.get("title"), "total_episodes": s.get("total_episodes", 0)})
            self._pick_list.addItem(it)
            if sid in self._pick_selected:
                it.setSelected(True)
            row = self._pick_list.count() - 1
            done = False
            try:
                cpath = os.path.join(self._get_covers_dir(), f"{sid}.img")
                if os.path.exists(cpath):
                    with open(cpath, 'rb') as f: img = f.read()
                    pm = QPixmap()
                    if pm.loadFromData(img) and not pm.isNull():
                        pm = pm.scaled(150, 200, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                        it.setIcon(QIcon(pm)); done = True
            except Exception: pass
            if not done and sid:
                pick_missing.append((row, sid, s.get("cover_url") or ""))
        self._pick_list.blockSignals(False)
        if pick_missing:
            self._pick_cover_thread = HistoryCoverThread(pick_missing, self._get_covers_dir(), self.auth_token)
            def _pk_ready(r, content):
                try:
                    item = self._pick_list.item(r)
                    if not item: return
                    pm = QPixmap()
                    if pm.loadFromData(content) and not pm.isNull():
                        pm = pm.scaled(150, 200, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                        item.setIcon(QIcon(pm))
                except Exception: pass
            self._pick_cover_thread.cover_ready.connect(_pk_ready)
            self._keep_thread_alive(self._pick_cover_thread)
            self._pick_cover_thread.start()

    def _on_pick_item_clicked(self, item):
        meta = item.data(Qt.ItemDataRole.UserRole)
        if not meta: return
        sid = meta["series_id"]
        if sid in self._pick_selected:
            self._pick_selected.pop(sid, None)
            item.setSelected(False)
        else:
            self._pick_selected[sid] = meta
            item.setSelected(True)
        self._update_pick_total()

    def _update_pick_total(self):
        n = len(self._pick_selected); cost = n * 2500
        if n == 0:
            self._pick_total_lbl.setText("Chưa chọn bộ nào")
            self._pick_ok.setEnabled(False)
        elif n % 10 != 0:
            thieu = 10 - (n % 10)
            self._pick_total_lbl.setText(f"Đã chọn {n} bộ — cần chọn thêm {thieu} bộ (đủ {n + thieu}) — {cost:,}đ")
            self._pick_ok.setEnabled(False)
        else:
            self._pick_total_lbl.setText(f"✅ Đã chọn {n} bộ — {cost:,}đ")
            self._pick_ok.setEnabled(True)

    def _bulk_pick_submit(self, dlg):
        if not self._pick_selected:
            QMessageBox.information(self, "Chưa chọn", "Bạn chưa chọn bộ nào."); return
        ids = list(self._pick_selected.keys())
        dlg.accept()
        self.bulk_quote_thread = BulkQuoteThread('pick', self.username, self.auth_token, series_ids=ids)
        self._keep_thread_alive(self.bulk_quote_thread)
        self.bulk_quote_thread.result_signal.connect(self._on_bulk_quote)
        self.bulk_quote_thread.error_signal.connect(self._on_bulk_error)
        self.bulk_quote_thread.start()

    def _get_covers_dir(self):
        d = os.path.join(os.path.expanduser("~"), ".hongguo_covers")
        os.makedirs(d, exist_ok=True)
        return d
        
    def get_covers_dir(self):
        return self._get_covers_dir()

    def _get_history_file(self):
        return os.path.join(os.path.expanduser("~"), f".hongguo_scan_history_{self.username}.json")

    def _load_history(self):
        f = self._get_history_file()
        items = []
        if os.path.exists(f):
            try:
                with open(f, 'r', encoding='utf-8') as fh: items = json.load(fh)
            except Exception: items = []
        now = time.time()
        alive = [it for it in items if it.get('downloaded') or (now - it.get('ts', 0) < 1800)]
        if len(alive) != len(items):
            try:
                with open(f, 'w', encoding='utf-8') as fh: json.dump(alive, fh, ensure_ascii=False, indent=2)
            except Exception: pass
        return alive

    def _get_saved_file(self):
        return os.path.join(os.path.expanduser("~"), f".hongguo_saved_{self.username}.json")

    def _load_saved(self):
        f = self._get_saved_file()
        if os.path.exists(f):
            try:
                with open(f, 'r', encoding='utf-8') as fh: return json.load(fh)
            except Exception: return []
        return []

    def _save_saved(self, items):
        try:
            with open(self._get_saved_file(), 'w', encoding='utf-8') as fh:
                json.dump(items, fh, ensure_ascii=False, indent=2)
        except Exception: pass

    def _add_saved_movie(self, data):
        """Lưu 1 phim quan tâm (từ card Sắp Ra Mắt) để tải sau khi lên sóng."""
        sid = str(data.get("series_id", ""))
        if not sid: return
        items = self._load_saved()
        if any(str(x.get("series_id")) == sid for x in items):
            return  # đã lưu rồi
        items.insert(0, {
            "series_id": sid,
            "title": data.get("title", ""),
            "cover_url": data.get("cover_url", ""),
            "showtime": data.get("showtime", ""),
            "ts": time.time(),
        })
        self._save_saved(items)
        # tải cover về lưu sẵn (để lần sau hiện nhanh)
        try:
            cu = data.get("cover_url", "")
            if cu:
                th = HistoryCoverThread([(0, sid, cu)], self._get_covers_dir(), self.auth_token)
                self._keep_thread_alive(th); th.start()
        except Exception: pass

    def _is_saved(self, series_id):
        sid = str(series_id)
        return any(str(x.get("series_id")) == sid for x in self._load_saved())

    def _remove_saved_movie(self, series_id):
        sid = str(series_id)
        items = [x for x in self._load_saved() if str(x.get("series_id")) != sid]
        self._save_saved(items)

    def _save_to_history(self, series_id, title, cover_url, total_eps=0, cover_bytes=None, downloaded=False):
        if not series_id: return
        series_id = str(series_id)
        if series_id in getattr(self, '_cached_history_ids', set()): return
        try:
            cover_path = os.path.join(self.get_covers_dir(), f"{series_id}.img")
            if cover_bytes and not os.path.exists(cover_path):
                with open(cover_path, 'wb') as f: f.write(cover_bytes)
        except Exception: pass
        
        items = self._load_history()
        items = [it for it in items if str(it.get('series_id')) != series_id]
        items.insert(0, {
            "series_id": series_id,
            "title": title if title else "Phim không rõ tên",
            "cover_url": cover_url,
            "total_episodes": total_eps,
            "ts": time.time(),
            "timestamp": datetime.now().strftime("%H:%M %d/%m/%Y"),
            "downloaded": downloaded
        })
        items = items[:20]
        try:
            with open(self._get_history_file(), 'w', encoding='utf-8') as fh: json.dump(items, fh, ensure_ascii=False, indent=2)
        except Exception: pass
        try: self._render_history_sidebar()
        except Exception: pass

    def _remove_from_history(self, series_id):
        try:
            items = self._load_history()
            new_items = [it for it in items if str(it.get('series_id')) != str(series_id)]
            if len(new_items) != len(items):
                with open(self._get_history_file(), 'w', encoding='utf-8') as fh: json.dump(new_items, fh, ensure_ascii=False, indent=2)
        except Exception: pass

    def _clear_all_history(self):
        items = self._load_history()
        if not items:
            QMessageBox.information(self, "Lịch sử trống", "Chưa có lịch sử tải nào để xóa.")
            return
        reply = QMessageBox.question(
            self, "Xóa toàn bộ lịch sử",
            f"Xóa hết {len(items)} mục trong lịch sử tải?\n\n"
            "(Chỉ xóa danh sách lịch sử — KHÔNG xóa file phim đã tải về máy.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            f = self._get_history_file()
            if os.path.exists(f):
                os.remove(f)
        except Exception as e:
            QMessageBox.warning(self, "Lỗi", f"Không xóa được file lịch sử: {e}")
            return
        # reset cache + vẽ lại sidebar
        self._cached_history_ids = set()
        self._history_sig = None
        try:
            self._render_history_sidebar()
        except Exception:
            if hasattr(self, 'history_list'):
                self.history_list.clear()
        self.lbl_status.setText("🗑 Đã xóa toàn bộ lịch sử tải.")

    def _setup_ui(self):
        master_layout = QVBoxLayout(self)
        master_layout.setSpacing(15)
        master_layout.setContentsMargins(20, 20, 20, 20)

        top_bar = QHBoxLayout()
        # QTextEdit cho phép dán nhiều link (mỗi dòng một bộ). QLineEdit cũ làm
        # mất dấu xuống dòng nên chỉ quét được link đầu tiên.
        self.url_input = MultiUrlTextEdit()
        self.url_input.setFixedHeight(72)
        self.url_input.setPlaceholderText(
            "Dán nhiều link, mỗi dòng 1 link — Enter xuống dòng, Ctrl+Enter để quét...")
        self.url_input.setStyleSheet("QTextEdit { padding: 9px; font-size: 14px; border-radius: 8px; border: 1px solid #374151; background: #1f2937; color: #f8fafc; } QTextEdit:focus { border: 1px solid #3b82f6; background: #1e293b; }")
        self.url_input.submit_requested.connect(self._scan)
        self.btn_scan = QPushButton("🔍 Tìm / Quét Phim")
        self.btn_scan.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_scan.setStyleSheet("QPushButton { padding: 12px 24px; font-size: 14px; background-color: #2563eb; color: white; border-radius: 8px; font-weight: bold; border: none; } QPushButton:hover { background-color: #1d4ed8; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_scan.clicked.connect(self._scan)

        # Nút "+ Bộ mới": mở 1 tab trống để dán link bộ khác và quét riêng.
        self.btn_new_tab = QPushButton("➕ Bộ mới")
        self.btn_new_tab.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new_tab.setToolTip("Mở 1 tab mới để quét thêm 1 bộ phim khác (mỗi bộ 1 tab riêng).")
        self.btn_new_tab.setStyleSheet("QPushButton { padding: 12px 18px; font-size: 14px; background-color: #334155; color: #e2e8f0; border-radius: 8px; font-weight: bold; border: none; } QPushButton:hover { background-color: #475569; }")
        self.btn_new_tab.clicked.connect(lambda: self._new_series_tab())

        # Nút "Tải hàng loạt": tải lần lượt tất cả các tab (xong bộ này sang bộ kế).
        self.btn_batch_dl = QPushButton("📥 Tải hàng loạt")
        self.btn_batch_dl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_batch_dl.setToolTip("Tải TẤT CẢ các tab, lần lượt: xong bộ này tự sang bộ kế tiếp.")
        self.btn_batch_dl.setStyleSheet("QPushButton { padding: 12px 18px; font-size: 14px; background-color: #7c3aed; color: white; border-radius: 8px; font-weight: bold; border: none; } QPushButton:hover { background-color: #6d28d9; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_batch_dl.clicked.connect(self._start_batch_download)

        # Nút "Đồng bộ": copy cấu hình (tách sub/dịch/lồng...) của tab hiện tại
        # sang TẤT CẢ các tab, để không phải chỉnh lại từng bộ.
        self.btn_sync_cfg = QPushButton("🔄 Đồng bộ")
        self.btn_sync_cfg.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_cfg.setToolTip("Áp cấu hình (tách sub/dịch/lồng tiếng/tách nhạc...) của tab hiện tại cho TẤT CẢ các bộ.")
        self.btn_sync_cfg.setStyleSheet("QPushButton { padding: 12px 16px; font-size: 14px; background-color: #0891b2; color: white; border-radius: 8px; font-weight: bold; border: none; } QPushButton:hover { background-color: #0e7490; }")
        self.btn_sync_cfg.clicked.connect(self._sync_config_to_all_tabs)

        top_bar.addWidget(self.url_input); top_bar.addWidget(self.btn_scan)
        top_bar.addWidget(self.btn_new_tab); top_bar.addWidget(self.btn_sync_cfg); top_bar.addWidget(self.btn_batch_dl)
        master_layout.addLayout(top_bar)

        folder_bar = QHBoxLayout()
        self.lbl_folder = QLabel(f"📂 Lưu vào: {self.save_folder}")
        self.lbl_folder.setStyleSheet("color: #94a3b8; font-size: 12px; padding: 4px;")
        btn_change_folder = QPushButton("Đổi thư mục")
        btn_change_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_change_folder.setStyleSheet("QPushButton { padding: 6px 14px; font-size: 12px; background-color: transparent; color: #3b82f6; border: 1px solid #374151; border-radius: 6px; } QPushButton:hover { background-color: #1e293b; border: 1px solid #3b82f6; }")
        btn_change_folder.clicked.connect(self._change_folder)
        folder_bar.addWidget(self.lbl_folder); folder_bar.addStretch(); folder_bar.addWidget(btn_change_folder)
        master_layout.addLayout(folder_bar)

        self.content_stack = QStackedWidget()

        self.history_panel = QWidget()
        self.history_panel.setFixedWidth(240)
        hp_layout = QVBoxLayout(self.history_panel)
        hp_layout.setContentsMargins(10, 0, 0, 0)
        hp_layout.setSpacing(8)
        hp_header = QHBoxLayout()
        hp_header.setContentsMargins(0, 0, 0, 0)
        lbl_hp = QLabel("🕒 Lịch Sử Tải")
        lbl_hp.setStyleSheet("color: #f59e0b; font-size: 15px; font-weight: bold; padding: 4px 2px;")
        hp_header.addWidget(lbl_hp)
        hp_header.addStretch()
        self.btn_clear_history = QPushButton("🗑 Xóa")
        self.btn_clear_history.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_history.setToolTip("Xóa toàn bộ lịch sử tải (không xóa file phim đã tải về máy)")
        self.btn_clear_history.setStyleSheet("QPushButton { padding: 4px 10px; font-size: 12px; background-color: transparent; color: #f87171; border: 1px solid #7f1d1d; border-radius: 6px; font-weight: bold; } QPushButton:hover { background-color: #7f1d1d; color: white; }")
        self.btn_clear_history.clicked.connect(self._clear_all_history)
        hp_header.addWidget(self.btn_clear_history)
        hp_layout.addLayout(hp_header)
        self.history_list = QListWidget()
        self.history_list.setIconSize(QSize(52, 70))
        self.history_list.setDragEnabled(False)
        self.history_list.setDragDropMode(QListWidget.DragDropMode.NoDragDrop)
        self.history_list.setWordWrap(True)
        self.history_list.setStyleSheet("QListWidget { background-color: #0f172a; border: 1px solid #1e293b; border-radius: 10px; outline: none; padding: 4px; } QListWidget::item { color: #e2e8f0; font-size: 12px; padding: 6px; border-radius: 8px; border-bottom: 1px solid #1e293b; } QListWidget::item:hover { background-color: #1e293b; } QScrollBar:vertical { border: none; background: #111827; width: 6px; margin: 0px; } QScrollBar::handle:vertical { background: #374151; border-radius: 3px; min-height: 20px; }")
        self.history_list.itemClicked.connect(self._on_history_item_clicked)
        hp_layout.addWidget(self.history_list)

        body_layout = QHBoxLayout()
        body_layout.setSpacing(0)
        body_layout.addWidget(self.content_stack, 1)
        body_layout.addWidget(self.history_panel)
        master_layout.addLayout(body_layout)

        self.page_grid = QWidget()
        grid_layout = QVBoxLayout(self.page_grid)
        grid_layout.setContentsMargins(0, 0, 0, 0)
        # ===== HÀNG 1: các nút hành động (Tất Cả / Sắp Ra Mắt / Đã Lưu / Trọn Bộ)
        self.genre_container = QWidget()
        genre_layout = QHBoxLayout(self.genre_container)
        genre_layout.setContentsMargins(0, 5, 0, 4)
        genre_layout.setSpacing(10)

        self.genre_buttons = []
        actions = [("🔥 Tất Cả", None), ("📅 Sắp Ra Mắt", "DUJU_schedule"), ("💾 Phim Đã Lưu", "SAVED")]
        for name, tag in actions:
            btn = QPushButton(name)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("genre_tag", tag)
            btn.clicked.connect(lambda checked, b=btn: self._on_genre_clicked(b))
            genre_layout.addWidget(btn)
            self.genre_buttons.append(btn)

        self.btn_bulk = QPushButton("📦 Mua Trọn Bộ")
        self.btn_bulk.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bulk.setStyleSheet("QPushButton { background-color: #7c3aed; color: #ffffff; font-weight: bold; font-size: 13px; border-radius: 16px; padding: 8px 18px; border: none; } QPushButton:hover { background-color: #6d28d9; }")
        self.btn_bulk.clicked.connect(self._open_bulk_menu)
        genre_layout.addWidget(self.btn_bulk)
        genre_layout.addStretch()
        grid_layout.addWidget(self.genre_container)

        # ===== HÀNG 2: LOẠI phim (Phim ngắn / Người thật / Hoạt hình / Phim AI)
        self.cat_container = QWidget()
        cat_layout = QHBoxLayout(self.cat_container)
        cat_layout.setContentsMargins(0, 2, 0, 2)
        cat_layout.setSpacing(8)
        self.cat_buttons = []
        self._current_cat = "short"   # loại đang chọn
        for label, key in self.DUJU_CATEGORIES:
            b = QPushButton(label)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setProperty("cat_key", key)
            b.clicked.connect(lambda ch, k=key: self._on_cat_clicked(k))
            cat_layout.addWidget(b)
            self.cat_buttons.append(b)
        cat_layout.addStretch()
        grid_layout.addWidget(self.cat_container)

        # ===== HÀNG 3: BXH (đổi theo loại đang chọn)
        self.bxh_container = QWidget()
        self.bxh_layout = QHBoxLayout(self.bxh_container)
        self.bxh_layout.setContentsMargins(0, 2, 0, 8)
        self.bxh_layout.setSpacing(8)
        self.bxh_buttons = []
        self._current_bxh = "prestige"   # BXH đang chọn (Đề cử)
        self._active_bxh_mode = False    # chưa vào chế độ BXH khi khởi động
        grid_layout.addWidget(self.bxh_container)

        self._rebuild_bxh_buttons()      # dựng BXH cho loại mặc định
        self._update_genre_styles(self.genre_buttons[0])
        self._update_cat_styles()

        # Thanh tab NGÀY cho "Sắp Ra Mắt" (ẩn mặc định, hiện khi bấm nút đó).
        # Cuộn ngang vì có ~14 ngày.
        self.day_bar = QScrollArea()
        self.day_bar.setWidgetResizable(True)
        self.day_bar.setFixedHeight(46)
        self.day_bar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.day_bar.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.day_bar.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        self.day_bar_inner = QWidget()
        self.day_bar_layout = QHBoxLayout(self.day_bar_inner)
        self.day_bar_layout.setContentsMargins(0, 4, 0, 4)
        self.day_bar_layout.setSpacing(6)
        self.day_bar.setWidget(self.day_bar_inner)
        self.day_bar.hide()
        self.day_buttons = []
        self._current_day = None
        grid_layout.addWidget(self.day_bar)

        self.loading_bar = QProgressBar()
        self.loading_bar.setRange(0, 0); self.loading_bar.setTextVisible(False); self.loading_bar.setFixedHeight(4)
        self.loading_bar.setStyleSheet("QProgressBar { background-color: #1e293b; border: none; border-radius: 2px; } QProgressBar::chunk { background-color: #38bdf8; border-radius: 2px; }")
        self.loading_bar.hide(); grid_layout.addWidget(self.loading_bar)

        self.hot_list = QListWidget()
        self.hot_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.hot_list.setIconSize(QSize(160, 220))
        # Grid đủ cao để chứa cả card cao nhất (schedule ~336) + đệm -> không đè nhau.
        self.hot_list.setGridSize(QSize(196, 360))
        self.hot_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.hot_list.setMovement(QListWidget.Movement.Static)
        self.hot_list.setUniformItemSizes(True)  # mọi ô cùng kích thước -> lưới đều
        self.hot_list.setDragEnabled(False)
        self.hot_list.setDragDropMode(QListWidget.DragDropMode.NoDragDrop)
        self.hot_list.setWordWrap(True)
        self.hot_list.setSpacing(4)
        self.hot_list.setStyleSheet("QListWidget { background-color: transparent; border: none; outline: none; } QListWidget::item { color: #e2e8f0; border: none; } QListWidget::item:selected { background: transparent; } QScrollBar:vertical { border: none; background: #111827; width: 8px; margin: 0px; } QScrollBar::handle:vertical { background: #374151; border-radius: 4px; min-height: 20px; } QScrollBar::handle:vertical:hover { background: #4b5563; }")
        self.hot_list.itemClicked.connect(self._on_hot_movie_clicked)
        grid_layout.addWidget(self.hot_list)
        self.content_stack.addWidget(self.page_grid)

        self.page_detail = QWidget()
        detail_layout = QVBoxLayout(self.page_detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)

        self.btn_back = QPushButton("⬅ Quay lại danh sách phim")
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setStyleSheet("QPushButton { padding: 8px 15px; background-color: transparent; color: #94a3b8; border: 1px solid #374151; border-radius: 6px; font-weight: bold; text-align: left; } QPushButton:hover { background-color: #1e293b; color: #f8fafc; border: 1px solid #4b5563; }")
        self.btn_back.clicked.connect(self._go_back)
        btn_back_layout = QHBoxLayout(); btn_back_layout.addWidget(self.btn_back); btn_back_layout.addStretch()

        self.lbl_downloaded_badge = QLabel("✅ BỘ NÀY ĐÃ TẢI RỒI")
        self.lbl_downloaded_badge.setStyleSheet("QLabel { background-color: #064e3b; color: #34d399; font-weight: bold; font-size: 13px; padding: 8px 14px; border-radius: 8px; border: 1px solid #10b981; }")
        self.lbl_downloaded_badge.hide()
        btn_back_layout.addWidget(self.lbl_downloaded_badge)

        lbl_threads = QLabel("⚡ Luồng tải:")
        lbl_threads.setStyleSheet("color: #94a3b8; font-size: 13px; padding-left: 12px;")
        btn_back_layout.addWidget(lbl_threads)
        self.threads_combo = QComboBox()
        self.threads_combo.addItems(["3", "5", "10"])
        try: self.threads_combo.setCurrentText(str(self.settings.value("threads_count", "3")))
        except Exception: pass
        self.threads_combo.currentTextChanged.connect(lambda v: self.settings.setValue("threads_count", v))
        self.threads_combo.setStyleSheet("QComboBox { background: #1f2937; color: #f8fafc; border: 1px solid #374151; border-radius: 6px; padding: 6px 12px; font-weight: bold; } QComboBox QAbstractItemView { background: #1f2937; color: #f8fafc; selection-background-color: #2563eb; }")
        btn_back_layout.addWidget(self.threads_combo)

        self.btn_open_folder = QPushButton("📂 Thư mục phim")
        self.btn_open_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_folder.setStyleSheet("QPushButton { padding: 8px 15px; background-color: transparent; color: #38bdf8; border: 1px solid #374151; border-radius: 6px; font-weight: bold; } QPushButton:hover { background-color: #1e293b; border: 1px solid #38bdf8; }")
        self.btn_open_folder.clicked.connect(self._open_movie_folder)
        btn_back_layout.addWidget(self.btn_open_folder)

        self.chk_auto_cover = QCheckBox("🖼️ Tự động tải ảnh bìa")
        self.chk_auto_cover.setChecked(False)
        self.chk_auto_cover.setToolTip("Bật một lần để tải ảnh bìa cho mọi phim, kể cả tải hàng loạt. Tóm tắt luôn được lưu nếu nguồn có.")
        self.chk_auto_cover.setStyleSheet("""
            QCheckBox { color: #fcd34d; font-weight: bold; font-size: 13px; padding: 2px; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #d97706; border-radius: 4px; background: #1f2937; }
            QCheckBox::indicator:checked { background: #d97706; }
        """)
        try: self.chk_auto_cover.setChecked(str(self.settings.value("auto_cover", "false")).lower() in ("true", "1"))
        except Exception: pass
        self.chk_auto_cover.stateChanged.connect(
            lambda v: self.settings.setValue("auto_cover", "true" if v else "false")
        )
        btn_back_layout.addWidget(self.chk_auto_cover)

        detail_layout.addLayout(btn_back_layout)

        self.lbl_status = QLabel("Trạng thái: Sẵn sàng phục vụ...")
        self.lbl_status.setStyleSheet("color: #10b981; font-size: 14px; font-weight: bold; margin-top: 10px;")
        detail_layout.addWidget(self.lbl_status)

        self.total_progress = QProgressBar()
        self.total_progress.setFormat("Đã tải %v/%m tập  (%p%)")
        self.total_progress.setStyleSheet("QProgressBar { background: #1f2937; border: 1px solid #374151; border-radius: 8px; color: #f8fafc; font-weight: bold; text-align: center; min-height: 22px; } QProgressBar::chunk { background-color: #10b981; border-radius: 7px; }")
        self.total_progress.hide()
        detail_layout.addWidget(self.total_progress)

        self.table = self._make_episode_table()

        # ── Bọc bảng chọn-tập vào QTabWidget: mỗi bộ phim = 1 tab riêng ──
        # self.table LUÔN trỏ tới bảng của tab đang mở, nên toàn bộ code cũ
        # dùng self.table không phải sửa. Mỗi tab lưu series_id/title/episodes
        # riêng trong dict self._tab_data[table].
        self.series_tabs = QTabWidget()
        self.series_tabs.setTabsClosable(True)
        self.series_tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #374151; border-radius: 8px; background: #111827; top: -1px; }
            QTabBar::tab { background: #1f2937; color: #94a3b8; padding: 7px 16px; font-weight: bold;
                border: 1px solid #374151; border-bottom: none; margin-right: 2px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
            QTabBar::tab:selected { background: #111827; color: #38bdf8; }
        """)
        self.series_tabs.tabCloseRequested.connect(self._close_series_tab)
        # LƯU Ý: KHÔNG nối currentChanged ở đây - vì các widget cấu hình
        # (chk_auto_stt...) chưa được tạo. Nối ở CUỐI __init__ (xem
        # _wire_series_tab_signal) để tránh chạy _apply_config lên widget
        # chưa tồn tại.
        # dict: table_widget -> {series_id, title, episodes, cover_url, config}
        self._tab_data = {}
        self.series_tabs.addTab(self.table, "Phim 1")
        self._tab_data[self.table] = {"series_id": "", "title": "Phim 1", "episodes": []}
        detail_layout.addWidget(self.series_tabs)

        bottom_layout = QHBoxLayout()

        merge_layout = QVBoxLayout()
        self.merge_mode_combo = QComboBox()
        self.merge_mode_combo.addItems([
            "Không gộp (Từng tập rời)",
            "Gộp tất cả thành 1 file",
            "Gộp theo nhóm (Tách nhiều phần)"
        ])
        self.merge_mode_combo.setStyleSheet("QComboBox { background: #1f2937; color: #f8fafc; border: 1px solid #374151; border-radius: 6px; padding: 6px; font-weight: bold; }")

        self.chunk_spinbox = QSpinBox()
        self.chunk_spinbox.setRange(2, 200)
        self.chunk_spinbox.setValue(10)
        self.chunk_spinbox.setPrefix("Gộp ")
        self.chunk_spinbox.setSuffix(" tập / 1 file")
        self.chunk_spinbox.setStyleSheet("QSpinBox { background: #1f2937; color: #f8fafc; border: 1px solid #374151; border-radius: 6px; padding: 6px; font-weight: bold; }")
        self.chunk_spinbox.hide()

        self.merge_mode_combo.currentIndexChanged.connect(
            lambda idx: self.chunk_spinbox.show() if idx == 2 else self.chunk_spinbox.hide()
        )

        merge_layout.addWidget(self.merge_mode_combo)
        merge_layout.addWidget(self.chunk_spinbox)

        self.btn_select_all = QPushButton("☑ Chọn / Bỏ chọn tất cả")
        self.btn_select_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_select_all.setStyleSheet("QPushButton { padding: 14px; background-color: #4b5563; color: white; border-radius: 8px; font-weight: bold; font-size: 14px; margin-top: 10px; border: none;} QPushButton:hover { background-color: #64748b; }")
        self.btn_select_all.clicked.connect(self._toggle_select_all)
        self.btn_download = QPushButton("📥 Tải đã chọn")
        self.btn_download.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_download.setStyleSheet("QPushButton { padding: 14px 30px; background-color: #10b981; color: white; border-radius: 8px; font-weight: bold; font-size: 15px; margin-top: 10px; border: none; } QPushButton:hover { background-color: #059669; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_download.setEnabled(False)
        self.btn_download.clicked.connect(self._download_selected)

        self.btn_pause = QPushButton("⏸ Tạm dừng")
        self.btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause.setStyleSheet("QPushButton { padding: 14px 24px; background-color: #f59e0b; color: white; border-radius: 8px; font-weight: bold; font-size: 15px; margin-top: 10px; border: none; } QPushButton:hover { background-color: #d97706; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_pause.setEnabled(False)
        self.btn_pause.hide()  # chỉ hiện khi đang tải
        self.btn_pause.clicked.connect(self._toggle_pause_download)

        dl_row = QHBoxLayout(); dl_row.setSpacing(8)
        dl_row.addWidget(self.btn_download, 1)
        dl_row.addWidget(self.btn_pause)

        bottom_layout.addLayout(merge_layout)
        bottom_layout.addWidget(self.btn_select_all)
        bottom_layout.addLayout(dl_row)

        self.chk_normalize_after_download = QCheckBox(
            "⚙️ Chuẩn hóa đầu ra video (chậm)"
        )
        self.chk_normalize_after_download.setToolTip(
            "Bật: tải đủ bộ xong sẽ chuẩn hóa chung độ phân giải/FPS, chuyển H.264 + AAC 48 kHz.\n"
            "Tắt: tải MP4 về nguyên bản, không chạy FFmpeg chuẩn hóa."
        )
        self.chk_normalize_after_download.setChecked(
            self.settings.value("normalize_after_hongguo_download", "false") == "true"
        )
        self.chk_normalize_after_download.setStyleSheet("""
            QCheckBox { color:#67e8f9; font-size:12px; padding:5px 4px; font-weight:bold; }
            QCheckBox::indicator { width:18px; height:18px; border:2px solid #06b6d4;
                border-radius:4px; background:#1e293b; }
            QCheckBox::indicator:checked { background:#06b6d4; border-color:#06b6d4; }
        """)
        self.chk_normalize_after_download.toggled.connect(
            lambda checked: self.settings.setValue(
                "normalize_after_hongguo_download", "true" if checked else "false"))
        bottom_layout.addWidget(self.chk_normalize_after_download)

        stt_ctrl = QHBoxLayout(); stt_ctrl.setSpacing(8)
        self.chk_auto_stt = QCheckBox("🔤 Tải xong từng tập → tách sub ngay")
        self.chk_auto_stt.setToolTip(
            "Mỗi tập tải hoàn chỉnh sẽ được tách sub ngay trong lúc video còn tải.\n"
            f"Chạy tối đa {MAX_PARALLEL_STT} tác vụ tách sub song song.")
        self.chk_auto_stt.setStyleSheet("""
            QCheckBox { color: #f1f5f9; font-size: 12px; padding: 4px; font-weight: bold; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #7c3aed;
                border-radius: 4px; background: #1e293b; }
            QCheckBox::indicator:checked { background: #7c3aed; border-color: #7c3aed;
                image: none; }
            QCheckBox::indicator:checked::after { color: white; }
        """)
        self.chk_auto_stt.toggled.connect(self._on_auto_stt_toggled)
        stt_ctrl.addWidget(self.chk_auto_stt)

        lbl_stt_src = QLabel("  Tiếng gốc:")
        lbl_stt_src.setStyleSheet("color: #e2e8f0; font-weight: bold;")
        stt_ctrl.addWidget(lbl_stt_src)
        self.cmb_stt_src = QComboBox()
        self.cmb_stt_src.addItems(["zh-CN","en-US","vi-VN","ja-JP","ko-KR","fr-FR"])
        self.cmb_stt_src.setToolTip("Ngôn ngữ gốc trong phim")
        self.cmb_stt_src.setStyleSheet("QComboBox { background:#1f2937; color:#f8fafc; border:1px solid #374151; border-radius:6px; padding:4px 8px; } QComboBox QAbstractItemView { background:#1e293b; color:#f8fafc; }")
        stt_ctrl.addWidget(self.cmb_stt_src)

        lbl_stt_out = QLabel("→ Dịch sang:")
        lbl_stt_out.setStyleSheet("color: #e2e8f0; font-weight: bold;")
        stt_ctrl.addWidget(lbl_stt_out)
        self.cmb_stt_out = QComboBox()
        self.cmb_stt_out.addItems(["vi-VN","en-US","zh-CN","ja-JP","ko-KR"])
        self.cmb_stt_out.setToolTip("Ngôn ngữ phụ đề cần dịch sang")
        self.cmb_stt_out.setStyleSheet("QComboBox { background:#1f2937; color:#f8fafc; border:1px solid #374151; border-radius:6px; padding:4px 8px; } QComboBox QAbstractItemView { background:#1e293b; color:#f8fafc; }")
        stt_ctrl.addWidget(self.cmb_stt_out)

        self.chk_do_translate = QCheckBox("🌐 Tự động dịch sau khi tách sub")
        self.chk_do_translate.setChecked(False)
        self.chk_do_translate.setToolTip("Tích vào mới tự động dịch sub sang tiếng Việt")
        self.chk_do_translate.setStyleSheet("""
            QCheckBox { color: #86efac; font-size: 12px; padding: 4px; font-weight: bold; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #16a34a;
                border-radius: 4px; background: #1e293b; }
            QCheckBox::indicator:checked { background: #16a34a; border-color: #16a34a; }
        """)
        stt_ctrl.addWidget(self.chk_do_translate)

        # ── Chọn Engine dịch: Gemini (trình duyệt, free) hoặc DeepSeek (API) ──
        self.cb_translate_engine = QComboBox()
        self.cb_translate_engine.addItems(["🌐 Gemini", "🚀 DeepSeek V4 Pro"])
        self.cb_translate_engine.setToolTip("Chọn công cụ dịch: Gemini (miễn phí, qua trình duyệt) hoặc DeepSeek (API key riêng, nhanh & rẻ)")
        self.cb_translate_engine.setStyleSheet("QComboBox { background:#1f2937; color:#f8fafc; border:1px solid #374151; border-radius:6px; padding:4px 8px; } QComboBox QAbstractItemView { background:#1e293b; color:#f8fafc; }")
        _saved_engine = QSettings("BoomStudio", "ClientApp").value("trans_engine_main", "🌐 Gemini")
        self.cb_translate_engine.setCurrentText(_saved_engine)
        self.cb_translate_engine.currentTextChanged.connect(self._on_translate_engine_changed)
        stt_ctrl.addWidget(self.cb_translate_engine)

        # ── Hiện trình duyệt khi dịch (để soi Gemini chạy) - chỉ dùng để xem/debug ──
        self.chk_show_browser = QCheckBox("👁 Hiện trình duyệt khi dịch")
        self.chk_show_browser.setToolTip(
            "Bật = Chrome hiện lên cho bạn xem Gemini gõ prompt & dịch (chậm hơn, chỉ nên bật khi soi 1 tập).\n"
            "Tắt = chạy ngầm bình thường (nhanh hơn, dùng khi dịch hàng loạt)."
        )
        self.chk_show_browser.setStyleSheet("""
            QCheckBox { color: #fcd34d; font-size: 12px; padding: 4px; font-weight: bold; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #f59e0b;
                border-radius: 4px; background: #1e293b; }
            QCheckBox::indicator:checked { background: #f59e0b; border-color: #f59e0b; }
        """)
        try:
            self.chk_show_browser.setChecked(
                QSettings("BoomStudio", "ClientApp").value("show_browser_translate", "false") == "true")
        except Exception:
            pass
        self.chk_show_browser.stateChanged.connect(
            lambda v: QSettings("BoomStudio", "ClientApp").setValue(
                "show_browser_translate", "true" if v else "false"))
        stt_ctrl.addWidget(self.chk_show_browser)

        # ── Số tập dịch SONG SONG bằng Gemini (mỗi tập 1 Chrome ẩn riêng) ──
        stt_ctrl.addWidget(QLabel("Tập song song:", styleSheet="color:#8A8D98; font-size:11px;"))
        self.spn_trans_workers = QSpinBox()
        self.spn_trans_workers.setRange(1, 4)
        self.spn_trans_workers.setValue(2)   # mặc định 2 cho an toàn (RAM + tránh Google nghi)
        self.spn_trans_workers.setFixedWidth(55)
        self.spn_trans_workers.setToolTip(
            "Số tập dịch CÙNG LÚC bằng Gemini (mỗi tập mở 1 Chrome ẩn riêng).\n"
            "• 2 = an toàn cho phần lớn máy.\n"
            "• 3-4 = nhanh hơn nhưng ngốn RAM/CPU và cùng 1 tài khoản Gemini\n"
            "  bắn nhiều phiên dễ bị Google chèn captcha. Chỉ tăng nếu máy khỏe.\n"
            "(Chỉ áp dụng cho engine Gemini.)"
        )
        self.spn_trans_workers.setStyleSheet("QSpinBox { background:#1f2937; color:#fde68a; border:1px solid #f59e0b; border-radius:6px; padding:3px; }")
        try:
            self.spn_trans_workers.setValue(int(QSettings("BoomStudio", "ClientApp").value("trans_workers", 2)))
        except Exception:
            pass
        self.spn_trans_workers.valueChanged.connect(
            lambda v: QSettings("BoomStudio", "ClientApp").setValue("trans_workers", int(v)))
        stt_ctrl.addWidget(self.spn_trans_workers)

        self.txt_ds_key_main = QLineEdit()
        self.txt_ds_key_main.setPlaceholderText("DeepSeek API Key (sk-...)")
        self.txt_ds_key_main.setEchoMode(QLineEdit.EchoMode.Password)
        self.txt_ds_key_main.setFixedWidth(160)
        self.txt_ds_key_main.setStyleSheet("QLineEdit { background:#1f2937; color:#f8fafc; border:1px solid #374151; border-radius:6px; padding:4px 8px; }")
        self.txt_ds_key_main.setText(QSettings("BoomStudio", "ClientApp").value("deepseek_api_key", ""))
        self.txt_ds_key_main.textChanged.connect(
            lambda t: QSettings("BoomStudio", "ClientApp").setValue("deepseek_api_key", t)
        )
        stt_ctrl.addWidget(self.txt_ds_key_main)
        self._on_translate_engine_changed(self.cb_translate_engine.currentText())  # set ẩn/hiện ban đầu

        self.btn_stt_now = QPushButton("🔤 Tách sub ngay")
        self.btn_stt_now.setEnabled(False)
        self.btn_stt_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stt_now.setStyleSheet("QPushButton { padding: 8px 18px; background-color: #7c3aed; color: white; border-radius: 8px; font-weight: bold; font-size: 13px; border: none; } QPushButton:hover { background-color: #6d28d9; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_stt_now.clicked.connect(self._run_stt_with_presync)
        stt_ctrl.addWidget(self.btn_stt_now)
        stt_ctrl.addStretch()
        detail_layout.addLayout(stt_ctrl)

        dub_ctrl = QHBoxLayout(); dub_ctrl.setSpacing(8)  # HÀNG 1: control cốt lõi
        dub_ctrl2 = QHBoxLayout(); dub_ctrl2.setSpacing(8)  # HÀNG 2: tinh chỉnh âm thanh
        self.chk_auto_dub = QCheckBox("🎙 Lồng tiếng sau khi tách sub")
        self.chk_auto_dub.setStyleSheet("""
            QCheckBox { color: #fde68a; font-size: 12px; padding: 4px; font-weight: bold; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #f59e0b;
                border-radius: 4px; background: #1e293b; }
            QCheckBox::indicator:checked { background: #f59e0b; border-color: #f59e0b; }
        """)
        dub_ctrl.addWidget(self.chk_auto_dub)

        lbl_giong = QLabel("  Giọng:")
        lbl_giong.setStyleSheet("color: #fde68a; font-weight: bold;")
        dub_ctrl.addWidget(lbl_giong)
        self.cmb_dub_voice = QComboBox()
        self._load_dub_voices()
        self.cmb_dub_voice.setToolTip("Giọng lồng tiếng (đọc từ Voice.json)")
        self.cmb_dub_voice.setStyleSheet("QComboBox { background:#1f2937; color:#fde68a; border:1px solid #f59e0b; border-radius:6px; padding:4px 8px; } QComboBox QAbstractItemView { background:#1e293b; color:#fde68a; }")
        dub_ctrl.addWidget(self.cmb_dub_voice)

        lbl_toc_do = QLabel("Tốc độ:")
        lbl_toc_do.setStyleSheet("color: #fde68a; font-weight: bold;")
        dub_ctrl.addWidget(lbl_toc_do)
        self.spn_dub_rate = QDoubleSpinBox()
        self.spn_dub_rate.setRange(0.5, 2.0); self.spn_dub_rate.setSingleStep(0.1)
        self.spn_dub_rate.setValue(1.0); self.spn_dub_rate.setDecimals(1)
        self.spn_dub_rate.setFixedWidth(65)
        self.spn_dub_rate.setStyleSheet("QDoubleSpinBox { background:#1f2937; color:#fde68a; border:1px solid #f59e0b; border-radius:6px; padding:3px; }")
        dub_ctrl.addWidget(self.spn_dub_rate)

        lbl_luong = QLabel("Luồng:")
        lbl_luong.setStyleSheet("color: #fde68a; font-weight: bold;")
        dub_ctrl.addWidget(lbl_luong)
        self.spn_tts_workers = QSpinBox()
        # Edge TTS chịu được nhiều luồng song song hơn CapCut (giới hạn API riêng),
        # nhưng để 1 ô chung cho gọn - khách tự cân chỉnh theo engine đang chọn.
        self.spn_tts_workers.setRange(1, 100)
        self.spn_tts_workers.setSingleStep(5)
        try:
            _saved_workers = int(self.settings.value("tts_workers", 10))
        except Exception:
            _saved_workers = 10
        self.spn_tts_workers.setValue(_saved_workers)
        self.spn_tts_workers.setFixedWidth(65)
        self.spn_tts_workers.setToolTip(
            "Số luồng lồng tiếng chạy song song.\n"
            "Edge TTS: có thể để cao (20-50) vì miễn phí, ít giới hạn.\n"
            "CapCut: nên để thấp (4-10) để tránh lỗi giới hạn API."
        )
        self.spn_tts_workers.setStyleSheet("QSpinBox { background:#1f2937; color:#fde68a; border:1px solid #f59e0b; border-radius:6px; padding:3px; }")
        self.spn_tts_workers.valueChanged.connect(
            lambda v: self.settings.setValue("tts_workers", v)
        )
        dub_ctrl.addWidget(self.spn_tts_workers)

        # Ô "Luồng" CHỈ áp dụng cho Edge TTS - giọng CapCut luôn khóa cứng 4
        # luồng trong code, nên làm mờ ô này khi khách chọn giọng CapCut để
        # tránh hiểu nhầm là chỉnh được cho cả CapCut.
        self.cmb_dub_voice.currentTextChanged.connect(self._on_dub_voice_changed)
        self._on_dub_voice_changed(self.cmb_dub_voice.currentText())

        self.btn_dub_now = QPushButton("🎙 Lồng tiếng ngay")
        self.btn_dub_now.setEnabled(False)
        self.btn_dub_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_dub_now.setStyleSheet("QPushButton { padding: 8px 18px; background-color: #b45309; color: white; border-radius: 8px; font-weight: bold; font-size: 13px; border: none; } QPushButton:hover { background-color: #92400e; } QPushButton:disabled { background-color: #374151; color: #64748b; }")
        self.btn_dub_now.clicked.connect(self._run_dub_on_downloaded)
        dub_ctrl.addWidget(self.btn_dub_now)

        lbl_tieng_goc2 = QLabel("🔊 Tiếng gốc:")
        lbl_tieng_goc2.setStyleSheet("color: #fde68a; font-weight: bold;")
        dub_ctrl2.addWidget(lbl_tieng_goc2)
        self.spn_orig_volume = QSpinBox()
        self.spn_orig_volume.setRange(0, 100)
        self.spn_orig_volume.setSingleStep(5)
        self.spn_orig_volume.setValue(15)   # mặc định 15% như logic cũ
        self.spn_orig_volume.setSuffix("%")
        self.spn_orig_volume.setFixedWidth(70)
        self.spn_orig_volume.setToolTip(
            "Âm lượng tiếng gốc (tiếng Trung) khi LỒNG TIẾNG và KHÔNG tắt tiếng gốc.\n"
            "Trộn tiếng gốc nền dưới tiếng Việt lồng vào.\n"
            "• 15% = tiếng gốc nhỏ phía sau (mặc định)\n"
            "• 0% = gần như câm tiếng gốc\n"
            "(Không ảnh hưởng khi ghép video thường hoặc khi đã tick 'Tắt tiếng gốc'.)")
        self.spn_orig_volume.setStyleSheet("QSpinBox { background:#1f2937; color:#fde68a; border:1px solid #f59e0b; border-radius:6px; padding:3px; }")
        dub_ctrl2.addWidget(self.spn_orig_volume)

        self.chk_mute_original = QCheckBox("🔇 Tắt tiếng gốc")
        self.chk_mute_original.setChecked(True)
        self.chk_mute_original.setToolTip("Bật = chỉ còn tiếng lồng (bỏ hẳn tiếng Trung gốc)")
        self.chk_mute_original.setStyleSheet("""
            QCheckBox { color:#fde68a; font-weight:bold; font-size:13px; padding:2px; }
            QCheckBox::indicator { width:18px; height:18px; border:2px solid #f59e0b; border-radius:4px; background:#1f2937; }
            QCheckBox::indicator:checked { background:#f59e0b; }
        """)
        dub_ctrl2.addWidget(self.chk_mute_original)

        self.chk_remove_bgm = QCheckBox("🎵 Tách nhạc nền")
        self.chk_remove_bgm.setChecked(False)
        self.chk_remove_bgm.setToolTip(
            "Bật = dùng Demucs AI tách nhạc nền ra khỏi audio gốc trước khi mix.\n"
            "Giữ lại: thoại tiếng Trung + hiệu ứng âm thanh (SFX) + tiếng Việt lồng.\n"
            "Bỏ đi: nhạc nền (soundtrack/BGM).\n"
            "⚠️ Cần cài: pip install demucs\n"
            "⚠️ Lần đầu chạy sẽ tải model ~300MB, xử lý lâu hơn bình thường.")
        self.chk_remove_bgm.setStyleSheet("""
            QCheckBox { color: #6ee7b7; font-weight: bold; font-size: 13px; padding: 2px; }
            QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #10b981;
                border-radius: 4px; background: #1f2937; }
            QCheckBox::indicator:checked { background: #10b981; }
        """)
        self.chk_remove_bgm.stateChanged.connect(self._on_chk_remove_bgm_changed)
        dub_ctrl2.addWidget(self.chk_remove_bgm)

        lbl_tach_ss = QLabel("Tách song song:")
        lbl_tach_ss.setStyleSheet("color: #6ee7b7; font-weight: bold;")
        dub_ctrl2.addWidget(lbl_tach_ss)
        self.spn_bgm_parallel = QSpinBox()
        self.spn_bgm_parallel.setRange(1, 5)
        try:
            _saved_bgm_parallel = int(self.settings.value("bgm_parallel", 1))
        except Exception:
            _saved_bgm_parallel = 1
        self.spn_bgm_parallel.setValue(max(1, min(5, _saved_bgm_parallel)))
        _GLOBAL_DEMUCS_GATE.limit = self.spn_bgm_parallel.value()
        self.spn_bgm_parallel.setFixedWidth(50)
        self.spn_bgm_parallel.setToolTip(
            "Số video tách nhạc nền (Demucs) chạy song song cùng lúc.\n"
            "1 = an toàn nhất (mặc định).\n"
            "⚠️ Chọn cao hơn với GPU có thể tràn VRAM tùy máy - tự cân nhắc theo cấu hình card."
        )
        self.spn_bgm_parallel.setStyleSheet("QSpinBox { background:#1f2937; color:#6ee7b7; border:1px solid #10b981; border-radius:6px; padding:3px; }")
        def _on_bgm_parallel_changed(v):
            _GLOBAL_DEMUCS_GATE.limit = v
            self.settings.setValue("bgm_parallel", v)
        self.spn_bgm_parallel.valueChanged.connect(_on_bgm_parallel_changed)
        dub_ctrl2.addWidget(self.spn_bgm_parallel)

        self.chk_del_original = QCheckBox("🗑 Xóa file gốc")
        self.chk_del_original.setChecked(False) 
        self.chk_del_original.setToolTip("Bật = sau khi xong, xóa video gốc + sub tiếng Trung,\nchỉ giữ bản lồng tiếng + phụ đề Việt (đổi tên sạch: Tap_01.mp4 + Tap_01.srt)")
        self.chk_del_original.setStyleSheet("""
            QCheckBox { color:#fca5a5; font-weight:bold; font-size:13px; padding:2px; }
            QCheckBox::indicator { width:18px; height:18px; border:2px solid #ef4444; border-radius:4px; background:#1f2937; }
            QCheckBox::indicator:checked { background:#ef4444; }
        """)
        dub_ctrl2.addWidget(self.chk_del_original)
        dub_ctrl2.addStretch()

        dub_ctrl.addStretch()
        detail_layout.addLayout(dub_ctrl)
        detail_layout.addLayout(dub_ctrl2)

        # ── HÀNG TÁCH NHẠC NỀN ĐỘC LẬP ─────────────────────────────
        bgm_ctrl = QHBoxLayout(); bgm_ctrl.setSpacing(8)

        self.btn_bgm_only = QPushButton("🎵 Tách nhạc nền ngay")
        self.btn_bgm_only.setEnabled(False)
        self.btn_bgm_only.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_bgm_only.setToolTip(
            "Chỉ tách nhạc nền khỏi các video đã tải, KHÔNG lồng tiếng.\n"
            "Giữ lại: thoại tiếng Trung + SFX (đã ghép sẵn vào video).\n"
            "Output: Tap_01_vocals.mp4 cạnh file gốc (hoặc ghi đè nếu tick 'Xóa file gốc').\n"
            "Tự động dùng CPU ở chế độ an toàn (30%) để tránh văng máy.")
        self.btn_bgm_only.setStyleSheet(
            "QPushButton { padding: 8px 18px; background-color: #065f46; color: #6ee7b7; "
            "border-radius: 8px; font-weight: bold; font-size: 13px; border: 2px solid #10b981; } "
            "QPushButton:hover { background-color: #047857; } "
            "QPushButton:disabled { background-color: #374151; color: #64748b; border-color: #374151; }")
        self.btn_bgm_only.clicked.connect(self._run_bgm_only)
        bgm_ctrl.addWidget(self.btn_bgm_only)

        self.chk_bgm_del_original = QCheckBox("🗑 Xóa file gốc sau tách")
        self.chk_bgm_del_original.setChecked(False)
        self.chk_bgm_del_original.setToolTip("Xóa video gốc, đổi tên _vocals.mp4 → tên gốc")
        self.chk_bgm_del_original.setStyleSheet("""
            QCheckBox { color:#fca5a5; font-weight:bold; font-size:12px; padding:2px; }
            QCheckBox::indicator { width:16px; height:16px; border:2px solid #ef4444;
                border-radius:4px; background:#1f2937; }
            QCheckBox::indicator:checked { background:#ef4444; }
        """)
        bgm_ctrl.addWidget(self.chk_bgm_del_original)

        self.chk_use_gpu = QCheckBox("🚀 Tách bằng Card Đồ Họa (GPU)")
        self.chk_use_gpu.setEnabled(False)
        self.chk_use_gpu.setToolTip("Bật 'Tách nhạc nền' để tự kiểm tra GPU. Máy không có GPU NVIDIA sẽ dùng CPU (chậm hơn nhưng vẫn chạy).")
        self.chk_use_gpu.setStyleSheet("""
            QCheckBox { color: #38bdf8; font-weight: bold; font-size: 12px; padding: 2px; }
            QCheckBox::indicator { width: 16px; height: 16px; border: 2px solid #0284c7; border-radius: 4px; background: #1f2937; }
            QCheckBox::indicator:checked { background: #0284c7; }
        """)
        self.chk_use_gpu.clicked.connect(self._on_gpu_checkbox_clicked)
        bgm_ctrl.addWidget(self.chk_use_gpu)

        bgm_ctrl.addStretch()
        detail_layout.addLayout(bgm_ctrl)
        
        # Tự động detect GPU khi khởi động
        # (Đã bỏ dò GPU lúc mở app — 'import torch' rất nặng làm lag cả máy.
        #  Giờ chỉ dò khi khách bật 'Tách nhạc nền', và dò nhẹ bằng nvidia-smi.)

        self.txt_stt_log = QTextEdit()
        self.txt_stt_log.setReadOnly(True); self.txt_stt_log.setFixedHeight(110)
        self.txt_stt_log.setStyleSheet("QTextEdit { background: #0a0c14; color: #a3e635; font-family: Consolas; font-size: 9pt; border: 1px solid #374151; border-radius: 6px; padding: 4px; }")
        self.txt_stt_log.hide()
        detail_layout.addWidget(self.txt_stt_log)
        detail_layout.addLayout(bottom_layout)
        self.content_stack.addWidget(self.page_detail)

        # ===== TRANG THÔNG TIN PHIM (kiểu duju) =====
        self.page_info = QWidget()
        info_outer = QVBoxLayout(self.page_info)
        info_outer.setContentsMargins(0, 0, 0, 0)
        info_scroll = QScrollArea()
        info_scroll.setWidgetResizable(True)
        info_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        info_inner = QWidget()
        self.info_layout = QVBoxLayout(info_inner)
        self.info_layout.setContentsMargins(24, 20, 24, 20)
        self.info_layout.setSpacing(14)
        info_scroll.setWidget(info_inner)
        info_outer.addWidget(info_scroll)
        self.content_stack.addWidget(self.page_info)

        self.page_pick = QWidget()
        pick_layout = QVBoxLayout(self.page_pick)
        pick_layout.setContentsMargins(0, 0, 0, 0); pick_layout.setSpacing(8)
        ptop = QHBoxLayout()
        self.pick_btn_back = QPushButton("← Quay lại")
        self.pick_btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pick_btn_back.setStyleSheet("QPushButton { padding:8px 16px; background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:8px; font-weight:bold; } QPushButton:hover { background:#334155; }")
        self.pick_btn_back.clicked.connect(lambda: self.content_stack.setCurrentWidget(self.page_grid))
        ptop.addWidget(self.pick_btn_back)
        ttl = QLabel("✅ Tự Chọn Phim (2.500đ/bộ · chọn theo mức 10 bộ)")
        ttl.setStyleSheet("color:#e2e8f0; font-size:16px; font-weight:bold; padding:0 8px;")
        ptop.addWidget(ttl)
        self.pick_search = QLineEdit(); self.pick_search.setPlaceholderText("🔍 Tìm tên phim...")
        self.pick_search.setStyleSheet("QLineEdit { padding:9px; background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:8px; }")
        ptop.addWidget(self.pick_search, 1)
        pick_layout.addLayout(ptop)
        self._pick_list = QListWidget()
        self._pick_list.setViewMode(QListWidget.ViewMode.IconMode)
        self._pick_list.setIconSize(QSize(160, 220))
        self._pick_list.setGridSize(QSize(180, 285))
        self._pick_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._pick_list.setMovement(QListWidget.Movement.Static)
        self._pick_list.setDragEnabled(False)
        self._pick_list.setDragDropMode(QListWidget.DragDropMode.NoDragDrop)
        self._pick_list.setWordWrap(True)
        self._pick_list.setStyleSheet("QListWidget { background:transparent; border:none; outline:none; } QListWidget::item { color:#e2e8f0; font-weight:bold; font-size:13px; padding-top:5px; border-radius:10px; border:3px solid transparent; } QListWidget::item:hover { background:#1e293b; } QListWidget::item:selected { background:#0e7490; border:3px solid #22d3ee; color:#ffffff; } QScrollBar:vertical { border:none; background:#111827; width:8px; } QScrollBar::handle:vertical { background:#374151; border-radius:4px; min-height:20px; }")
        self._pick_list.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        self._pick_list.itemClicked.connect(self._on_pick_item_clicked)
        pick_layout.addWidget(self._pick_list, 1)
        pbot = QHBoxLayout()
        self.pick_btn_prev = QPushButton("‹ Trước"); self.pick_btn_next = QPushButton("Sau ›")
        for b in (self.pick_btn_prev, self.pick_btn_next):
            b.setStyleSheet("QPushButton { padding:6px 14px; background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:6px; }")
        self.pick_page_lbl = QLabel("Trang 1")
        self.pick_page_lbl.setStyleSheet("color:#94a3b8; font-weight:bold;")
        pbot.addWidget(self.pick_btn_prev); pbot.addWidget(self.pick_page_lbl); pbot.addWidget(self.pick_btn_next)
        pbot.addStretch()
        self._pick_total_lbl = QLabel("Chưa chọn bộ nào")
        self._pick_total_lbl.setStyleSheet("color:#f59e0b; font-size:16px; font-weight:bold; padding:0 12px;")
        pbot.addWidget(self._pick_total_lbl)
        self._pick_ok = QPushButton("🛒 Mua ngay")
        self._pick_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pick_ok.setStyleSheet("QPushButton { padding:10px 24px; background:#16a34a; color:white; font-weight:bold; border:none; border-radius:8px; font-size:14px; } QPushButton:hover { background:#15803d; }")
        self._pick_ok.clicked.connect(self._bulk_pick_submit_page)
        pbot.addWidget(self._pick_ok)
        pick_layout.addLayout(pbot)
        self.content_stack.addWidget(self.page_pick)
        self._pick_search_timer = QTimer(self); self._pick_search_timer.setSingleShot(True)
        self._pick_search_timer.timeout.connect(self._do_pick_search)
        self.pick_search.textChanged.connect(lambda: self._pick_search_timer.start(300))
        self.pick_btn_prev.clicked.connect(lambda: self._pick_change_page(-1))
        self.pick_btn_next.clicked.connect(lambda: self._pick_change_page(1))

        self._render_history_sidebar()

        self._history_timer = QTimer(self)
        self._history_timer.timeout.connect(self._render_history_sidebar)
        self._history_timer.start(60000)

        # Mọi widget cấu hình đã dựng xong -> giờ mới an toàn để:
        # 1) chụp cấu hình mặc định làm config cho tab đầu tiên
        # 2) nối signal đổi tab (lưu/khôi phục cấu hình theo tab)
        try:
            if hasattr(self, 'table') and self.table in self._tab_data:
                self._tab_data[self.table]["config"] = self._snapshot_config()
            self.series_tabs.currentChanged.connect(self._on_series_tab_changed)
        except Exception as _e:
            print(f"[WARN] Nối signal tab lỗi: {_e}")

    def _on_chk_remove_bgm_changed(self, state):
        """Khi tick vào ô Tách nhạc nền: check demucs, hỏi cài nếu chưa có."""
        if state == 2:  # Checked
            # Dò GPU LƯỜI: chỉ dò lần đầu khi khách thật sự bật tách nhạc nền,
            # thay vì dò lúc mở app (import torch rất nặng, làm lag cả máy).
            if not getattr(self, "_gpu_detected_once", False):
                self._gpu_detected_once = True
                self._detect_bgm_device()

            if not _DEMUCS_MANAGER_OK:
                # demucs_manager không load được → cho tick bình thường
                return
            # Bỏ tick tạm, hiện loading cursor, check trong thread riêng
            self.chk_remove_bgm.blockSignals(True)
            self.chk_remove_bgm.setChecked(False)
            self.chk_remove_bgm.blockSignals(False)
            self.chk_remove_bgm.setEnabled(False)
            self.chk_remove_bgm.setText("🎵 Đang kiểm tra...")

            class _CheckThread(QThread):
                result = pyqtSignal(bool)
                def run(self):
                    from demucs_manager import is_demucs_ready
                    self.result.emit(is_demucs_ready())

            def _on_check_done(ready):
                self.chk_remove_bgm.setEnabled(True)
                self.chk_remove_bgm.setText("🎵 Tách nhạc nền")
                if ready:
                    # Đã cài rồi → tick luôn
                    self.chk_remove_bgm.blockSignals(True)
                    self.chk_remove_bgm.setChecked(True)
                    self.chk_remove_bgm.blockSignals(False)
                else:
                    # Chưa cài → hiện popup hỏi cài
                    def _after_install():
                        self.chk_remove_bgm.setChecked(True)
                    ensure_demucs_installed_ui(self, _after_install)

            self._bgm_check_thread = _CheckThread()
            self._bgm_check_thread.result.connect(_on_check_done)
            self._bgm_check_thread.start()

    # ── LOGIC DÒ GPU AN TOÀN QUA SUBPROCESS ─────────────────────────
    def _update_gpu_tooltip(self):
        """Cập nhật tooltip GPU sau khi detect xong."""
        if getattr(self, '_has_real_gpu', False):
            vram = getattr(self, '_gpu_vram_gb', 0)
            self.chk_use_gpu.setToolTip(
                f"✅ Phát hiện GPU NVIDIA ({vram:.1f}GB VRAM)\n"
                "GPU giúp tách nhanh gấp 10 lần so với CPU."
            )
        else:
            self.chk_use_gpu.setToolTip(
                "❌ Không phát hiện GPU NVIDIA (CUDA) trên máy này.\n"
                "Chương trình sẽ tự dùng CPU — chậm hơn nhưng vẫn hoạt động tốt."
            )

    def _on_gpu_checkbox_clicked(self, checked):
        if checked and not getattr(self, '_has_real_gpu', False):
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(
                self, "Không có GPU NVIDIA",
                "Máy bạn không có Card Đồ Họa NVIDIA (CUDA) hợp lệ.\n\n"
                "✅ Đừng lo — chương trình sẽ tự động dùng CPU để tách nhạc,\n"
                "kết quả vẫn tốt, chỉ chậm hơn GPU một chút."
            )
            self.chk_use_gpu.setChecked(False)
            return
        if checked and getattr(self, '_has_real_gpu', False) and not getattr(self, '_gpu_is_good', False):
            vram = getattr(self, '_gpu_vram_gb', 0.0)
            reply = QMessageBox.warning(
                self, "Cảnh báo VRAM thấp",
                f"GPU của bạn chỉ có {vram:.1f}GB VRAM, thấp hơn mức khuyến nghị "
                f"({self.MIN_GPU_VRAM_GB_FOR_AUTO:.0f}GB) để chạy tách nhạc ổn định.\n\n"
                "Máy có thể bị treo, tràn bộ nhớ hoặc tự tắt nguồn giữa chừng.\n"
                "Bạn có chắc chắn muốn bật GPU?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.No:
                self.chk_use_gpu.setChecked(False)

    # Ngưỡng VRAM tối thiểu để coi là GPU "đủ xịn" cho phép tự bật GPU.
    # Dưới mức này (GPU tích hợp, card cũ VRAM thấp) sẽ dễ bị tràn bộ nhớ / quá tải
    # khi chạy Demucs -> ép về CPU (throttled) cho an toàn với máy khách.
    MIN_GPU_VRAM_GB_FOR_AUTO = 4.0

    @pyqtSlot()
    def _apply_gpu_detect_result(self):
        """Được gọi trên main thread sau khi detect GPU xong (qua invokeMethod).
        FIX: QTimer.singleShot từ background thread KHÔNG chạy trên main thread
        -> callback bị Qt bỏ qua lặng lẽ -> checkbox kẹt disabled mãi."""
        if not hasattr(self, 'chk_use_gpu'):
            return
        self.chk_use_gpu.setEnabled(True)
        self._update_gpu_tooltip()
        if getattr(self, '_gpu_is_good', False):
            self.chk_use_gpu.setChecked(True)
            self.chk_use_gpu.setText(
                f"🚀 Tách bằng GPU ({self._gpu_name}, {self._gpu_vram_gb:.1f}GB VRAM) - Nhanh hơn CPU ~10 lần"
            )
        elif getattr(self, '_has_real_gpu', False):
            self.chk_use_gpu.setChecked(False)
            self.chk_use_gpu.setText(
                f"⚠️ GPU yếu ({self._gpu_name}, {self._gpu_vram_gb:.1f}GB VRAM) - Có thể bật nhưng cẩn thận VRAM"
            )
        else:
            self.chk_use_gpu.setChecked(False)
            self.chk_use_gpu.setText("🖥 Tách bằng CPU (Không tìm thấy GPU NVIDIA)")

    def _detect_bgm_device(self):
        """Dò GPU ngầm bằng Subprocess để không làm sập App chính.
        FIX: dùng QMetaObject.invokeMethod thay QTimer.singleShot để update UI
        từ thread phụ an toàn - tránh checkbox kẹt disabled dù detect GPU thành công."""
        import threading, subprocess, sys

        def _check():
            self._has_real_gpu = False
            self._gpu_name = ""
            self._gpu_vram_gb = 0.0
            _debug_info = ""

            si = None
            if sys.platform == "win32":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW

            # BƯỚC 1 (nhẹ): nvidia-smi — chạy tích tắc, không nạp torch.
            # Không có NVIDIA thì DỪNG luôn, khỏi đụng 'import torch' (rất nặng).
            try:
                smi = subprocess.run(
                    ["nvidia-smi", "--query-gpu=name,memory.total",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, startupinfo=si, timeout=8)
                if smi.returncode == 0 and smi.stdout.strip():
                    line = smi.stdout.strip().splitlines()[0]
                    name, mem = [x.strip() for x in line.split(",")[:2]]
                    self._has_real_gpu = True
                    self._gpu_name = name
                    try:
                        self._gpu_vram_gb = float(mem) / 1024.0  # MiB -> GiB
                    except Exception:
                        self._gpu_vram_gb = 0.0
                else:
                    # nvidia-smi có nhưng không GPU NVIDIA -> chắc chắn không có
                    self._has_real_gpu = False
            except FileNotFoundError:
                # Không có nvidia-smi = gần như chắc chắn không phải máy NVIDIA.
                # Vẫn thử torch 1 lần phòng driver lạ, nhưng đa số sẽ ra 'không GPU'.
                self._has_real_gpu = False
            except Exception as e:
                _debug_info += f"nvidia-smi lỗi: {e}\n"

            # BƯỚC 2 (nặng, chỉ khi cần): chỉ đụng torch khi nvidia-smi báo CÓ
            # GPU nhưng chưa lấy được dung lượng VRAM (hiếm). Không có NVIDIA thì
            # KHÔNG bao giờ nạp torch -> mở app không còn lag.
            need_torch = self._has_real_gpu and self._gpu_vram_gb <= 0.0
            if need_torch:
                try:
                    probe = (
                        "import torch\n"
                        "if torch.cuda.is_available():\n"
                        "    p = torch.cuda.get_device_properties(0)\n"
                        "    print('1|%s|%.2f' % (p.name, p.total_memory / (1024**3)))\n"
                        "else:\n"
                        "    print('0||0')\n"
                    )
                    _probe_py = _resolve_demucs_python()
                    env = _clean_subprocess_env(_probe_py)
                    cmd = [_probe_py, "-c", probe]
                    res = subprocess.run(cmd, env=env, capture_output=True, text=True, startupinfo=si, timeout=30)
                    parts = res.stdout.strip().split('|')
                    if len(parts) == 3 and parts[0] == '1':
                        self._has_real_gpu = True
                        self._gpu_name = parts[1]
                        self._gpu_vram_gb = float(parts[2])
                    else:
                        _debug_info += (
                            f"probe_py: {_probe_py}\nreturncode: {res.returncode}\n"
                            f"stdout: {res.stdout!r}\nstderr: {res.stderr[-1500:]!r}\n"
                        )
                except Exception as e:
                    _debug_info += f"Exception torch detect: {e}\n"

            try:
                if _debug_info:
                    appdata = os.getenv('APPDATA', '')
                    if appdata:
                        log_path = os.path.join(appdata, 'BoomStudio', 'gpu_detect_debug.log')
                        os.makedirs(os.path.dirname(log_path), exist_ok=True)
                        with open(log_path, 'w', encoding='utf-8') as f:
                            f.write(_debug_info)
            except Exception:
                pass
            self._gpu_is_good = self._has_real_gpu and self._gpu_vram_gb >= self.MIN_GPU_VRAM_GB_FOR_AUTO
            QMetaObject.invokeMethod(self, "_apply_gpu_detect_result",
                                     Qt.ConnectionType.QueuedConnection)

        threading.Thread(target=_check, daemon=True).start()


    def _update_genre_styles(self, active_btn):
        for btn in self.genre_buttons:
            if active_btn is not None and btn == active_btn: btn.setStyleSheet("QPushButton { background-color: #f59e0b; color: #ffffff; font-weight: bold; font-size: 14px; border-radius: 16px; padding: 8px 20px; border: none; } QPushButton:hover { background-color: #d97706; }")
            else: btn.setStyleSheet("QPushButton { background-color: #0ea5e9; color: #ffffff; font-weight: bold; font-size: 13px; border-radius: 16px; padding: 8px 18px; border: none; } QPushButton:hover { background-color: #38bdf8; }")

    def _on_genre_clicked(self, clicked_btn):
        self._update_genre_styles(clicked_btn)
        # Bấm nút hành động -> bỏ chọn hàng loại/BXH (không phải chế độ duju rank).
        self._active_bxh_mode = False
        self._update_cat_styles(active=False)
        self._update_bxh_styles(active=False)
        genre_tag = clicked_btn.property("genre_tag")
        self.url_input.clear()
        self.load_hot_movies_shelf(genre_tag)

    # ---- Hàng LOẠI phim ----
    def _update_cat_styles(self, active=True):
        for b in self.cat_buttons:
            on = active and (b.property("cat_key") == self._current_cat)
            b.setStyleSheet(
                "QPushButton { background-color: %s; color:#fff; font-weight:bold; "
                "font-size:13px; border-radius:14px; padding:6px 16px; border:none; } "
                "QPushButton:hover { background-color:#334155; }"
                % ("#10b981" if on else "#1e293b"))

    def _on_cat_clicked(self, cat_key):
        self._current_cat = cat_key
        # Nếu BXH hiện tại không tồn tại trong loại mới -> về "prestige" (Đề cử).
        if self._current_bxh not in self.DUJU_SUBID.get(cat_key, {}):
            self._current_bxh = "prestige"
        self._rebuild_bxh_buttons()
        self._update_cat_styles(active=True)
        self._load_duju_rank()

    # ---- Hàng BXH (đổi theo loại) ----
    def _rebuild_bxh_buttons(self):
        # xóa nút cũ
        for b in self.bxh_buttons:
            b.setParent(None)
        self.bxh_buttons = []
        avail = self.DUJU_SUBID.get(self._current_cat, {})
        for label, key in self.DUJU_BXH_ORDER:
            if key not in avail:
                continue  # loại này không có BXH đó
            b = QPushButton(label)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setProperty("bxh_key", key)
            b.clicked.connect(lambda ch, k=key: self._on_bxh_clicked(k))
            self.bxh_layout.insertWidget(self.bxh_layout.count(), b)
            self.bxh_buttons.append(b)
        self._update_bxh_styles(active=getattr(self, '_active_bxh_mode', True))

    def _update_bxh_styles(self, active=True):
        for b in self.bxh_buttons:
            on = active and (b.property("bxh_key") == self._current_bxh)
            b.setStyleSheet(
                "QPushButton { background-color: %s; color:#fff; font-weight:bold; "
                "font-size:12px; border-radius:12px; padding:6px 14px; border:none; } "
                "QPushButton:hover { background-color:#d97706; }"
                % ("#f59e0b" if on else "#0ea5e9"))

    def _on_bxh_clicked(self, bxh_key):
        self._current_bxh = bxh_key
        self._load_duju_rank()

    def _load_duju_rank(self):
        """Tải BXH duju theo loại + BXH đang chọn."""
        self._active_bxh_mode = True
        self.url_input.clear()
        self._update_genre_styles(None)   # bỏ sáng nút hành động
        self._update_cat_styles(active=True)
        self._update_bxh_styles(active=True)
        sub_id = self.DUJU_SUBID.get(self._current_cat, {}).get(self._current_bxh)
        if sub_id:
            self.load_hot_movies_shelf(("DUJU_SUB", sub_id))


    def load_hot_movies_shelf(self, genre=None):
        if hasattr(self, 'hot_thread') and self.hot_thread:
            try: self.hot_thread.item_loaded_signal.disconnect()
            except: pass
            try: self.hot_thread.finished_signal.disconnect()
            except: pass
        if hasattr(self, 'search_thread') and self.search_thread:
            try: self.search_thread.results_signal.disconnect()
            except: pass

        self.hot_list.clear()
        self.current_genre = genre
        self.content_stack.setCurrentWidget(self.page_grid)
        self._cached_history_ids = {str(h.get('series_id', '')) for h in self._load_history()}

        if genre == "SAVED":
            self.day_bar.hide()
            self.loading_bar.hide()
            self._duju_missing_covers = []
            self._duju_card_by_row = {}
            saved = self._load_saved()
            self.is_first_movie = False
            if not saved:
                empty = QListWidgetItem("💾 Chưa có phim nào được lưu.\n\nVào 📅 Sắp Ra Mắt, thấy phim thích thì bấm\n'💾 Lưu phim này' để tải sau khi phim lên sóng.")
                empty.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                empty.setFlags(Qt.ItemFlag.NoItemFlags)
                self.hot_list.addItem(empty); return
            for s in saved:
                # Khi xem lại: thử cho tải (phim có thể đã lên sóng). Card thường
                # (không phải schedule) -> bấm vào sẽ quét hongguo như bình thường.
                self._render_single_hot_movie({
                    "title": s.get("title", ""),
                    "series_id": str(s.get("series_id", "")),
                    "total_episodes": 0,
                    "cover_url": s.get("cover_url", ""),
                    "score": "", "play_str": "",
                    "tags": [f"⏰ {s.get('showtime')}" ] if s.get("showtime") else [],
                    "is_local": True, "from_duju": True, "from_saved": True,
                }, _direct=True)
            # tải cover cho phim đã lưu
            covers = getattr(self, '_duju_missing_covers', [])
            if covers:
                self._duju_missing_covers = []
                if not (getattr(self, 'duju_cover_thread', None) and self.duju_cover_thread.isRunning()):
                    self.duju_cover_thread = HistoryCoverThread(covers, self._get_covers_dir(), self.auth_token)
                    self.duju_cover_thread.cover_ready.connect(self._on_history_cover_ready)
                    self._keep_thread_alive(self.duju_cover_thread)
                    self.duju_cover_thread.start()
            return

        if genre == "HISTORY":
            self.loading_bar.hide()
            history = self._load_history()
            if not history:
                empty = QListWidgetItem("📭 Bạn chưa tải bộ phim nào.")
                empty.setTextAlignment(Qt.AlignmentFlag.AlignCenter); empty.setFlags(Qt.ItemFlag.NoItemFlags)
                self.hot_list.addItem(empty); return

            covers_dir = self._get_covers_dir()
            missing_covers = []
            for row, h in enumerate(history):
                item = QListWidgetItem()
                title = h.get("title", "Không rõ tên")
                eps = h.get("total_episodes", 0)
                time_str = h.get("timestamp", "")
                eps_line = f"\n({eps} Tập)" if eps else ""
                item.setText(f"{title}{eps_line}\n[✅ Đã tải: {time_str}]")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                
                img_data = None
                cover_path = os.path.join(covers_dir, f"{h.get('series_id')}.img")
                if os.path.exists(cover_path):
                    try:
                        with open(cover_path, 'rb') as f: img_data = f.read()
                    except Exception: pass
                if img_data:
                    pixmap = QPixmap()
                    if pixmap.loadFromData(img_data) and not pixmap.isNull():
                        pixmap = pixmap.scaled(160, 220, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                        item.setIcon(QIcon(pixmap))
                elif h.get('cover_url'):
                    missing_covers.append((row, str(h.get('series_id')), h.get('cover_url')))
                item.setData(Qt.ItemDataRole.UserRole, f"https://hongguoduanju.com/detail?series_id={h.get('series_id')}")
                self.hot_list.addItem(item)

            if missing_covers:
                if getattr(self, 'history_cover_thread', None) and self.history_cover_thread.isRunning():
                    return
                self.history_cover_thread = HistoryCoverThread(missing_covers, covers_dir, self.auth_token)
                self.history_cover_thread.cover_ready.connect(self._on_history_cover_ready)
                self._keep_thread_alive(self.history_cover_thread)
                self.history_cover_thread.start()
            return

        self.loading_bar.show()
        msg = "⏳ Đang kết nối máy chủ để tải kệ phim...\nVui lòng chờ trong giây lát."
        if genre: msg = "⏳ Đang lọc phim, đợi 1 - 2 phút..."
            
        loading_item = QListWidgetItem(msg)
        loading_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter); loading_item.setFlags(Qt.ItemFlag.NoItemFlags) 
        self.hot_list.addItem(loading_item)
        self.is_first_movie = True 
        
        # genre dạng tuple ("DUJU_SUB", sub_id) -> BXH duju theo loại+bảng chọn.
        if isinstance(genre, tuple) and genre and genre[0] == "DUJU_SUB":
            self.day_bar.hide()
            self._duju_missing_covers = []
            self._duju_card_by_row = {}
            self.hot_thread = DujuRankThread("DUJU_SUB", max_movies=40, sub_id=genre[1])
            self.hot_thread.item_loaded_signal.connect(self._render_single_hot_movie)
            self.hot_thread.finished_signal.connect(self._on_hot_movies_finished)
            self._keep_thread_alive(self.hot_thread)
            self.hot_thread.start()
            return

        if isinstance(genre, str) and genre.startswith("DUJU_"):
            self._duju_missing_covers = []
            self._duju_card_by_row = {}
            if genre == "DUJU_schedule":
                # Lịch phim sắp ra mắt: dùng thread riêng + hiện thanh tab ngày.
                want = getattr(self, '_current_day', None)
                self.hot_thread = DujuScheduleThread(want_date=want)
                self.hot_thread.days_ready.connect(self._on_schedule_days)
            else:
                self.day_bar.hide()
                self.hot_thread = DujuRankThread(genre, max_movies=40)
        else:
            self.day_bar.hide()
            self.hot_thread = HotMoviesLoadThread(genre)
        self.hot_thread.item_loaded_signal.connect(self._render_single_hot_movie)
        self.hot_thread.finished_signal.connect(self._on_hot_movies_finished)
        self._keep_thread_alive(self.hot_thread)
        self.hot_thread.start()

    def _on_schedule_days(self, days):
        """Dựng thanh tab ngày cho Sắp Ra Mắt (chỉ dựng 1 lần / lần load)."""
        if self.sender() is not getattr(self, 'hot_thread', None):
            return
        # Xóa nút ngày cũ
        for b in self.day_buttons:
            b.setParent(None)
        self.day_buttons = []
        # bỏ stretch cuối nếu có
        while self.day_bar_layout.count():
            it = self.day_bar_layout.takeAt(0)
            if it.widget(): it.widget().setParent(None)
        if not days:
            self.day_bar.hide(); return
        if self._current_day is None:
            self._current_day = days[0][0]
        for date, label, count in days:
            b = QPushButton(f"{label}\n{count} phim" if count else label)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(38)
            b.setProperty("day_date", date)
            active = (date == self._current_day)
            b.setStyleSheet(
                "QPushButton { background-color: %s; color: #fff; font-size: 11px; "
                "font-weight: bold; border-radius: 8px; padding: 2px 12px; border: none; } "
                "QPushButton:hover { background-color: #d97706; }"
                % ("#f59e0b" if active else "#334155"))
            b.clicked.connect(lambda ch, d=date: self._on_day_clicked(d))
            self.day_bar_layout.addWidget(b)
            self.day_buttons.append(b)
        self.day_bar_layout.addStretch()
        self.day_bar.show()

    def _on_day_clicked(self, date):
        self._current_day = date
        self.load_hot_movies_shelf("DUJU_schedule")

    def _on_hot_movies_finished(self):
        # Cùng lý do như trên: chỉ xử lý nếu đúng là luồng hiện tại báo xong,
        # bỏ qua tín hiệu "finished" rớt muộn từ 1 luồng đã bị thay thế.
        if self.sender() is not getattr(self, 'hot_thread', None):
            return
        self.loading_bar.hide()
        # Nếu không có phim nào load được (server lỗi/timeout/danh mục rỗng),
        # dòng "Đang lọc phim..." sẽ bị kẹt mãi mãi nếu không xử lý ở đây.
        if getattr(self, 'is_first_movie', False):
            self.hot_list.clear()
            self.is_first_movie = False
            empty = QListWidgetItem("😢 Không tải được danh sách phim.\nCó thể do mất mạng hoặc server đang bận.\nHãy thử bấm lại danh mục này.")
            empty.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.hot_list.addItem(empty)

        # Phim duju: tải ảnh bìa nền rồi vẽ vào card (bo góc + badge).
        duju_covers = getattr(self, '_duju_missing_covers', None)
        if duju_covers:
            self._duju_missing_covers = []
            if not (getattr(self, 'duju_cover_thread', None) and self.duju_cover_thread.isRunning()):
                self.duju_cover_thread = HistoryCoverThread(
                    duju_covers, self._get_covers_dir(), self.auth_token)
                self.duju_cover_thread.cover_ready.connect(self._on_history_cover_ready)
                self._keep_thread_alive(self.duju_cover_thread)
                self.duju_cover_thread.start()

    def _on_history_cover_ready(self, row, img_bytes):
        # Nếu row này là card duju -> vẽ poster bo góc + badge vào card.
        card = getattr(self, '_duju_card_by_row', {}).get(row)
        if card is not None:
            try:
                card.set_poster(img_bytes)
            except Exception:
                pass
            return
        # Ngược lại: item thường (lịch sử / server) -> gán icon.
        item = self.hot_list.item(row)
        if not item: return
        pixmap = QPixmap()
        if pixmap.loadFromData(img_bytes) and not pixmap.isNull():
            pixmap = pixmap.scaled(160, 220, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
            item.setIcon(QIcon(pixmap))

    def _render_history_sidebar(self):
        if not hasattr(self, 'history_list'): return
        history = self._load_history()
        downloaded_ids = {str(h.get('series_id')) for h in history}
        scanned = [s for s in self._load_history() if str(s.get('series_id')) not in downloaded_ids]
        
        sig = (tuple((s.get('series_id'), s.get('ts')) for s in scanned),
               tuple((h.get('series_id'), h.get('timestamp'), h.get('total_episodes')) for h in history))
        if sig == getattr(self, '_history_sig', None) and self.history_list.count() > 0:
            return
        self._history_sig = sig
        if not hasattr(self, '_sidebar_icon_cache'): self._sidebar_icon_cache = {}
        self.history_list.clear()
        if not history and not scanned:
            empty = QListWidgetItem("📭 Chưa tải phim nào")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.history_list.addItem(empty)
            return
        covers_dir = self._get_covers_dir()
        missing = []
        
        merged = [("scan", s) for s in scanned] + [("done", h) for h in history]
        for row, (kind, h) in enumerate(merged):
            item = QListWidgetItem()
            title = h.get("title", "Không rõ tên")
            eps = h.get("total_episodes", 0)
            time_str = h.get("timestamp", "")
            eps_line = f" • {eps} Tập" if eps else ""
            if kind == "scan":
                item.setText(f"{title}{eps_line}\n⏳ Chưa tải • quét lúc {time_str}")
                item.setForeground(QColor("#f59e0b"))
            else:
                item.setText(f"{title}{eps_line}\n✅ {time_str}")
            sid = str(h.get('series_id'))
            icon = self._sidebar_icon_cache.get(sid)
            if icon is None:
                cover_path = os.path.join(covers_dir, f"{sid}.img")
                if os.path.exists(cover_path):
                    try:
                        pixmap = QPixmap()
                        with open(cover_path, 'rb') as f:
                            if pixmap.loadFromData(f.read()) and not pixmap.isNull():
                                icon = QIcon(pixmap.scaled(52, 70, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation))
                                self._sidebar_icon_cache[sid] = icon
                    except Exception: pass
            if icon:
                item.setIcon(icon)
            elif h.get('cover_url'):
                missing.append((row, sid, h.get('cover_url')))
            item.setData(Qt.ItemDataRole.UserRole, f"https://hongguoduanju.com/detail?series_id={h.get('series_id')}")
            self.history_list.addItem(item)
        if missing:
            if getattr(self, 'sidebar_cover_thread', None) and self.sidebar_cover_thread.isRunning():
                return
            self.sidebar_cover_thread = HistoryCoverThread(missing, covers_dir, self.auth_token)
            self.sidebar_cover_thread.cover_ready.connect(self._on_sidebar_cover_ready)
            self._keep_thread_alive(self.sidebar_cover_thread)
            self.sidebar_cover_thread.start()

    def _on_sidebar_cover_ready(self, row, img_bytes):
        item = self.history_list.item(row)
        if not item: return
        pixmap = QPixmap()
        if pixmap.loadFromData(img_bytes) and not pixmap.isNull():
            icon = QIcon(pixmap.scaled(52, 70, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation))
            item.setIcon(icon)
            url = item.data(Qt.ItemDataRole.UserRole) or ""
            sid = url.split("series_id=")[-1] if "series_id=" in url else ""
            if sid and hasattr(self, '_sidebar_icon_cache'): self._sidebar_icon_cache[sid] = icon

    def _on_history_item_clicked(self, item):
        url = item.data(Qt.ItemDataRole.UserRole)
        if not url: return
        if getattr(self, 'scan_thread', None) and self.scan_thread.isRunning(): return
        sid = url.split("series_id=")[-1] if "series_id=" in url else ""
        if sid and sid == str(getattr(self, 'current_series_id', '')) and self.table.rowCount() > 0:
            self.content_stack.setCurrentWidget(self.page_detail)
            return
        self.url_input.setText(url)
        self._from_shelf = True  # phim từ lịch sử: cho phép cả khách test
        self._scan()

    def _render_single_hot_movie(self, m, _direct=False):
        # Chặn tín hiệu "rớt muộn" từ 1 luồng tải CŨ (VD: bấm danh mục 2 lần liên
        # tiếp trong lúc lần 1 chưa kịp trả lời) - chỉ nhận tín hiệu từ luồng
        # đang là self.hot_thread hiện tại, bỏ qua mọi tín hiệu từ luồng đã cũ.
        # _direct=True: gọi thẳng (VD danh sách Phim Đã Lưu), không qua thread.
        if not _direct and self.sender() is not getattr(self, 'hot_thread', None):
            return
        if self.is_first_movie:
            self.hot_list.clear()
            self.is_first_movie = False

        title = m.get("title", "Phim Hot Gợi Ý")
        eps = m.get("total_episodes", 0)
        series_id = str(m.get("series_id", ""))
        url = m.get("url")
        if not url and series_id:
            url = f"https://hongguoduanju.com/detail?series_id={series_id}"

        # Phim duju -> card đẹp (MovieCard) với badge điểm/lượt/thể loại.
        if m.get("from_duju"):
            # Phim SẮP RA MẮT chưa có trên hongguo -> đánh dấu url đặc biệt để
            # bấm vào chỉ báo "sắp ra mắt", không quét tải (tránh lỗi Không tìm thấy).
            card_url = url
            if m.get("from_schedule"):
                st = m.get("showtime", "")
                card_url = f"SCHEDULE::{series_id}::{m.get('title','')}::{st}"
            data = dict(m); data["url"] = card_url
            card = MovieCard(data)
            card.clicked_signal.connect(self._on_card_clicked)
            card.save_signal.connect(self._add_saved_movie)
            if m.get("from_schedule") and self._is_saved(series_id):
                card.mark_saved(True)
            item = QListWidgetItem()
            # sizeHint = gridSize để KHÔNG bị chồng/lệch (card tự đặt fixed size,
            # nhưng ô list phải bằng grid thì lưới mới đều).
            item.setSizeHint(self.hot_list.gridSize())
            item.setData(Qt.ItemDataRole.UserRole, card_url or "")
            self.hot_list.addItem(item)
            self.hot_list.setItemWidget(item, card)
            row = self.hot_list.count() - 1
            self._duju_card_by_row = getattr(self, '_duju_card_by_row', {})
            self._duju_card_by_row[row] = card
            if m.get("cover_url"):
                if not hasattr(self, '_duju_missing_covers'):
                    self._duju_missing_covers = []
                self._duju_missing_covers.append((row, series_id, m.get("cover_url")))
            return

        # Phim server -> giữ nguyên cách cũ (icon + text).
        item = QListWidgetItem()
        downloaded_tag = "\n[✅ Đã tải trong bộ nhớ]" if series_id in self._cached_history_ids else ""
        item.setText(f"{title}\n({eps} Tập){downloaded_tag}")
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        item.setSizeHint(self.hot_list.gridSize())  # đồng nhất ô -> lưới đều
        img_data = m.get("img_data")
        if img_data:
            pixmap = QPixmap()
            if pixmap.loadFromData(img_data) and not pixmap.isNull():
                pixmap = pixmap.scaled(160, 220, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                item.setIcon(QIcon(pixmap))
        item.setData(Qt.ItemDataRole.UserRole, url or "")
        self.hot_list.addItem(item)

    def _on_card_clicked(self, url):
        """Card duju được bấm -> mở/quét phim (dùng chung luồng _from_shelf)."""
        # Phim SẮP RA MẮT: chưa có trên hongguo -> chỉ báo, không quét tải.
        if url.startswith("SCHEDULE::"):
            parts = url.split("::")
            title = parts[2] if len(parts) > 2 else "Phim này"
            st = parts[3] if len(parts) > 3 else ""
            msg = f"🎬 \"{title}\" là phim SẮP RA MẮT, hiện chưa thể tải."
            if st:
                msg += f"\n⏰ Giờ chiếu dự kiến: {st}"
            msg += "\n\nDanh sách này chỉ để tham khảo trước. Khi phim lên sóng, "
            msg += "bạn tìm lại bằng nút Tất Cả hoặc ô tìm kiếm để tải nhé!"
            QMessageBox.information(self, "Phim sắp ra mắt", msg)
            return
        if getattr(self, 'scan_thread', None) and self.scan_thread.isRunning():
            return
        sid = url.split("series_id=")[-1] if "series_id=" in url else ""
        if not sid:
            return
        # Mở TRANG THÔNG TIN phim (ngày, mô tả, diễn viên) trước, có nút Tải.
        self._open_info_page(sid, url)

    def _open_info_page(self, series_id, url):
        """Hiện trang thông tin phim kiểu duju, fetch detail nền."""
        self._info_url = url
        self._info_sid = str(series_id)
        # Dựng khung loading
        for i in reversed(range(self.info_layout.count())):
            w = self.info_layout.itemAt(i).widget()
            if w: w.setParent(None)
        self.content_stack.setCurrentWidget(self.page_info)
        loading = QLabel("⏳ Đang tải thông tin phim...")
        loading.setStyleSheet("color:#94a3b8; font-size:14px;")
        self.info_layout.addWidget(loading)
        # fetch detail duju nền
        self.detail_thread = DujuDetailThread(series_id)
        self.detail_thread.detail_ready.connect(self._on_detail_ready)
        self._keep_thread_alive(self.detail_thread)
        self.detail_thread.start()

    def _on_detail_ready(self, info):
        if str(info.get("series_id")) != str(getattr(self, '_info_sid', '')):
            return
        # xóa loading
        for i in reversed(range(self.info_layout.count())):
            w = self.info_layout.itemAt(i).widget()
            if w: w.setParent(None)

        # Nút quay lại
        row_top = QHBoxLayout()
        btn_back = QPushButton("← Quay lại")
        btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_back.setStyleSheet("QPushButton { background:#334155; color:#fff; border:none; border-radius:8px; padding:6px 14px; font-weight:bold; } QPushButton:hover { background:#475569; }")
        btn_back.clicked.connect(lambda: self.content_stack.setCurrentWidget(self.page_grid))
        row_top.addWidget(btn_back); row_top.addStretch()
        w_top = QWidget(); w_top.setLayout(row_top)
        self.info_layout.addWidget(w_top)

        # Header: poster + tên + ngày + mô tả
        header = QHBoxLayout(); header.setSpacing(18)
        poster = QLabel(); poster.setFixedSize(180, 240)
        poster.setStyleSheet("background:#0f172a; border-radius:12px;")
        poster.setAlignment(Qt.AlignmentFlag.AlignCenter); poster.setText("🎬")
        # tải poster
        cpath = os.path.join(self._get_covers_dir(), f"{self._info_sid}.img")
        if os.path.exists(cpath):
            pm = QPixmap(cpath)
            if not pm.isNull():
                poster.setPixmap(pm.scaled(180,240,Qt.AspectRatioMode.KeepAspectRatioByExpanding,Qt.TransformationMode.SmoothTransformation))
        header.addWidget(poster)

        right = QVBoxLayout(); right.setSpacing(8)
        lbl_name = QLabel(info.get("title","Phim"))
        lbl_name.setStyleSheet("color:#f1f5f9; font-size:20px; font-weight:bold;")
        lbl_name.setWordWrap(True)
        right.addWidget(lbl_name)
        if info.get("release_date"):
            lbl_date = QLabel(f"📅 Lên sóng ngày: {info['release_date']}")
            lbl_date.setStyleSheet("color:#f59e0b; font-size:14px; font-weight:bold;")
            right.addWidget(lbl_date)
        if info.get("tags"):
            lbl_tags = QLabel("🏷 " + " · ".join(info["tags"]))
            lbl_tags.setStyleSheet("color:#94a3b8; font-size:12px;")
            lbl_tags.setWordWrap(True)
            right.addWidget(lbl_tags)
        # nút tải
        btn_dl = QPushButton("▶️  Tải phim này")
        btn_dl.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dl.setFixedHeight(42)
        btn_dl.setStyleSheet("QPushButton { background:#059669; color:#fff; font-size:15px; font-weight:bold; border:none; border-radius:10px; padding:8px 24px; } QPushButton:hover { background:#047857; }")
        btn_dl.clicked.connect(self._start_download_from_info)
        right.addWidget(btn_dl)
        right.addStretch()
        w_right = QWidget(); w_right.setLayout(right)
        header.addWidget(w_right, 1)
        w_header = QWidget(); w_header.setLayout(header)
        self.info_layout.addWidget(w_header)

        # Mô tả
        if info.get("intro"):
            lbl_i = QLabel("📖 Nội dung:")
            lbl_i.setStyleSheet("color:#f1f5f9; font-size:15px; font-weight:bold;")
            self.info_layout.addWidget(lbl_i)
            desc = QLabel(info["intro"])
            desc.setWordWrap(True)
            desc.setStyleSheet("color:#cbd5e1; font-size:13px; line-height:1.5;")
            self.info_layout.addWidget(desc)

        # Diễn viên
        if info.get("actors"):
            lbl_a = QLabel("🎭 Diễn viên:")
            lbl_a.setStyleSheet("color:#f1f5f9; font-size:15px; font-weight:bold;")
            self.info_layout.addWidget(lbl_a)
            cast = " · ".join([f"{n} (vai {r})" for n, r in info["actors"]])
            lbl_cast = QLabel(cast)
            lbl_cast.setWordWrap(True)
            lbl_cast.setStyleSheet("color:#cbd5e1; font-size:13px;")
            self.info_layout.addWidget(lbl_cast)

        self.info_layout.addStretch()

    def _start_download_from_info(self):
        """Bấm 'Tải phim này' -> quét hongguo như bình thường."""
        url = getattr(self, '_info_url', '')
        if not url:
            return
        self.url_input.setText(url)
        self._from_shelf = True
        self._scan()

    def _on_hot_movie_clicked(self, item):
        # Nếu item là CARD duju (có widget) -> đã có card.clicked_signal xử lý
        # (mở trang thông tin). Bỏ qua ở đây để không quét thẳng đè lên.
        if self.hot_list.itemWidget(item) is not None:
            return
        url = item.data(Qt.ItemDataRole.UserRole)
        if not url: return
        if getattr(self, 'scan_thread', None) and self.scan_thread.isRunning(): return
        sid = url.split("series_id=")[-1] if "series_id=" in url else ""
        if sid and sid == str(getattr(self, 'current_series_id', '')) and self.table.rowCount() > 0:
            self.content_stack.setCurrentWidget(self.page_detail)
            return
        self.url_input.setText(url)
        self._from_shelf = True  # phim từ kho/kết quả search đã lọc: cho phép cả khách test
        self._scan()

    def _go_back(self):
        if getattr(self, 'monitor_thread', None): self.monitor_thread.stop()
        self.url_input.clear()
        if getattr(self, 'current_genre', None) == "HISTORY":
            self.load_hot_movies_shelf("HISTORY")
            return
        self.content_stack.setCurrentWidget(self.page_grid)

    def _normalize_url(self, raw_url):
        match = re.search(r"(?:https?://)?(?:www\.)?duju\.info/series/(\d+)", raw_url)
        if match:
            return f"https://hongguoduanju.com/detail?series_id={match.group(1)}"
        if "hongguoduanju.com/detail" in raw_url or "hongguoduanju.com/player" in raw_url: return raw_url
        video_series_id = None
        decoded = raw_url
        for _ in range(4):
            new_decoded = unquote(decoded)
            if new_decoded == decoded: break
            decoded = new_decoded

        match = re.search(r'"video_series_id"\s*:\s*"(\d+)"', decoded)
        if match: video_series_id = match.group(1)

        if not video_series_id:
            try:
                parsed = urlparse(raw_url); params = parse_qs(parsed.query)
                zlink = params.get("zlink", [None])[0]
                if zlink:
                    zlink_decoded = unquote(zlink); zlink_parsed = urlparse(zlink_decoded); zlink_params = parse_qs(zlink_parsed.query)
                    scheme_params_raw = zlink_params.get("schemeParams", [None])[0]
                    if scheme_params_raw:
                        try: scheme_json = json.loads(unquote(scheme_params_raw)); video_series_id = str(scheme_json.get("video_series_id", ""))
                        except: pass
                if not video_series_id:
                    scheme_params_raw = params.get("schemeParams", [None])[0]
                    if scheme_params_raw:
                        try: scheme_json = json.loads(unquote(scheme_params_raw)); video_series_id = str(scheme_json.get("video_series_id", ""))
                        except: pass
            except: pass

        if not video_series_id:
            match = re.search(r'video_series_id[=%22":]+(\d{15,25})', decoded)
            if match: video_series_id = match.group(1)

        if video_series_id: return f"https://hongguoduanju.com/detail?series_id={video_series_id}"
        return raw_url

    def _extract_url_from_text(self, text):
        match = re.search(r'(https?://\S+)', text)
        return match.group(1) if match else text

    def _extract_urls_from_text(self, text):
        """Lấy tất cả link từ nội dung dán, giữ thứ tự và loại link trùng."""
        found = re.findall(r'https?://[^\s<>"\']+', text or '', flags=re.IGNORECASE)
        urls = []
        seen = set()
        duplicate_count = 0
        for value in found:
            value = value.rstrip('.,;)]}>')
            normalized = self._normalize_url(value)
            if not normalized:
                continue
            if normalized in seen:
                duplicate_count += 1
                continue
            seen.add(normalized)
            urls.append(normalized)
        self._duplicate_paste_count = duplicate_count
        return urls

    def _start_batch_download(self):
        """Tải lần lượt TẤT CẢ các tab: xong bộ này tự sang bộ kế tiếp."""
        if getattr(self, '_batch_running', False):
            QMessageBox.information(self, "Đang chạy", "Đang tải hàng loạt, vui lòng đợi.")
            return
        # gom các tab đã quét được (có series_id + có tập trong bảng)
        self._save_current_tab_state()
        tabs_to_run = []
        for i in range(self.series_tabs.count()):
            w = self.series_tabs.widget(i)
            d = self._tab_data.get(w, {})
            if d.get("series_id") and w.rowCount() > 0:
                tabs_to_run.append(i)
        if not tabs_to_run:
            QMessageBox.information(self, "Chưa có bộ nào",
                "Hãy quét ít nhất 1 bộ (dán link rồi bấm Quét) trước khi tải hàng loạt.")
            return
        self._batch_tab_queue = tabs_to_run
        self._batch_total = len(tabs_to_run)
        self._batch_done = 0
        self._batch_running = True
        self.btn_batch_dl.setEnabled(False)
        self.btn_batch_dl.setText(f"📥 Đang tải (0/{self._batch_total})")
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.show()
            self.txt_stt_log.append(f"📋 Tải hàng loạt {self._batch_total} bộ (lần lượt)...")
        self._batch_run_next_tab()

    def _batch_run_next_tab(self):
        if not self._batch_tab_queue:
            if (getattr(self, '_bg_stt_series_queue', [])
                    or getattr(self, '_bg_stt_series_active', [])):
                self._batch_waiting_bg_stt = True
                self.btn_batch_dl.setText(
                    f"🔤 Chờ tách sub ({len(self._bg_stt_series_active)}/{MAX_PARALLEL_STT} bộ)")
                self.lbl_status.setText(
                    f"✅ Đã tải xong các bộ · đang chờ tối đa {MAX_PARALLEL_STT} bộ tách sub song song...")
                return
            self._batch_waiting_bg_stt = False
            self._batch_running = False
            self.btn_batch_dl.setEnabled(True)
            self.btn_batch_dl.setText("📥 Tải hàng loạt")
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.append(
                    f"🎉 Đã tải và xử lý xong toàn bộ {self._batch_total} bộ!")
            QMessageBox.information(
                self, "Xong",
                f"Đã hoàn tất toàn bộ {self._batch_total} bộ trong hàng đợi\n"
                "(bao gồm tải và các bước tự động đã bật).")
            return
        idx = self._batch_tab_queue.pop(0)
        self.btn_batch_dl.setText(f"📥 Đang tải ({self._batch_done}/{self._batch_total})")
        # chuyển sang tab đó (kích hoạt _on_series_tab_changed -> self.table + config đúng)
        self.series_tabs.setCurrentIndex(idx)
        # nạp đúng cấu hình riêng của tab này (phòng khi signal chưa kịp chạy)
        d = self._tab_data.get(self.table, {})
        if d.get("config"):
            self._apply_config(d["config"])
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.append(f"▶️ [{self._batch_done + 1}/{self._batch_total}] Tải bộ: {self.current_title}")
        # Chỉ chọn các tập CHƯA có trên máy. Trước đây chọn cả dòng "Đã có
        # trên máy" làm _download_selected bật cảnh báo tải trùng và hàng đợi
        # đứng mãi ở bộ kế tiếp vì không có callback hoàn tất.
        t = self.table
        need_download = 0
        skipped_on_disk = 0
        for r in range(t.rowCount()):
            it = t.item(r, 0)
            if it and (it.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                status_item = t.item(r, 3)
                status_text = status_item.text() if status_item else ""
                already_on_disk = "Đã có trên máy" in status_text
                if already_on_disk:
                    it.setCheckState(Qt.CheckState.Unchecked)
                    skipped_on_disk += 1
                else:
                    it.setCheckState(Qt.CheckState.Checked)
                    need_download += 1

        if need_download <= 0:
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.append(
                    f"⏭ Bộ '{self.current_title}' đã đủ {skipped_on_disk} tập trên máy — tự chuyển bộ kế.")
            self.lbl_status.setText(
                f"⏭ Bộ này đã có đủ {skipped_on_disk} tập — đang chuyển bộ kế tiếp...")
            QTimer.singleShot(300, self._batch_tab_finished)
            return
        QTimer.singleShot(400, self._download_selected)

    def _batch_tab_finished(self):
        """Gọi khi 1 bộ (1 tab) đã xử lý xong -> sang tab kế tiếp.
        Chống gọi trùng bằng cờ _batch_advancing."""
        if not getattr(self, '_batch_running', False):
            return
        if getattr(self, '_batch_advancing', False):
            return
        self._batch_advancing = True
        self._batch_done += 1
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.append(f"✔️ Xong bộ {self._batch_done}/{self._batch_total}. Sang bộ kế...")
        def _go():
            self._batch_advancing = False
            self._batch_run_next_tab()
        QTimer.singleShot(2000, _go)

    def _config_widgets(self):
        """Danh sách (tên, widget, kiểu) các widget cấu hình cần nhớ theo tab.
        kiểu: 'chk' (checkbox), 'cbo' (combo - lưu index), 'int'/'dbl' (spin)."""
        specs = [
            ("chk_auto_stt", "chk"), ("chk_do_translate", "chk"),
            ("chk_auto_dub", "chk"), ("chk_remove_bgm", "chk"), ("chk_bgm_del_original", "chk"),
            ("chk_del_original", "chk"), ("chk_mute_original", "chk"), ("chk_show_browser", "chk"),
            ("chk_use_gpu", "chk"),
            ("cb_translate_engine", "cbo"), ("merge_mode_combo", "cbo"), ("cmb_dub_voice", "cbo"),
            ("cmb_stt_src", "cbo"), ("cmb_stt_out", "cbo"), ("threads_combo", "cbo"),
            ("chunk_spinbox", "int"), ("spn_bgm_parallel", "int"), ("spn_orig_volume", "int"),
            ("spn_trans_workers", "int"), ("spn_tts_workers", "int"),
            ("spn_dub_rate", "dbl"),
        ]
        out = []
        for name, kind in specs:
            w = getattr(self, name, None)
            if w is not None:
                out.append((name, w, kind))
        return out

    def _snapshot_config(self):
        """Chụp cấu hình hiện tại của khu điều khiển thành dict."""
        cfg = {}
        for name, w, kind in self._config_widgets():
            try:
                if kind == "chk":
                    cfg[name] = w.isChecked()
                elif kind == "cbo":
                    cfg[name] = w.currentIndex()
                else:
                    cfg[name] = w.value()
            except Exception:
                pass
        return cfg

    def _apply_config(self, cfg):
        """Áp 1 dict cấu hình lên khu điều khiển (dùng khi đổi tab / tải hàng loạt)."""
        if not cfg:
            return
        for name, w, kind in self._config_widgets():
            if name not in cfg:
                continue
            try:
                w.blockSignals(True)
                if kind == "chk":
                    w.setChecked(bool(cfg[name]))
                elif kind == "cbo":
                    w.setCurrentIndex(int(cfg[name]))
                else:
                    w.setValue(cfg[name])
            except Exception:
                pass
            finally:
                w.blockSignals(False)

    def _save_current_tab_config(self):
        """Lưu cấu hình hiện tại vào tab đang mở."""
        t = getattr(self, 'table', None)
        if t is not None and t in getattr(self, '_tab_data', {}):
            self._tab_data[t]["config"] = self._snapshot_config()

    def _sync_config_to_all_tabs(self):
        """Nút Đồng bộ: copy cấu hình tab hiện tại sang TẤT CẢ các tab khác."""
        cur = self._snapshot_config()
        n = 0
        for i in range(self.series_tabs.count()):
            w = self.series_tabs.widget(i)
            if w in self._tab_data:
                self._tab_data[w]["config"] = dict(cur)
                n += 1
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.show()
            self.txt_stt_log.append(f"🔄 Đã đồng bộ cấu hình hiện tại sang {n} tab.")
        QMessageBox.information(self, "Đã đồng bộ",
            f"Đã áp cấu hình của tab hiện tại cho tất cả {n} bộ.")

    def _dl_table(self):
        """Trả về bảng của bộ ĐANG TẢI (nếu đang tải) để cập nhật trạng thái
        đúng bộ, kể cả khi người dùng đã chuyển sang xem tab khác. Nếu không
        có phiên tải nào, trả về bảng đang xem."""
        t = getattr(self, '_active_dl_table', None)
        if t is not None:
            try:
                # đảm bảo bảng còn tồn tại trong các tab
                if t in getattr(self, '_tab_data', {}):
                    return t
            except Exception:
                pass
        return self.table

    def _make_episode_table(self):
        """Tạo 1 bảng chọn-tập chuẩn (dùng cho mỗi tab bộ phim)."""
        t = QTableWidget(); t.setColumnCount(4)
        t.setHorizontalHeaderLabels(["Chọn Tập", "", "Tên File", "Trạng Thái Link"])
        t.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        t.setColumnWidth(0, 90); t.setColumnWidth(1, 50); t.setColumnWidth(3, 170)
        t.verticalHeader().setVisible(False); t.setShowGrid(False); t.setAlternatingRowColors(True)
        t.setFocusPolicy(Qt.FocusPolicy.NoFocus); t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        t.setIconSize(QSize(40, 50))
        t.setStyleSheet("QTableWidget { background-color: #111827; alternate-background-color: #1f2937; color: #e2e8f0; border: none; outline: none; font-size: 13px; } QHeaderView::section { background-color: #0f172a; color: #94a3b8; padding: 12px; font-weight: bold; border: none; border-bottom: 1px solid #374151; } QTableWidget::item { padding: 6px; border-bottom: 1px solid transparent; } QTableWidget::item:hover { background-color: #334155; } QTableWidget::indicator { width: 18px; height: 18px; border: 2px solid #475569; border-radius: 4px; } QTableWidget::indicator:checked { background-color: #10b981; border-color: #10b981; } QScrollBar:vertical { border: none; background: #111827; width: 8px; margin: 0px; } QScrollBar::handle:vertical { background: #374151; border-radius: 4px; min-height: 20px; } QScrollBar::handle:vertical:hover { background: #4b5563; }")
        return t

    def _save_current_tab_state(self):
        """Lưu series_id/title/episodes hiện tại vào tab đang mở (trước khi đổi tab)."""
        t = getattr(self, 'table', None)
        if t is None or t not in getattr(self, '_tab_data', {}):
            return
        self._tab_data[t].update({
            "series_id": getattr(self, 'current_series_id', ''),
            "title": getattr(self, 'current_title', ''),
            "episodes": getattr(self, 'current_episodes', []),
            "cover_url": getattr(self, 'current_cover_url', ''),
            "intro": getattr(self, 'current_intro', ''),
            "original_title": getattr(self, 'current_original_title', ''),
            "summary_source": getattr(self, 'current_summary_source', ''),
            "cover_bytes": getattr(self, 'current_cover_bytes', None),
            "cover_pixmap": getattr(self, 'current_cover_pixmap', None),
            "total_eps": getattr(self, 'current_total_eps', 0),
            # Khong luu job cu; tranh tab khoi phuc tu bat monitor sau khi mo app.
            "job_id": "",
        })

    def _on_series_tab_changed(self, index):
        """Khi người dùng chuyển tab: trỏ self.table sang bảng của tab mới và
        khôi phục series_id/title/episodes + CẤU HÌNH của tab đó."""
        # lưu tab cũ trước (state + config)
        self._save_current_tab_state()
        if hasattr(self, '_config_widgets'):
            self._save_current_tab_config()
        w = self.series_tabs.widget(index)
        if w is None:
            return
        self.table = w
        d = self._tab_data.get(w, {})
        self.current_series_id = d.get("series_id", "")
        self.current_title = d.get("title", "")
        self.current_episodes = d.get("episodes", [])
        self.current_cover_url = d.get("cover_url", "")
        self.current_intro = d.get("intro", "")
        self.current_original_title = d.get("original_title", "")
        self.current_summary_source = d.get("summary_source", "")
        self.current_cover_bytes = d.get("cover_bytes")
        self.current_cover_pixmap = d.get("cover_pixmap")
        self.current_total_eps = d.get("total_eps", 0)
        # Hongguo direct mode khong dung job queue.
        self.current_job_id = ""
        # nạp cấu hình riêng của tab này (nếu đã lưu)
        if hasattr(self, '_apply_config') and d.get("config"):
            self._apply_config(d["config"])

    def _close_series_tab(self, index):
        """Đóng 1 tab bộ phim. Luôn giữ ít nhất 1 tab."""
        if self.series_tabs.count() <= 1:
            QMessageBox.information(self, "Không thể đóng", "Phải còn ít nhất 1 tab.")
            return
        w = self.series_tabs.widget(index)
        if w is getattr(self, '_active_dl_table', None):
            mgr = getattr(self, 'download_manager', None)
            if mgr is not None and not getattr(mgr, '_all_done_emitted', False):
                QMessageBox.information(
                    self, "Bộ đang tải", "Không thể đóng tab của bộ đang tải. Hãy chờ tải xong.")
                return
        monitor = self._tab_data.get(w, {}).get("monitor_thread")
        if monitor:
            try: monitor.stop()
            except Exception: pass
        if w in self._tab_data:
            del self._tab_data[w]
        self.series_tabs.removeTab(index)
        # cập nhật self.table theo tab hiện tại
        self._on_series_tab_changed(self.series_tabs.currentIndex())

    def _new_series_tab(self, title="Phim mới"):
        """Tạo 1 tab bộ phim mới (bảng rỗng) và chuyển sang nó."""
        self._save_current_tab_state()
        if hasattr(self, '_config_widgets'):
            self._save_current_tab_config()
        t = self._make_episode_table()
        # tab mới thừa hưởng cấu hình hiện tại làm mặc định (chỉnh riêng sau)
        init_cfg = self._snapshot_config() if hasattr(self, '_snapshot_config') else {}
        self._tab_data[t] = {"series_id": "", "title": title, "episodes": [], "config": init_cfg}
        idx = self.series_tabs.addTab(t, title)
        self.series_tabs.setCurrentIndex(idx)   # -> kích hoạt _on_series_tab_changed
        return t

    def _scan(self):
        raw_text = self.url_input.toPlainText().strip()
        if not raw_text:
            QMessageBox.warning(self, "Lỗi", "Vui lòng dán Link hoặc nhập Tên phim vào ô trống!")
            return

        urls = self._extract_urls_from_text(raw_text)
        is_url = bool(urls) or "hongguoduanju.com" in raw_text or "duju.info/series/" in raw_text

        if not is_url:
            self._search_keyword(raw_text)
            return

        # Cờ: phim được chọn từ trong kho/lịch sử/kết quả search (đã lọc), luôn cho phép
        from_shelf = getattr(self, '_from_shelf', False)
        self._from_shelf = False  # reset ngay sau khi đọc

        # Khách chưa mở khóa VIP (test): chỉ được dùng phim có sẵn trong kho, không cho quét link phim ngoài
        if not from_shelf and not self._is_vip():
            # Hỏi lại server phòng khi admin vừa mở khóa
            self._refresh_vip_status()
        if not from_shelf and not self._is_vip():
            QMessageBox.information(
                self, "Tính năng chưa được mở khóa",
                "🔒 Tính năng này chưa được mở khóa.\n\n"
                "Vui lòng liên hệ Admin để được hỗ trợ."
            )
            return

        if not urls:
            raw_url = self._extract_url_from_text(raw_text)
            urls = [self._normalize_url(raw_url)]
        self._queue_series_scans(urls)

    def _queue_series_scans(self, urls):
        """Xếp hàng quét link; mỗi link có một bảng/tab và state độc lập."""
        if getattr(self, '_scan_queue_running', False):
            QMessageBox.information(self, "Đang quét", "Vui lòng chờ danh sách link hiện tại quét xong.")
            return

        urls = [u for u in urls if u]
        if not urls:
            return

        self._save_current_tab_state()
        targets = []
        current_data = self._tab_data.get(self.table, {})
        current_is_empty = not current_data.get("series_id") and self.table.rowCount() == 0

        for pos, url in enumerate(urls):
            if pos == 0 and current_is_empty:
                target = self.table
            else:
                target = self._new_series_tab(f"Đang quét {pos + 1}")
            targets.append((target, url))

        self._scan_queue = targets
        self._scan_queue_total = len(targets)
        self._scan_queue_done = 0
        self._scan_duplicate_count = int(getattr(self, '_duplicate_paste_count', 0) or 0)
        self._scan_queue_running = True
        self.btn_scan.setEnabled(False)
        self.content_stack.setCurrentWidget(self.page_detail)
        self._start_next_series_scan()

    def _start_next_series_scan(self):
        if not getattr(self, '_scan_queue', []):
            total = getattr(self, '_scan_queue_total', 0)
            duplicates = getattr(self, '_scan_duplicate_count', 0)
            self._scan_queue_running = False
            self.btn_scan.setEnabled(True)
            self.btn_scan.setText("🔍 Tìm / Quét Phim")
            kept = max(0, total - max(0, duplicates - int(getattr(self, '_duplicate_paste_count', 0) or 0)))
            duplicate_note = f" · Bỏ qua {duplicates} bộ trùng" if duplicates else ""
            self.lbl_status.setText(
                f"✅ Đã xử lý xong {kept} bộ, mỗi bộ nằm trong một tab riêng{duplicate_note}.")
            return

        target, url = self._scan_queue.pop(0)
        if target not in self._tab_data:
            self._scan_item_finished()
            return

        self.content_stack.setCurrentWidget(self.page_detail)

        old_monitor = self._tab_data[target].get("monitor_thread")
        if old_monitor:
            try: old_monitor.stop()
            except Exception: pass

        target.setRowCount(0)
        self._tab_data[target].update({
            "series_id": "", "episodes": [], "source_url": url,
            "scan_status": "loading"
        })
        idx = self.series_tabs.indexOf(target)
        if idx >= 0:
            self.series_tabs.setTabText(idx, f"⏳ Bộ {self._scan_queue_done + 1}")

        self.btn_scan.setText(
            f"⏳ Đang quét {self._scan_queue_done + 1}/{self._scan_queue_total}...")
        self.lbl_status.setText(f"🔎 Đang quét bộ {self._scan_queue_done + 1}/{self._scan_queue_total}...")

        thread = HonggouScanThread(url, self.auth_token)
        self.scan_thread = thread
        self._keep_thread_alive(thread)
        thread.scan_result.connect(lambda data, t=target: self._on_scan_result_for_tab(t, data))
        thread.error_signal.connect(lambda msg, t=target: self._on_scan_error_for_tab(t, msg))
        thread.url_resolved_signal.connect(
            lambda resolved, t=target: self._tab_data.get(t, {}).update({"resolved_url": resolved}))
        thread.start()

    def _scan_item_finished(self):
        self._scan_queue_done = getattr(self, '_scan_queue_done', 0) + 1
        QTimer.singleShot(0, self._start_next_series_scan)

    def _search_keyword(self, keyword):
        self.content_stack.setCurrentWidget(self.page_grid)
        for btn in self.genre_buttons: btn.setStyleSheet("QPushButton { background-color: #0ea5e9; color: #ffffff; font-weight: bold; font-size: 13px; border-radius: 16px; padding: 8px 18px; border: none; } QPushButton:hover { background-color: #38bdf8; }")
        self.hot_list.clear()
        loading_item = QListWidgetItem(f"🔍 Đang tìm kiếm phim: '{keyword}'...")
        loading_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter); loading_item.setFlags(Qt.ItemFlag.NoItemFlags) 
        self.hot_list.addItem(loading_item)
        self.loading_bar.show()

        if hasattr(self, 'search_thread') and self.search_thread:
            try: self.search_thread.results_signal.disconnect()
            except: pass
        if hasattr(self, 'hot_thread') and self.hot_thread:
            try: self.hot_thread.item_loaded_signal.disconnect()
            except: pass
            try: self.hot_thread.finished_signal.disconnect()
            except: pass

        self._cached_history_ids = {str(h.get('series_id', '')) for h in self._load_history()}

        self.search_thread = SearchMoviesThread(keyword, self.auth_token)
        self._keep_thread_alive(self.search_thread)
        self.search_thread.results_signal.connect(self._on_search_results)
        self.search_thread.error_signal.connect(self._on_search_error)
        self.search_thread.start()

    def _on_search_results(self, results):
        self.loading_bar.hide() 
        self.hot_list.clear()

        # Khách chưa VIP (test): chỉ hiển thị phim đã có trong kho (DB/R2), lọc bỏ phim nguồn web
        is_test = not self._is_vip()
        if is_test and results:
            results = [m for m in results if m.get("is_local")]

        if not results:
            if is_test:
                msg = "🔒 Tính năng này chưa được mở khóa.\nVui lòng liên hệ Admin để được hỗ trợ."
            else:
                msg = "❌ Không tìm thấy bộ phim nào phù hợp."
            empty_item = QListWidgetItem(msg)
            empty_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter); empty_item.setFlags(Qt.ItemFlag.NoItemFlags) 
            self.hot_list.addItem(empty_item); return

        self._search_missing_covers = []   
        for m in results:
            item = QListWidgetItem()
            title = m.get("title", "Không rõ tên")
            eps = m.get("total_episodes", 0)
            series_id = str(m.get("series_id", ""))
            downloaded_tag = ""
            if series_id in getattr(self, '_cached_history_ids', set()):
                downloaded_tag = "\n[💾 Đã tải]"
            
            item.setText(f"{title}\n({eps} Tập){downloaded_tag}")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setSizeHint(self.hot_list.gridSize())  # đồng nhất ô -> lưới đều
            item.setData(Qt.ItemDataRole.UserRole, f"https://hongguoduanju.com/detail?series_id={series_id}") 
            self.hot_list.addItem(item)
            row = self.hot_list.count() - 1

            co_bia = False
            if series_id:
                try:
                    cpath = os.path.join(self._get_covers_dir(), f"{series_id}.img")
                    if os.path.exists(cpath):
                        with open(cpath, 'rb') as f: img = f.read()
                        pm = QPixmap()
                        if pm.loadFromData(img) and not pm.isNull():
                            pm = pm.scaled(160, 220, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                            item.setIcon(QIcon(pm)); co_bia = True
                except Exception: pass
            if not co_bia:
                cover_url = m.get("cover_url") or ""
                if series_id:
                        self._search_missing_covers.append((row, series_id, cover_url))

        if self._search_missing_covers:
            try:
                if getattr(self, 'search_cover_thread', None) and self.search_cover_thread.isRunning():
                    return
                self.search_cover_thread = HistoryCoverThread(self._search_missing_covers, self._get_covers_dir(), self.auth_token)
                self.search_cover_thread.cover_ready.connect(self._on_search_cover_ready)
                self._keep_thread_alive(self.search_cover_thread)
                self.search_cover_thread.start()
            except Exception: pass

    def _on_search_cover_ready(self, row, content):
        try:
            item = self.hot_list.item(row)
            if not item: return
            pm = QPixmap()
            if pm.loadFromData(content) and not pm.isNull():
                pm = pm.scaled(160, 220, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                item.setIcon(QIcon(pm))
        except Exception: pass

    def _on_search_error(self, error_msg):
        self.loading_bar.hide() 
        self.hot_list.clear()
        empty_item = QListWidgetItem(f"❌ Lỗi tìm kiếm: {error_msg}")
        empty_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter); empty_item.setFlags(Qt.ItemFlag.NoItemFlags) 
        self.hot_list.addItem(empty_item)

    def _on_scan_result(self, data):
        return self._on_scan_result_for_tab(self.table, data)

    def _on_scan_result_for_tab(self, target_table, data):
        """Nhận kết quả đúng tab đã phát lệnh quét, không ghi đè tab khác."""
        if target_table not in getattr(self, '_tab_data', {}):
            self._scan_item_finished()
            return

        # Hai link chia sẻ khác nhau vẫn có thể trỏ về cùng một bộ. Sau khi đã
        # có series_id thật, giữ tab xuất hiện trước và bỏ tab trùng vừa quét.
        result_series_id = str(data.get("series_id", "")).strip()
        duplicate_table = None
        if result_series_id:
            for table, tab_data in self._tab_data.items():
                if (table is not target_table
                        and str(tab_data.get("series_id", "")).strip() == result_series_id):
                    duplicate_table = table
                    break
        if duplicate_table is not None:
            self._scan_duplicate_count = getattr(self, '_scan_duplicate_count', 0) + 1
            duplicate_title = self._tab_data.get(duplicate_table, {}).get("title") or result_series_id
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.show()
                self.txt_stt_log.append(f"⏭ Bỏ qua bộ trùng: {duplicate_title}")
            target_index = self.series_tabs.indexOf(target_table)
            if target_index >= 0 and self.series_tabs.count() > 1:
                del self._tab_data[target_table]
                self.series_tabs.removeTab(target_index)
            existing_index = self.series_tabs.indexOf(duplicate_table)
            if existing_index >= 0:
                self.series_tabs.setCurrentIndex(existing_index)
            self._scan_item_finished()
            return

        target_index = self.series_tabs.indexOf(target_table)
        if target_index >= 0 and self.table is not target_table:
            self.series_tabs.setCurrentIndex(target_index)

        if not getattr(self, '_scan_queue_running', False):
            self.btn_scan.setEnabled(True)
            self.btn_scan.setText("🔍 Tìm / Quét Phim")
        
        status = data.get("status")
        # Khong nhan hay luu job_id, du response cu co gui lai gia tri nay.
        self.current_job_id = ""
        self.current_series_id = str(data.get("series_id", "")) 
        self.current_title = data.get("title", "Không rõ tên")
        self.current_cover_url = data.get("cover_url", "")
        self.current_intro = _hg_summary(data)
        self.current_original_title = data.get("original_title", "")
        self.current_summary_source = data.get("summary_source", "")
        self.current_cover_bytes = None
        self.current_cover_pixmap = None
        self.current_total_eps = data.get("total_episodes", 0)
        total_eps = data.get("total_episodes", 0)
        self.current_episodes = data.get("episodes", [])

        # Đặt tên tab hiện tại theo tên phim + lưu state vào tab đó
        try:
            if hasattr(self, 'series_tabs') and hasattr(self, 'table'):
                idx = self.series_tabs.indexOf(self.table)
                if idx >= 0:
                    short = (self.current_title or "Phim")[:14]
                    self.series_tabs.setTabText(idx, short)
                self._save_current_tab_state()
        except Exception:
            pass
        
        self.current_cover_pixmap = None
        self.current_cover_bytes = None
        self.current_total_eps = total_eps
        if self.current_cover_url:
            try:
                _cu = 'https:' + self.current_cover_url if self.current_cover_url.startswith('//') else self.current_cover_url
                resp = requests.get(_cu, timeout=8, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://hongguoduanju.com/"})
                if resp.status_code == 200:
                    self.current_cover_bytes = resp.content
                    pix = QPixmap()
                    if pix.loadFromData(resp.content) and not pix.isNull():
                        self.current_cover_pixmap = pix.scaled(40, 50, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            except: pass
        
        self._save_current_tab_state()

        if hasattr(self, 'lbl_downloaded_badge'):
            if str(self.current_series_id) in getattr(self, '_cached_history_ids', set()): self.lbl_downloaded_badge.show()
            else: self.lbl_downloaded_badge.hide()

        try:
            self._save_to_history(self.current_series_id, self.current_title, self.current_cover_url,
                                       total_eps=total_eps or len(self.current_episodes),
                                       cover_bytes=self.current_cover_bytes)
        except Exception: pass

        # Phim CHƯA LÊN SÓNG: hongguo trả 0 tập (hoặc không có tập nào tải được).
        # Báo rõ thay vì hiện bảng trống "Quét thành công (0 tập)".
        _real_eps = total_eps or len(self.current_episodes)
        if _real_eps <= 0:
            QMessageBox.information(
                self, "Phim chưa lên sóng",
                f"🎬 \"{self.current_title}\" hiện CHƯA có tập nào để tải.\n\n"
                "Phim có thể chưa lên sóng, hoặc nguồn chưa cập nhật. "
                "Bạn đã lưu phim này thì cứ để đó, khi phim ra tập sẽ tải được.\n\n"
                "💡 Mẹo: bấm 💾 Lưu ở mục Sắp Ra Mắt để không bỏ lỡ phim hay!")
            self.lbl_status.setText("⏳ Phim chưa có tập để tải — thử lại sau nhé.")
            self.btn_download.setEnabled(False)
            # quay về danh sách grid thay vì bảng trống
            try:
                self.content_stack.setCurrentWidget(self.page_grid)
            except Exception:
                pass
            if getattr(self, '_scan_queue_running', False):
                self._scan_item_finished()
            return

        if status == "cache_hit":
            self.lbl_status.setText(f"✅ Tìm thấy phim! ({total_eps} tập) — Chọn tập và bấm Tải ngay.")
            self.btn_download.setEnabled(True)
        else:
            self.lbl_status.setText(f"✅ Quét thành công (Tổng: {total_eps} tập). Bạn có thể chọn tập và tải ngay!")
            self.btn_download.setEnabled(True)

        self._render_table(total_eps, self.current_episodes)

        # Hongguo direct mode: khong co job queue va khong khoi dong monitor.
        self.monitor_thread = None
        self._tab_data[target_table]["monitor_thread"] = None

        if getattr(self, '_scan_queue_running', False):
            self._scan_item_finished()

    def _on_monitor_update(self, data):
        return self._on_monitor_update_for_tab(self.table, data)

    def _on_monitor_update_for_tab(self, target_table, data):
        if target_table not in getattr(self, '_tab_data', {}):
            return
        status = data.get("status")
        total_eps = data.get("total_episodes", target_table.rowCount())
        if total_eps == 0 and target_table.rowCount() > 0:
            total_eps = target_table.rowCount()

        episodes = data.get("episodes", [])
        tab_state = self._tab_data[target_table]
        tab_state["episodes"] = episodes
        tab_state["total_eps"] = total_eps
        if self.table is target_table:
            self.current_episodes = episodes
            self.current_total_eps = total_eps
        self._render_table(total_eps, episodes, table=target_table, state=tab_state)

    def _render_table(self, total_eps, episodes, table=None, state=None):
        table = table or self.table
        state = state or self._tab_data.get(table, {})
        checked_eps = set()
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item and item.checkState() == Qt.CheckState.Checked: checked_eps.add(row)

        if table.rowCount() != total_eps: table.setRowCount(total_eps)
        readonly_flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        series_id = state.get("series_id", getattr(self, 'current_series_id', ''))
        title = state.get("title", getattr(self, 'current_title', ''))
        cover_pixmap = state.get("cover_pixmap", getattr(self, 'current_cover_pixmap', None))
        movie_folder = _hg_movie_folder(self.save_folder, series_id, title)
            
        local_video_files = []
        for i in range(total_eps):
            ep_num = i + 1
            ep_data = next((e for e in episodes if e.get("episode_number") == ep_num), None)
            
            file_name = _hg_episode_filename(movie_folder, title, ep_num)
            
            ep_item = QTableWidgetItem(f" Tập {ep_num}")
            ep_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            ep_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            if i in checked_eps: ep_item.setCheckState(Qt.CheckState.Checked)
            else: ep_item.setCheckState(Qt.CheckState.Unchecked)
            table.setItem(i, 0, ep_item)
            table.setRowHeight(i, 55)
            
            thumb_item = QTableWidgetItem()
            thumb_item.setFlags(readonly_flags)
            if cover_pixmap: thumb_item.setIcon(QIcon(cover_pixmap))
            table.setItem(i, 1, thumb_item)
            
            file_item = QTableWidgetItem(file_name)
            file_item.setFlags(readonly_flags); file_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter); table.setItem(i, 2, file_item)

            safe_name = re.sub(r'[\\/*?:"<>|]', "", file_name)
            local_path = os.path.join(movie_folder, safe_name)
            
            if os.path.exists(local_path) and os.path.getsize(local_path) > 1024:
                local_video_files.append(local_path)
                link_item = QTableWidgetItem("💾 Đã có trên máy")
                link_item.setForeground(QColor("#c084fc"))
                _f = link_item.font(); _f.setBold(True); link_item.setFont(_f)
            elif ep_data and ep_data.get("drive_link"):
                link_item = QTableWidgetItem("☁️ Sẵn sàng tải")
                link_item.setForeground(QColor("#10b981"))
            else:
                link_item = QTableWidgetItem("☁️ Sẵn sàng tải")
                link_item.setForeground(QColor("#10b981"))
                
            link_item.setFlags(readonly_flags); link_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter); table.setItem(i, 3, link_item)

        state["local_video_files"] = sorted(local_video_files, key=_natural_episode_sort_key)
        if table is getattr(self, 'table', None):
            self.downloaded_file_paths = list(state["local_video_files"])
            self._files_for_stt = list(state["local_video_files"])
            if hasattr(self, 'btn_stt_now'):
                self.btn_stt_now.setEnabled(bool(local_video_files))

    def _toggle_select_all(self):
        def _on_disk(i):
            st = self.table.item(i, 3)
            return bool(st and "Đã có trên máy" in st.text())

        selectable = [i for i in range(self.table.rowCount()) if not _on_disk(i)]
        all_checked = bool(selectable) and all(
            (self.table.item(i, 0) is not None and self.table.item(i, 0).checkState() == Qt.CheckState.Checked)
            for i in selectable
        )
        new_state = Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked
        skipped = 0
        for i in range(self.table.rowCount()):
            item = self.table.item(i, 0)
            if not item: continue
            if new_state == Qt.CheckState.Checked and _on_disk(i):
                item.setCheckState(Qt.CheckState.Unchecked)
                skipped += 1
            else:
                item.setCheckState(new_state)
        if new_state == Qt.CheckState.Checked and skipped:
            self.lbl_status.setText(f"☑ Đã chọn {len(selectable)} tập cần tải (bỏ qua {skipped} tập đã có trên máy).")

    def _toggle_pause_download(self):
        mgr = getattr(self, 'download_manager', None)
        if not mgr:
            return
        if mgr.is_paused():
            mgr.resume()
            self.btn_pause.setText("⏸ Tạm dừng")
            self.btn_pause.setStyleSheet("QPushButton { padding: 14px 24px; background-color: #f59e0b; color: white; border-radius: 8px; font-weight: bold; font-size: 15px; margin-top: 10px; border: none; } QPushButton:hover { background-color: #d97706; }")
            self.lbl_status.setText("▶️ Đã tiếp tục tải...")
        else:
            mgr.pause()
            self.btn_pause.setText("▶ Tiếp tục")
            self.btn_pause.setStyleSheet("QPushButton { padding: 14px 24px; background-color: #22c55e; color: white; border-radius: 8px; font-weight: bold; font-size: 15px; margin-top: 10px; border: none; } QPushButton:hover { background-color: #16a34a; }")
            self.lbl_status.setText("⏸ Đã tạm dừng — các tập đang tải sẽ chạy nốt, tập còn lại chờ tiếp tục.")

    def _download_selected(self):
        selected_eps_nums = []
        for i in range(self.table.rowCount()):
            item = self.table.item(i, 0)
            if item and item.checkState() == Qt.CheckState.Checked:
                selected_eps_nums.append(i + 1)

        if not selected_eps_nums:
            QMessageBox.warning(self, "Lỗi", "Vui lòng chọn (tích) ít nhất 1 tập để tải!")
            return
            
        if getattr(self, 'current_quota', 20) <= 0:
            QMessageBox.warning(self, "Hết lượt tải", "Bạn đã dùng hết 20 lượt tải miễn phí hôm nay!\nHãy chờ qua 0h đêm để hồi lượt, hoặc dùng chức năng 'Mua Trọn Bộ'.")
            return

        if (not getattr(self, '_batch_running', False)
                and self.current_series_id in getattr(self, '_cached_history_ids', set())):
            reply = QMessageBox.question(self, "Cảnh báo tải trùng", "Bộ phim này bạn ĐÃ TẢI VỀ máy trước đó rồi!\nBạn có chắc chắn muốn TẢI LẠI và BỊ TRỪ 1 LƯỢT không?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply == QMessageBox.StandardButton.No: return

        # KHÔNG trừ lượt ở đây nữa. Trước kia trừ ngay lúc bấm nút -> nếu server
        # trả "Lỗi API"/lỗi lấy link thì khách MẤT LƯỢT mà không nhận được link nào.
        # Giờ chỉ đánh dấu "phiên này chưa trừ", và chỉ trừ đúng 1 lần khi có ÍT
        # NHẤT 1 tập trả về link thật (xem _on_stream_link_ready).
        self._quota_charged_this_session = False

        # KHÓA bảng của bộ ĐANG TẢI: từ đây mọi cập nhật trạng thái tải ghi vào
        # đúng bảng này (self._active_dl_table), KHÔNG theo tab đang xem. Nhờ vậy
        # người dùng chuyển tab xem bộ khác trong lúc tải cũng không bị loạn.
        self._active_dl_table = self.table
        self._active_dl_series_id = self.current_series_id
        self._active_dl_title = self.current_title
        self._active_dl_job_id = ""

        if getattr(self, 'monitor_thread', None):
            self.monitor_thread.stop()
            self.monitor_thread = None

        self.btn_download.setEnabled(False)
        self.btn_download.setText("⏳ Đang khởi chạy tải...")
        self.btn_pause.setText("⏸ Tạm dừng")
        self.btn_pause.setEnabled(True)
        self.btn_pause.show()
        self.lbl_status.setText("⏳ Đang xử lý...")

        final_save_path = self._movie_folder()
        os.makedirs(final_save_path, exist_ok=True)
        self._start_movie_assets(final_save_path)

        self._save_to_history(self.current_series_id, self.current_title, self.current_cover_url,
                              total_eps=len(self.current_episodes) or getattr(self, 'current_total_eps', 0),
                              cover_bytes=getattr(self, 'current_cover_bytes', None),
                              downloaded=True)

        num_eps = len(selected_eps_nums)
        self._active_dl_selected_eps = {int(x) for x in selected_eps_nums}
        self._link_received_eps = set()
        self._dl_finished = 0
        # Pipeline STT: tập nào tải hoàn chỉnh thì đưa vào hàng đợi tách sub
        # ngay, không phải chờ cả bộ tải xong. Chỉ chạy 1 job STT tại một thời
        # điểm để tránh tranh băng thông/CPU với các luồng tải video.
        # Luôn tách ngay trong lúc tải, kể cả đang chạy Tải hàng loạt. Trước đây
        # nhánh background vô tình tắt cờ này nên phải chờ đủ cả bộ mới thấy SRT.
        self._stt_background_series_mode = False
        # Tập nào tải xong thì tách sub tập đó ngay (tối đa 10 luồng). Chỉ khi
        # tải + STT cả bộ xong mới chuẩn hóa video theo chuẩn số đông.
        self._stt_after_presync = bool(
            hasattr(self, 'chk_auto_stt') and self.chk_auto_stt.isChecked()
        )
        # Chốt lựa chọn tại đầu phiên để người dùng đổi checkbox trong lúc tải
        # không làm pipeline của bộ đang chạy đổi hướng giữa chừng.
        self._normalize_after_download = bool(
            hasattr(self, 'chk_normalize_after_download')
            and self.chk_normalize_after_download.isChecked()
        )
        self._stt_during_download = self._stt_after_presync
        self._presync_complete = False
        self._pending_presync_after_stt = False
        self._stt_pipeline_queue = []
        self._stt_pipeline_seen = set()
        self._stt_pipeline_active = 0
        self._stt_pipeline_downloads_done = False
        self._stt_pipeline_ok = 0
        self._stt_pipeline_failed = 0
        self._stt_pipeline_finalized = False
        self.total_progress.setMaximum(num_eps); self.total_progress.setValue(0); self.total_progress.show()

        self.downloaded_file_paths = []
        self._active_dl_expected_files = {}
        for ep_num in selected_eps_nums:
            fname = _hg_episode_filename(final_save_path, self._active_dl_title, ep_num)
            expected_path = os.path.join(final_save_path, fname)
            self.downloaded_file_paths.append(expected_path)
            self._active_dl_expected_files[int(ep_num)] = expected_path

        try: max_threads = int(self.threads_combo.currentText())
        except Exception: max_threads = 3

        self.server_retries = {} 

        self.download_manager = DriveDownloadManager(
            [], 
            final_save_path, 
            self.auth_token, 
            parent=self, 
            max_concurrent=max_threads, 
            expected_total=num_eps,
            external_retry=True
        )
        self.download_manager.progress_signal.connect(self._on_download_progress)
        self.download_manager.done_signal.connect(self._on_episode_downloaded)
        self.download_manager.error_signal.connect(self._on_download_error)
        self.download_manager.dead_link_signal.connect(self._on_dead_link)
        self.download_manager.all_done_signal.connect(self._on_all_downloads_done)
        
        self._refresh_balance()
        
        payload = {
            "username": self.username,
            # Server bắt buộc số tập trong request. Dùng chính danh sách người
            # dùng vừa chọn để không lệch với payload khi chỉ tải một phần bộ.
            "num_episodes": len(selected_eps_nums),
            "series_id": self.current_series_id,
            "episodes": selected_eps_nums,
            "job_id": ""
        }
        
        self.stream_thread = StreamDownloadThread(payload, self.auth_token)
        self._keep_thread_alive(self.stream_thread)
        self.stream_thread.link_ready_signal.connect(self._on_stream_link_ready)
        self.stream_thread.error_signal.connect(self._on_pay_error)
        self.stream_thread.all_done_signal.connect(self._on_stream_links_finished)
        self.stream_thread.start()

    def _on_stream_link_ready(self, data):
        ep_num = data.get("episode_number")
        url = data.get("url")
        if ep_num:
            self._link_received_eps.add(int(ep_num))
        
        if ep_num and url:
            # Chỉ trừ lượt khi THỰC SỰ có link tải về (tập đầu tiên hợp lệ). Trừ
            # đúng 1 lần cho cả phiên tải, dù bộ có nhiều tập. Nếu server lỗi và
            # không tập nào ra link, cờ này vẫn False -> khách không bị trừ oan.
            if not getattr(self, '_quota_charged_this_session', False):
                self._quota_charged_this_session = True
                self.quota_used_signal.emit()

            ep_item_data = {
                "episode_number": ep_num,
                "file_name": self._active_episode_filename(ep_num),
                "drive_link": url,
                "aes_key": data.get("aes_key", ""),
                "source": data.get("source", ""),
                "series_id": self._active_dl_series_id,
                "job_id": self._active_dl_job_id
            }
            self.download_manager.add_and_run_episode(ep_item_data)
            
            if self.btn_download.text() == "⏳ Đang khởi chạy tải...":
                self.btn_download.setText("⏳ Đang lưu về máy...")
                self.lbl_status.setText("⏳ Đang tải và bẻ khóa các tập phim về máy...")
                
        elif ep_num and data.get("status") == "error":
            self._retry_failed_episode(int(ep_num), data.get("message", "Không lấy được link tải"))
            self._refresh_balance()

    def _on_stream_links_finished(self):
        """Retry cả trường hợp server kết thúc luồng nhưng bỏ sót một tập."""
        selected = getattr(self, '_active_dl_selected_eps', set())
        received = getattr(self, '_link_received_eps', set())
        for ep_num in sorted(selected - received):
            self._retry_failed_episode(ep_num, "Máy chủ chưa trả link cho tập này")

    def _on_dead_link(self, ep_num):
        self._retry_failed_episode(ep_num, "Link tải lỗi hoặc đã hết hạn")

    def _active_episode_filename(self, ep_num):
        """Giữ nguyên tên file đã chốt đầu phiên, kể cả khi retry file cũ."""
        path = getattr(self, '_active_dl_expected_files', {}).get(int(ep_num))
        if path:
            return os.path.basename(path)
        return _hg_episode_filename(
            self.download_manager.save_folder, self._active_dl_title, ep_num)

    def _retry_failed_episode(self, ep_num, error_msg="Tải thất bại"):
        """Xin link mới rồi tải lại mọi lỗi tải/link, tối đa 3 lần mỗi tập."""
        ep_num = int(ep_num)
        retry_count = self.server_retries.get(ep_num, 0)
        max_link_retries = 3
        if retry_count >= max_link_retries:
            self._mark_episode_failed(ep_num,
                f"{error_msg} (đã thử lại {max_link_retries} lần)")
            self.download_manager.mark_failed(ep_num)
            return

        self.server_retries[ep_num] = retry_count + 1
        row = ep_num - 1
        if row < self._dl_table().rowCount():
            status_item = QTableWidgetItem(
                f"🔄 Lấy link mới lần {self.server_retries[ep_num]}/{max_link_retries}...")
            status_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            status_item.setForeground(QColor("#f59e0b"))
            status_item.setToolTip(str(error_msg))
            self._dl_table().setItem(row, 3, status_item)

        thread = RetryDeadLinkThread(
            self.username, self._active_dl_job_id, self._active_dl_series_id,
            ep_num, self.auth_token)
        self._keep_thread_alive(thread)
        thread.new_link_signal.connect(
            lambda data, requested_ep=ep_num: self._on_new_link_received(data, requested_ep))
        thread.start()

    def _on_new_link_received(self, data, requested_ep=None):
        ep_num = data.get("episode_number") or requested_ep
        if data.get("status") == "success":
            ep_item_data = {
                "episode_number": ep_num,
                "file_name": self._active_episode_filename(ep_num),
                "drive_link": data["url"],
                "aes_key": data.get("aes_key", ""),
                "source": data.get("source", "momigo_raw"),
                "series_id": self._active_dl_series_id,
                "job_id": self._active_dl_job_id
            }
            self.download_manager.add_and_run_episode(ep_item_data)
        else:
            self._retry_failed_episode(ep_num, data.get("message", "Không lấy được link mới"))

    def _hide_pause_btn(self):
        if hasattr(self, 'btn_pause'):
            self.btn_pause.setEnabled(False)
            self.btn_pause.hide()
            self.btn_pause.setText("⏸ Tạm dừng")

    def _on_pay_error(self, error_msg):
        self.btn_download.setEnabled(True)
        self.btn_download.setText("📥 Tải đã chọn")
        self._hide_pause_btn()
        self.lbl_status.setText("Trạng thái: Lỗi lấy link.")
        QMessageBox.critical(self, "Lỗi Xử Lý", error_msg)

    def _open_movie_folder(self):
        folder = self._movie_folder()
        if not os.path.isdir(folder): folder = self.save_folder
        try: os.startfile(folder)
        except Exception as e: QMessageBox.warning(self, "Lỗi", f"Không mở được thư mục: {e}")

    def _detect_image_ext(self, content_type, content):
        """Xác định đúng đuôi file ảnh dựa vào Content-Type thật + magic bytes,
        KHÔNG đoán mò theo URL (URL có thể không có đuôi rõ ràng hoặc sai)."""
        ct = (content_type or '').lower()
        if 'png' in ct: return '.png'
        if 'webp' in ct: return '.webp'
        if 'gif' in ct: return '.gif'
        if 'jpeg' in ct or 'jpg' in ct: return '.jpg'
        if content[:8] == b'\x89PNG\r\n\x1a\n': return '.png'
        if content[:4] == b'RIFF' and content[8:12] == b'WEBP': return '.webp'
        if content[:6] in (b'GIF87a', b'GIF89a'): return '.gif'
        if content[:3] == b'\xff\xd8\xff': return '.jpg'
        return '.jpg'  # fallback cuối cùng

    def _looks_like_video(self, content_type, content):
        """Một số web phim (VD hongguoduanju) dùng 'bìa động' dạng video ngắn
        thay vì ảnh tĩnh cho series_cover. Phát hiện qua Content-Type thật
        hoặc magic bytes container video (mp4/mov/webm), không tin đuôi URL."""
        ct = (content_type or '').lower()
        if ct.startswith('video/'):
            return True
        if len(content) > 12:
            if content[4:8] == b'ftyp':            # MP4 / MOV container
                return True
            if content[:4] == b'\x1a\x45\xdf\xa3':   # WebM / Matroska
                return True
        return False

    def _movie_folder(self):
        return _hg_movie_folder(self.save_folder,
                                getattr(self, 'current_series_id', ''),
                                getattr(self, 'current_title', ''))

    def _start_movie_assets(self, folder, data=None, save_cover=None, save_summary=True):
        if data is None:
            data = {
                'series_id': self.current_series_id,
                'title': self.current_title,
                'cover_url': getattr(self, 'current_cover_url', ''),
                'cover_bytes': getattr(self, 'current_cover_bytes', None),
                'intro': getattr(self, 'current_intro', ''),
                'original_title': getattr(self, 'current_original_title', ''),
                'summary_source': getattr(self, 'current_summary_source', ''),
            }
        if save_cover is None:
            save_cover = self.chk_auto_cover.isChecked()
        worker = MovieAssetsThread(folder, data, save_cover, save_summary, self._get_covers_dir())
        worker.message.connect(self._on_movie_asset_message)
        self._keep_thread_alive(worker)
        worker.start()

    def _on_movie_asset_message(self, message):
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.show()
            self.txt_stt_log.append(message)

    def _save_cover_image(self, silent=False):
        self._start_movie_assets(self._movie_folder(), save_cover=True, save_summary=False)

    def _bump_total_progress(self):
        if not hasattr(self, 'total_progress'): return
        self._dl_finished = getattr(self, '_dl_finished', 0) + 1
        self.total_progress.setValue(min(self._dl_finished, self.total_progress.maximum()))

    def _load_dub_voices(self):
        voices = []
        try:
            vpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Voice.json")
            with open(vpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            for v in data:
                if v.get("lan") == "vi" or v.get("lang") == "vi-VN":
                    name = v.get("display_name") or v.get("voice_type")
                    vt = v.get("voice_type")
                    if vt:
                        voices.append(f"{name} [{vt}]")
        except Exception:
            pass
        if not voices:
            voices = [
                "Cô Gái Hoạt Ngôn [BV074_streaming]",
                "Giọng Bé [BV074_streaming_dsp]",
                "Nhỏ Ngọt Ngào [BV421_vivn_streaming]",
                "Thanh Niên Tự Tin [BV075_streaming]",
            ]
        self.cmb_dub_voice.addItems(voices)
        # Đã bỏ giọng Edge TTS (🌐) theo yêu cầu — chỉ giữ giọng CapCut.
        for i in range(self.cmb_dub_voice.count()):
            if "BV074_streaming]" in self.cmb_dub_voice.itemText(i):
                self.cmb_dub_voice.setCurrentIndex(i); break

    def _on_dub_voice_changed(self, sel_text):
        """Ô 'Luồng' áp dụng cho CẢ Edge TTS lẫn CapCut - trước đây CapCut bị
        khóa cứng 4 luồng, nhưng đã bỏ khóa vì thực tế chạy nhiều luồng hơn
        vẫn ổn (dựa trên tool CapCut TTS/STT gốc). Chỉ đổi tooltip gợi ý mức
        an toàn khác nhau tùy loại giọng, không còn khóa/làm mờ ô nữa."""
        if not hasattr(self, 'spn_tts_workers'):
            return
        is_edge = sel_text.startswith("🌐 ")
        self.spn_tts_workers.setEnabled(True)
        if is_edge:
            self.spn_tts_workers.setToolTip(
                "Số luồng Edge TTS chạy song song (miễn phí, có thể để cao 20-50)."
            )
        else:
            self.spn_tts_workers.setToolTip(
                "Số luồng CapCut chạy song song (API riêng, có giới hạn theo\n"
                "tài khoản/thiết bị). Nếu thấy CHẬM HƠN khi tăng luồng, thử\n"
                "giảm về 1-2 - một số tài khoản CapCut bị nghẽn phía server\n"
                "khi gửi nhiều request đồng thời, chạy tuần tự lại nhanh hơn."
            )

    def _refresh_balance(self):
        if hasattr(self, 'refresh_stats_signal'): 
            self.refresh_stats_signal.emit()

    def _on_download_progress(self, ep_num, percent, speed_mb):
        row = ep_num - 1
        if row < self._dl_table().rowCount():
            if percent == -1:
                status_item = QTableWidgetItem(f"⏳ Đang xử lý...")
                status_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                status_item.setForeground(QColor("#f59e0b"))
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            elif percent == -2:
                status_item = QTableWidgetItem(f"🔄 Thử lại lần {int(speed_mb)}...")
                status_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                status_item.setForeground(QColor("#f43f5e"))
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            elif percent == 99 and speed_mb == 0.0:
                status_item = QTableWidgetItem(f"⏳ Đang xử lý...")
                status_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                status_item.setForeground(QColor("#a855f7"))
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            else:
                status_item = QTableWidgetItem(f"⬇️ {percent}% ({speed_mb:.1f} MB/s)")
                status_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                status_item.setForeground(QColor("#38bdf8"))
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            
            self._dl_table().setItem(row, 3, status_item)

    def _on_episode_downloaded(self, ep_num, file_path):
        row = ep_num - 1

        # Kiểm tra audio ngay sau khi tải xong
        info = probe_stream(file_path, get_ffprobe_path())
        if not info["has_audio"]:
            # Mất tiếng — hiển thị cảnh báo đỏ trên bảng
            if row < self._dl_table().rowCount():
                warn_item = QTableWidgetItem("⚠️ MẤT TIẾNG")
                warn_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                warn_item.setForeground(QColor("#f97316"))
                warn_item.setToolTip("Tập này tải về bị mất tiếng. Thử tải lại tập này.")
                _f = warn_item.font(); _f.setBold(True); warn_item.setFont(_f)
                self._dl_table().setItem(row, 3, warn_item)
            self._bump_total_progress()
            return

        if row < self._dl_table().rowCount():
            done_item = QTableWidgetItem("✔ ĐÃ XONG")
            done_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable); done_item.setForeground(QColor("#22d3ee")); done_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            _f = done_item.font(); _f.setBold(True); done_item.setFont(_f)
            self._dl_table().setItem(row, 3, done_item)
        self._bump_total_progress()
        if hasattr(self, 'btn_stt_now'):
            self.btn_stt_now.setEnabled(True)
        if getattr(self, '_stt_during_download', False):
            self._enqueue_stt_during_download(file_path)

    def _on_download_error(self, ep_num, error_msg):
        # Lỗi tải/giải mã cũng có thể do link CDN đã hết hạn. Xin link mới và
        # tải lại thay vì kết luận thất bại ngay ở worker đầu tiên.
        self._retry_failed_episode(ep_num, error_msg)

    def _mark_episode_failed(self, ep_num, error_msg):
        row = ep_num - 1
        if row < self._dl_table().rowCount():
            short_msg = error_msg[:25] + "..." if len(error_msg) > 25 else error_msg
            err_item = QTableWidgetItem(f"❌ {short_msg}")
            err_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable); err_item.setForeground(QColor("#ef4444")); err_item.setToolTip(str(error_msg)); err_item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter)
            self._dl_table().setItem(row, 3, err_item)
        self._bump_total_progress()

    def _on_all_downloads_done(self, total_downloaded):
        self._refresh_balance()
        self._hide_pause_btn()

        expected_files = getattr(self, '_active_dl_expected_files', {})
        valid_files = []
        missing_eps = []
        for ep_num, path in sorted(expected_files.items()):
            try:
                valid = (os.path.isfile(path) and os.path.getsize(path) > 1024
                         and SingleDriveDownloadThread._looks_like_mp4(path))
            except Exception:
                valid = False
            if valid:
                valid_files.append(path)
            else:
                missing_eps.append(ep_num)

        # Nguồn sự thật là file MP4 thực tế, không phải số worker đã kết thúc.
        total_downloaded = len(valid_files)
        self.downloaded_file_paths = valid_files
        expected_total = len(expected_files)

        if missing_eps or total_downloaded != expected_total:
            self.btn_download.setEnabled(True)
            self.btn_download.setText("📥 Tải lại tập lỗi")
            missing_text = ", ".join(str(x) for x in missing_eps)
            message = (f"Chỉ tải đủ {total_downloaded}/{expected_total} tập.\n"
                       f"Thiếu hoặc file hỏng: Tập {missing_text}.\n\n"
                       "Các tập lỗi vẫn được giữ dấu chọn để bạn bấm tải lại.")
            self.lbl_status.setText(
                f"⚠️ Tải thiếu {expected_total - total_downloaded} tập: {missing_text}")
            table = self._dl_table()
            for ep_num in missing_eps:
                row = ep_num - 1
                if row < table.rowCount():
                    item = table.item(row, 0)
                    if item:
                        item.setCheckState(Qt.CheckState.Checked)
            if getattr(self, '_batch_running', False) and hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.append(
                    f"⚠️ {self._active_dl_title}: {message.splitlines()[0]} Tập lỗi: {missing_text}")
            elif not getattr(self, '_batch_running', False):
                QMessageBox.warning(self, "Tải chưa đủ", message)

            # Nếu pipeline sub đã chạy trong lúc tải, phải chờ nó kết thúc rồi
            # mới chuyển bộ; nếu chuyển ngay callback STT cũ sẽ đụng state bộ mới.
            if getattr(self, '_stt_background_series_mode', False) and valid_files:
                self._enqueue_background_series_stt(
                    list(valid_files), self._active_dl_title,
                    self.cmb_stt_src.currentText(), self.cmb_stt_out.currentText())
                self._batch_tab_finished()
            elif getattr(self, '_stt_during_download', False) and valid_files:
                self._files_for_stt = list(valid_files)
                self._stt_files = list(valid_files)
                for fp in valid_files:
                    self._enqueue_stt_during_download(fp)
                self._stt_pipeline_downloads_done = True
                self._maybe_finish_stt_pipeline()
            elif getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            return

        auto_stt = hasattr(self, 'chk_auto_stt') and self.chk_auto_stt.isChecked()

        # Với STT tự động: tập nào tải xong đã được tách ngay (tối đa 10 luồng).
        # Chờ toàn bộ STT kết thúc rồi mới chuẩn hóa để FFmpeg không ghi đè file
        # trong lúc bộ nhận dạng giọng nói đang đọc.
        if auto_stt and valid_files and not getattr(self, '_presync_complete', False):
            self._files_for_stt = list(valid_files)
            self._stt_files = list(valid_files)
            for fp in valid_files:
                self._enqueue_stt_during_download(fp)
            self._pending_presync_after_stt = bool(
                getattr(self, '_normalize_after_download', True))
            self._stt_pipeline_downloads_done = True
            self.lbl_status.setText(
                f"✅ Đã tải {total_downloaded} tập · đang chờ tối đa {MAX_PARALLEL_STT} luồng tách sub...")
            self._maybe_finish_stt_pipeline()
            return

        # Không tách sub tự động: chỉ chuẩn hóa khi người dùng có tích lựa chọn.
        if (valid_files and getattr(self, '_normalize_after_download', True)
                and not getattr(self, '_presync_complete', False)):
            self.btn_download.setEnabled(False)
            self.btn_download.setText("⚙️ Đang chuẩn hóa cả bộ...")
            self.lbl_status.setText(
                f"🔎 Đã tải đủ {len(valid_files)} tập · đang đọc chuẩn chung trước render...")
            self.presync_thread = HonggouNormalizeSeriesThread(list(valid_files))
            self.presync_thread.progress_msg.connect(lambda msg: self.lbl_status.setText(msg))

            def _presync_done():
                self._presync_complete = True
                try:
                    self._tab_data.get(self._active_dl_table, {})["presync_done"] = True
                except Exception:
                    pass
                self._stt_during_download = bool(getattr(self, '_stt_after_presync', False))
                self._on_all_downloads_done(len(valid_files))

            def _presync_error(message):
                self.btn_download.setEnabled(True)
                self.btn_download.setText("📥 Tải đã chọn")
                self.lbl_status.setText("❌ Chuẩn hóa cả bộ thất bại — chưa chuyển sang render.")
                if hasattr(self, 'txt_stt_log'):
                    self.txt_stt_log.append(f"❌ {message}")
                QMessageBox.critical(self, "Lỗi chuẩn hóa trước render", message)
                if getattr(self, '_batch_running', False):
                    self._batch_tab_finished()

            self.presync_thread.finished_signal.connect(_presync_done)
            self.presync_thread.error_signal.connect(_presync_error)
            self._keep_thread_alive(self.presync_thread)
            self.presync_thread.start()
            return

        mode = self.merge_mode_combo.currentIndex()
        files_to_merge = valid_files
        auto_stt = hasattr(self, 'chk_auto_stt') and self.chk_auto_stt.isChecked()

        # Nếu tick "Tách nhạc nền" -> xử lý theo 2 trường hợp:
        # 1) CÓ tick "Lồng tiếng": tách NGẦM ngay, lưu cache, DubThread dùng
        #    lại sau (tiết kiệm thời gian chờ Demucs lúc lồng tiếng thật).
        # 2) KHÔNG tick "Lồng tiếng": không có DubThread nào chạy để dùng
        #    cache -> tự XUẤT LUÔN video riêng chỉ có giọng gốc, không nhạc
        #    nền (giống hệt nút "🎵 Tách nhạc nền ngay" thủ công, nhưng chạy
        #    tự động, và chạy song song nhiều video theo ô "Tách song song").
        if hasattr(self, 'chk_remove_bgm') and self.chk_remove_bgm.isChecked() and files_to_merge:
            use_gpu_pre = self.chk_use_gpu.isChecked() if hasattr(self, 'chk_use_gpu') else False
            will_dub = hasattr(self, 'chk_auto_dub') and self.chk_auto_dub.isChecked()

            if will_dub:
                self._bgm_precompute_thread = BgmPrecomputeThread(list(files_to_merge), use_gpu=use_gpu_pre)
                if hasattr(self, 'txt_stt_log'):
                    self._bgm_precompute_thread.progress_signal.connect(
                        lambda m: self.txt_stt_log.append(m.strip())
                    )
                self._keep_thread_alive(self._bgm_precompute_thread)
                self._bgm_precompute_thread.start()
            else:
                del_orig_bgm = self.chk_bgm_del_original.isChecked() if hasattr(self, 'chk_bgm_del_original') else False
                self._bgm_standalone_thread = BgmStandaloneThread(
                    list(files_to_merge), use_gpu=use_gpu_pre, del_original=del_orig_bgm
                )
                if hasattr(self, 'txt_stt_log'):
                    self.txt_stt_log.show()
                    self.txt_stt_log.append(f"🎵 Không lồng tiếng -> tự xuất {len(files_to_merge)} video không nhạc nền...")
                    self._bgm_standalone_thread.progress_signal.connect(
                        lambda m: self.txt_stt_log.append(m.strip())
                    )
                self._keep_thread_alive(self._bgm_standalone_thread)
                self._bgm_standalone_thread.start()

        if auto_stt and files_to_merge:
            self.btn_download.setEnabled(True)
            self.btn_download.setText("📥 Tải đã chọn")
            if hasattr(self, 'lbl_downloaded_badge'): self.lbl_downloaded_badge.show()
            if getattr(self, '_stt_background_series_mode', False):
                self._enqueue_background_series_stt(
                    list(files_to_merge), self._active_dl_title,
                    self.cmb_stt_src.currentText(), self.cmb_stt_out.currentText())
                self.lbl_status.setText(
                    f"✅ Đã tải {total_downloaded} tập · đã đưa bộ vào hàng tách sub nền (tối đa {MAX_PARALLEL_STT} bộ).")
                self._batch_tab_finished()
                return
            self.lbl_status.setText(
                f"✅ Đã tải {total_downloaded} tập. Đang chờ tách sub còn lại...")
            self._files_for_stt = list(files_to_merge)
            self._stt_files = list(files_to_merge)
            # Bảo đảm mọi file hợp lệ đều có trong pipeline, kể cả trường hợp
            # signal tải-xong đến sát signal hoàn-tất.
            for fp in files_to_merge:
                self._enqueue_stt_during_download(fp)
            self._stt_pipeline_downloads_done = True
            self._maybe_finish_stt_pipeline()
            return

        if mode == 0 or len(files_to_merge) <= 1:
            self.btn_download.setEnabled(True)
            self.btn_download.setText("📥 Tải đã chọn")
            self.lbl_status.setText(f"✅ Hoàn tất! Đã lưu {total_downloaded} tập phim lẻ.")
            if hasattr(self, 'lbl_downloaded_badge'): self.lbl_downloaded_badge.show()
            if getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            else:
                QMessageBox.information(self, "Thành công", f"Đã lưu thành công {total_downloaded} tập phim về máy bạn!")
            return

        self._do_merge(mode, files_to_merge)

    def _do_merge(self, mode, files_to_merge, after_dub=False):
        merge_tasks = []
        safe_title = re.sub(r'[\\/*?:"<>|]', "", self.current_title)

        # Thread dịch/lồng tiếng có thể hoàn thành không theo thứ tự. Luôn sort
        # theo số tập tự nhiên để Tap_100 không chen trước Tap_11.
        files_to_merge = sorted(
            [f for f in (files_to_merge or []) if os.path.exists(f)],
            key=_natural_episode_sort_key)

        if mode == 1:
            merge_tasks.append({
                "output_name": f"{safe_title} - Trọn Bộ.mp4",
                "files": files_to_merge
            })
        elif mode == 2:
            chunk_size = self.chunk_spinbox.value()
            for i in range(0, len(files_to_merge), chunk_size):
                chunk = files_to_merge[i:i + chunk_size]
                part_num = (i // chunk_size) + 1
                if chunk:
                    # Phần cuối chỉ 1 tập vẫn đi qua cùng MergeThread để MP4 và
                    # SRT được tạo theo một timeline, không chỉ rename mỗi video.
                    merge_tasks.append({
                        "output_name": f"{safe_title} - Phần {part_num}.mp4",
                        "files": chunk
                    })

        merge_tasks = [t for t in merge_tasks if len(t["files"]) >= 1]

        if not merge_tasks:
            self.btn_download.setEnabled(True)
            self.btn_download.setText("📥 Tải đã chọn")
            self.lbl_status.setText("✅ Đã lưu và xử lý xong!")
            return

        # QUAN TRỌNG: suy ra thư mục ghép từ VỊ TRÍ THẬT của file cần ghép,
        # KHÔNG lấy theo self.current_series_id (series đang mở trên UI). Vì
        # dịch/lồng tiếng chạy lâu; nếu giữa chừng bạn quét/mở phim khác thì
        # current_series_id đã đổi -> ghép nhầm sang thư mục phim mới (chưa
        # tồn tại -> lỗi "No such file: merge_list_0.txt", hoặc ghép sai chỗ).
        movie_folder = None
        try:
            _first_files = merge_tasks[0].get("files") or []
            if _first_files:
                movie_folder = os.path.dirname(os.path.abspath(_first_files[0]))
        except Exception:
            movie_folder = None
        if not movie_folder or not os.path.isdir(movie_folder):
            # Dự phòng: quay về cách cũ nếu không suy ra được từ file.
            movie_folder = self._movie_folder()

        # LƯU Ý: gộp SRT được dời xuống _on_merge_finished (chạy SAU khi
        # MergeThread xong) vì nó cần bảng <out>.durations.json — độ dài THẬT
        # của từng tập sau chuẩn hóa. Gộp sub trước lúc đó sẽ tính offset theo
        # file gốc -> lệch dồn khi có tập bị re-encode đổi fps.
        self._last_merge_tasks = merge_tasks
        self._last_merge_folder = movie_folder
        self._last_merge_after_dub = after_dub

        self.btn_download.setText("⚙️ Đang gộp file...")

        self.merge_thread = HonggouMergeThread(movie_folder, merge_tasks)
        self.merge_thread.progress_msg.connect(lambda msg: self.lbl_status.setText(msg))
        self.merge_thread.error_signal.connect(self._on_merge_error)
        self.merge_thread.finished_signal.connect(self._on_merge_finished)
        self._keep_thread_alive(self.merge_thread)
        self.merge_thread.start()

    def _merge_srt_files(self, merge_tasks, movie_folder, after_dub=False):
        import re as _re

        def _srt_to_ms(t):
            h, m, s, ms = map(int, _re.split(r'[:,]', t.strip()))
            return h*3600000 + m*60000 + s*1000 + ms

        def _ms_to_srt_ts(ms):
            ms = max(0, int(ms))
            h, ms = divmod(ms, 3600000)
            m, ms = divmod(ms, 60000)
            s, ms = divmod(ms, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        def _parse_srt_blocks(path):
            try:
                with open(path, encoding='utf-8', errors='ignore') as f:
                    raw = f.read()
            except Exception:
                return []
            blocks = []
            for block in _re.split(r'\n\s*\n', raw.strip()):
                lines = block.strip().splitlines()
                if len(lines) < 3:
                    continue
                try:
                    time_line = lines[1]
                    m = _re.match(
                        r'(\d+:\d+:\d+[,\.]\d+)\s*-->\s*(\d+:\d+:\d+[,\.]\d+)', time_line)
                    if not m:
                        continue
                    start_ms = _srt_to_ms(m.group(1))
                    end_ms   = _srt_to_ms(m.group(2))
                    text = '\n'.join(lines[2:]).strip()
                    if text:
                        blocks.append((start_ms, end_ms, text))
                except Exception:
                    continue
            return blocks

        def _get_video_duration_ms(video_path):
            import subprocess as _sp
            ffmpeg = get_ffmpeg_path()
            si = None
            if os.name == 'nt':
                si = _sp.STARTUPINFO()
                si.dwFlags |= _sp.STARTF_USESHOWWINDOW

            # Ứng viên ffprobe: cạnh ffmpeg (.exe / không đuôi), rồi trên PATH.
            probes = []
            if ffmpeg:
                d = os.path.dirname(ffmpeg)
                probes += [os.path.join(d, 'ffprobe.exe'), os.path.join(d, 'ffprobe')]
            probes += ['ffprobe.exe', 'ffprobe']  # dựa vào PATH

            for ffprobe in probes:
                # Bỏ qua path tuyệt đối không tồn tại (nhưng vẫn thử tên trần
                # vì nó có thể nằm trên PATH).
                if os.path.isabs(ffprobe) and not os.path.exists(ffprobe):
                    continue
                try:
                    # Đọc ĐỘ DÀI LUỒNG VIDEO (stream=duration của v:0), KHÔNG
                    # phải format=duration của container. Khi ghép concat, mỗi
                    # tập chiếm đúng độ dài video stream; format=duration hay dài
                    # hơn (audio priming/audio dài hơn video) -> canh sub theo nó
                    # sẽ dồn lệch, sub tới muộn dần về cuối.
                    r = _sp.run(
                        [ffprobe, '-v', 'error', '-select_streams', 'v:0',
                         '-show_entries', 'stream=duration',
                         '-of', 'default=noprint_wrappers=1:nokey=1', video_path],
                        stdout=_sp.PIPE, stderr=_sp.PIPE, startupinfo=si)
                    txt = r.stdout.decode(errors='ignore').strip()
                    if txt and txt.upper() != 'N/A':
                        return int(round(float(txt) * 1000))
                    # Một số container không ghi stream duration -> quay lại
                    # format=duration cho tập này (hiếm; chấp nhận sai số nhỏ).
                    r2 = _sp.run(
                        [ffprobe, '-v', 'error', '-show_entries', 'format=duration',
                         '-of', 'default=noprint_wrappers=1:nokey=1', video_path],
                        stdout=_sp.PIPE, stderr=_sp.PIPE, startupinfo=si)
                    txt2 = r2.stdout.decode(errors='ignore').strip()
                    if txt2 and txt2.upper() != 'N/A':
                        return int(round(float(txt2) * 1000))
                except Exception:
                    continue

            # Fallback cuối: đọc duration từ chính ffmpeg (không cần ffprobe).
            if ffmpeg:
                try:
                    r = _sp.run([ffmpeg, '-i', video_path],
                                stdout=_sp.PIPE, stderr=_sp.PIPE, startupinfo=si)
                    err = r.stderr.decode(errors='ignore')
                    m = _re.search(r'Duration:\s*(\d+):(\d+):(\d+)\.(\d+)', err)
                    if m:
                        h, mn, s, cs = m.groups()
                        return ((int(h)*3600 + int(mn)*60 + int(s)) * 1000
                                + int(cs.ljust(3, '0')[:3]))
                except Exception:
                    pass
            return None

        for task in merge_tasks:
            video_files = task["files"]
            out_name_noext = os.path.splitext(task["output_name"])[0]

            # Bảng độ dài THẬT của từng tập do MergeThread ghi (đo trên .ts đã
            # chuẩn hóa — cái thực sự đi vào concat). Dùng bảng này thì offset
            # sub khớp tuyệt đối, không lệch dồn dù tập bị re-encode đổi fps.
            dur_table = {}
            try:
                dur_json = os.path.join(movie_folder, out_name_noext + ".durations.json")
                if os.path.exists(dur_json):
                    with open(dur_json, encoding='utf-8') as _df:
                        dur_table = json.load(_df)
            except Exception:
                dur_table = {}

            for suffix, srt_suffix in [("_vi.srt", "_vi.srt"), (".srt", ".srt")]:
                # QUAN TRỌNG: phải đi theo ĐÚNG thứ tự video_files (chính là thứ
                # tự concat của ffmpeg). Với mỗi tập, đo duration THẬT của video
                # rồi cộng offset = tổng duration các tập TRƯỚC nó. Không dùng
                # end-time của câu sub cuối để suy offset (bỏ mất khoảng lặng
                # cuối tập -> lệch dồn càng về sau càng nặng).
                per_ep = []  # (offset_ms_của_tập_này, srt_path)
                offset_ms = 0
                any_srt = False
                missing_dur = False
                for vf in video_files:
                    base = os.path.splitext(vf)[0]
                    # Khi ghép SAU LỒNG TIẾNG, video là *_dubbed.mp4 nhưng file
                    # sub đặt theo tên GỐC (Tap_01_vi.srt, không phải
                    # Tap_01_dubbed_vi.srt). Bỏ hậu tố _dubbed để tìm đúng sub.
                    sub_base = base[:-len("_dubbed")] if base.endswith("_dubbed") else base
                    srt_path = sub_base + suffix

                    # Offset của tập = tổng ĐỘ DÀI VIDEO STREAM các tập trước.
                    # PHẢI dùng độ dài video stream, KHÔNG dùng format=duration
                    # của container: khi concat, mỗi tập chiếm đúng độ dài luồng
                    # video, trong khi format=duration hay dài hơn (audio priming
                    # / audio dài hơn video) -> nếu cộng theo container, offset dư
                    # ra mỗi tập, dồn qua trăm tập thành sub tới muộn dần.
                    # Ưu tiên MASTER TIMELINE do MergeThread ghi. Chính các
                    # duration này cũng đã được ghi vào ffconcat, nên video và SRT
                    # dùng đúng cùng một mốc. Không có bảng mới probe riêng v:0.
                    dur = dur_table.get(os.path.basename(vf))
                    if not dur:
                        dur = _get_video_duration_ms(vf)

                    per_ep.append((offset_ms, srt_path if os.path.exists(srt_path) else None))
                    if os.path.exists(srt_path):
                        any_srt = True

                    if dur:
                        offset_ms += int(dur)
                    else:
                        # Không đoán duration bằng câu sub cuối + 1 giây. Khoảng
                        # lặng cuối mỗi tập khác nhau -> sai sẽ cộng dồn rất nặng.
                        missing_dur = True
                        break

                if not any_srt:
                    continue

                if missing_dur:
                    if hasattr(self, 'txt_stt_log'):
                        self.txt_stt_log.append(
                            f"❌ Không gộp sub {out_name_noext}{suffix}: thiếu VIDEO duration "
                            "của ít nhất 1 tập. Hãy đặt ffprobe.exe cạnh ffmpeg.exe rồi gộp lại."
                        )
                    continue

                combined_blocks = []
                for ep_offset, sp in per_ep:
                    if not sp:
                        continue
                    for (s, e, t) in _parse_srt_blocks(sp):
                        combined_blocks.append((s + ep_offset, e + ep_offset, t))

                if not combined_blocks:
                    continue

                # Sort theo mốc bắt đầu cho chắc (phòng sub trong 1 tập lệch thứ tự)
                combined_blocks.sort(key=lambda b: (b[0], b[1]))

                out_srt = os.path.join(movie_folder, out_name_noext + suffix)
                try:
                    os.makedirs(movie_folder, exist_ok=True)
                    blocks_out = []
                    for idx, (s, e, t) in enumerate(combined_blocks, 1):
                        blocks_out.append(f"{idx}\n{_ms_to_srt_ts(s)} --> {_ms_to_srt_ts(e)}\n{t}")
                    # Mỗi block cách nhau đúng 1 dòng trắng + có newline kết thúc
                    # (SRT chuẩn — tránh dính block / mất block cuối trên player kén).
                    with open(out_srt, 'w', encoding='utf-8') as f:
                        f.write('\n\n'.join(blocks_out) + '\n')
                    if hasattr(self, 'txt_stt_log'):
                        self.txt_stt_log.append(f"📝 Đã gộp sub: {os.path.basename(out_srt)} ({len(combined_blocks)} dòng)")
                except Exception as ex:
                    if hasattr(self, 'txt_stt_log'):
                        self.txt_stt_log.append(f"⚠️ Gộp sub lỗi: {ex}")

        # Dọn bảng độ dài tạm sau khi đã dùng xong (chạy kể cả khi không bật
        # 'xóa file gốc', tránh để lại .durations.json rác trong thư mục phim).
        for task in merge_tasks:
            try:
                _dj = os.path.join(movie_folder,
                                   os.path.splitext(task["output_name"])[0] + ".durations.json")
                if os.path.exists(_dj):
                    os.remove(_dj)
            except Exception:
                pass

    def _on_merge_error(self, err_msg):
        self.btn_download.setEnabled(True)
        self.btn_download.setText("📥 Tải đã chọn")
        self.lbl_status.setText("❌ Gộp file thất bại.")
        QMessageBox.critical(self, "Lỗi gộp file", err_msg)

    def _on_merge_finished(self):
        self.btn_download.setEnabled(True)
        self.btn_download.setText("📥 Tải đã chọn")

        # Gộp SRT SAU khi ghép video xong: lúc này <out>.durations.json đã tồn
        # tại nên offset sub tính theo độ dài THẬT của từng tập -> khớp 100%.
        try:
            _tasks = getattr(self, '_last_merge_tasks', None)
            _folder = getattr(self, '_last_merge_folder', None)
            _ad = getattr(self, '_last_merge_after_dub', False)
            if _tasks and _folder:
                self._merge_srt_files(_tasks, _folder, after_dub=_ad)
        except Exception as _srt_e:
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.append(f"⚠️ Gộp sub lỗi: {_srt_e}")

        n_cleaned = self._cleanup_after_merge()

        self.lbl_status.setText("🎉 Hoàn tất! Đã lồng tiếng và ghép file xong.")
        if hasattr(self, 'lbl_downloaded_badge'): self.lbl_downloaded_badge.show()
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.append("🎉 XONG TOÀN BỘ: tách sub → dịch → lồng tiếng → ghép file!")
            if n_cleaned:
                self.txt_stt_log.append(f"🗑 Đã dọn {n_cleaned} file rác, chỉ giữ lại .srt + .mp4 hoàn chỉnh.")
        if getattr(self, '_batch_running', False):
            self._batch_tab_finished()

    def _cleanup_after_merge(self):
        """Dọn sạch mọi file lẻ từng tập (video gốc, *_dubbed.mp4, .srt, _vi.srt,
        .txt) SAU KHI đã ghép thành công thành 1 file trọn bộ - chỉ chạy nếu
        checkbox 'Xóa file gốc' đang bật. Chỉ xóa nguồn của những task mà file
        gộp đầu ra THẬT SỰ đã được tạo ra (an toàn, không mất dữ liệu nếu 1 task
        trong nhiều task bị lỗi giữa chừng)."""
        if not (hasattr(self, 'chk_del_original') and self.chk_del_original.isChecked()):
            return 0
        tasks = getattr(self, '_last_merge_tasks', None)
        folder = getattr(self, '_last_merge_folder', None)
        if not tasks or not folder:
            return 0

        removed = 0
        for task in tasks:
            out_path = os.path.join(folder, task["output_name"])
            if not os.path.exists(out_path):
                # File gộp đầu ra chưa có -> task này lỗi/chưa xong, KHÔNG đụng
                # tới file nguồn của nó để tránh mất dữ liệu.
                continue
            # Dọn bảng độ dài tạm (.durations.json) của task này.
            try:
                _dj = os.path.join(folder, os.path.splitext(task["output_name"])[0] + ".durations.json")
                if os.path.exists(_dj):
                    os.remove(_dj)
            except Exception:
                pass
            for vf in task["files"]:
                base = os.path.splitext(vf)[0]
                # Nếu là file *_dubbed.mp4 (trường hợp ghép sau khi lồng tiếng),
                # bỏ hậu tố "_dubbed" để tìm đúng *_vi.srt / video gốc đi kèm
                # (đặt tên theo video GỐC, không theo tên file _dubbed).
                if base.endswith("_dubbed"):
                    base = base[:-len("_dubbed")]
                # Xóa đủ mọi file liên quan tới tập này: video gốc, *_dubbed.mp4
                # (nếu vf khác base+.mp4), sub gốc, sub dịch, .txt - dọn dẹp độc
                # lập, không phụ thuộc bước xóa trước đó (nếu có) đã chạy hay chưa.
                targets = {vf, base + ".mp4", base + ".srt", base + "_vi.srt", base + ".txt"}
                for f in targets:
                    try:
                        if os.path.exists(f):
                            os.remove(f)
                            removed += 1
                    except Exception:
                        pass

        self._last_merge_tasks = None
        self._last_merge_folder = None
        return removed

    # ─────────────────────────────────────────────────────────────────
    #  STT / TÁCH SUB
    # ─────────────────────────────────────────────────────────────────
    def _is_background_series_stt_mode(self):
        """Cho phép nhiều bộ chạy nền khi chuỗi chỉ cần tách sub, không có bước
        dịch/lồng/gộp phụ thuộc kết quả của bộ hiện tại."""
        return bool(
            getattr(self, '_batch_running', False)
            and hasattr(self, 'chk_auto_stt') and self.chk_auto_stt.isChecked()
            and not (hasattr(self, 'chk_do_translate') and self.chk_do_translate.isChecked())
            and not (hasattr(self, 'chk_auto_dub') and self.chk_auto_dub.isChecked())
            and self._get_merge_mode() == 0
        )

    def _enqueue_background_series_stt(self, files, title, src, out):
        files = [os.path.abspath(f) for f in files if os.path.isfile(f)]
        if not files:
            return
        self._bg_stt_series_queue.append({
            "files": files, "title": title or "Phim",
            "src": src or "zh-CN", "out": out or "vi-VN"
        })
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.show()
            self.txt_stt_log.append(
                f"📚 Xếp bộ '{title}' vào hàng tách sub nền ({len(files)} tập).")
        self._pump_background_series_stt()

    def _pump_background_series_stt(self):
        active = self._bg_stt_series_active
        queue = self._bg_stt_series_queue
        while len(active) < MAX_PARALLEL_STT and queue:
            job = queue.pop(0)
            # Mỗi bộ dùng 1 worker để tổng số request STT không vượt giới hạn.
            thread = SttBatchThread(
                job["files"], src_lang=job["src"], out_lang=job["out"],
                use_trans=(job["src"] != job["out"]), stt_workers=1)
            job["thread"] = thread
            active.append(job)
            thread.progress_signal.connect(
                lambda msg, name=job["title"]: self._on_background_stt_progress(name, msg))
            thread.finished_signal.connect(
                lambda ok, failed, j=job: self._on_background_series_stt_finished(j, ok, failed))
            self._keep_thread_alive(thread)
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.append(
                    f"🚀 Tách sub nền [{len(active)}/{MAX_PARALLEL_STT} bộ]: {job['title']}")
            thread.start()

    def _on_background_stt_progress(self, title, message):
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.append(f"[{title}] {message}")

    def _on_background_series_stt_finished(self, job, ok, failed):
        if job in self._bg_stt_series_active:
            self._bg_stt_series_active.remove(job)
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.append(
                f"✅ Xong sub bộ '{job['title']}': {ok} thành công, {failed} lỗi.")
        self._pump_background_series_stt()
        if (getattr(self, '_batch_waiting_bg_stt', False)
                and not self._bg_stt_series_active and not self._bg_stt_series_queue):
            QTimer.singleShot(0, self._batch_run_next_tab)

    def _enqueue_stt_during_download(self, file_path):
        """Đưa file ĐÃ tải xong vào pipeline STT; không bao giờ đọc file .part."""
        if not getattr(self, '_stt_during_download', False):
            return
        try:
            file_path = os.path.abspath(file_path)
            if (file_path in self._stt_pipeline_seen or not os.path.isfile(file_path)
                    or os.path.getsize(file_path) <= 1024):
                return
        except Exception:
            return

        self._stt_pipeline_seen.add(file_path)
        srt_path = os.path.splitext(file_path)[0] + ".srt"
        if os.path.isfile(srt_path) and os.path.getsize(srt_path) > 0:
            self._stt_pipeline_ok += 1
            self._maybe_finish_stt_pipeline()
            return

        self._stt_pipeline_queue.append(file_path)
        if hasattr(self, 'txt_stt_log'):
            self.txt_stt_log.show()
            self.txt_stt_log.append(
                f"📥 Tải xong → xếp tách sub: {os.path.basename(file_path)}")
        self._start_next_stt_during_download()

    def _start_next_stt_during_download(self):
        queue = getattr(self, '_stt_pipeline_queue', [])
        active = int(getattr(self, '_stt_pipeline_active', 0) or 0)
        if not queue and active <= 0:
            self._maybe_finish_stt_pipeline()
            return

        # Mỗi thread chỉ xử lý một file đã đóng; giới hạn dùng chung ở trên
        # hoàn chỉnh nên không bao giờ đọc trúng video còn đang ghi.
        while queue and active < MAX_PARALLEL_STT:
            file_path = queue.pop(0)
            active += 1
            self._stt_pipeline_active = active
            src = self.cmb_stt_src.currentText() if hasattr(self, 'cmb_stt_src') else "zh-CN"
            out = self.cmb_stt_out.currentText() if hasattr(self, 'cmb_stt_out') else "vi-VN"
            thread = SttBatchThread([file_path], src_lang=src, out_lang=out,
                                    use_trans=(src != out), stt_workers=1)
            thread.progress_signal.connect(self._on_stt_progress)
            thread.finished_signal.connect(
                lambda ok, failed, fp=file_path: self._on_stt_pipeline_item_finished(
                    fp, ok, failed))
            self._keep_thread_alive(thread)
            thread.start()

    def _on_stt_pipeline_item_finished(self, file_path, ok, failed):
        self._stt_pipeline_ok += int(ok)
        self._stt_pipeline_failed += int(failed)
        self._stt_pipeline_active = max(
            0, int(getattr(self, '_stt_pipeline_active', 0) or 0) - 1)
        if hasattr(self, 'txt_stt_log'):
            result = "✅" if ok else "❌"
            self.txt_stt_log.append(
                f"{result} Pipeline sub: {os.path.basename(file_path)}")
        self._start_next_stt_during_download()

    def _maybe_finish_stt_pipeline(self):
        if not getattr(self, '_stt_pipeline_downloads_done', False):
            return
        if int(getattr(self, '_stt_pipeline_active', 0) or 0) > 0:
            return
        if getattr(self, '_stt_pipeline_queue', []):
            self._start_next_stt_during_download()
            return
        if getattr(self, '_stt_pipeline_finalized', False):
            return
        self._stt_pipeline_finalized = True
        ok = getattr(self, '_stt_pipeline_ok', 0)
        failed = getattr(self, '_stt_pipeline_failed', 0)
        QTimer.singleShot(0, lambda: self._on_stt_finished(ok, failed))

    def _run_dub_on_downloaded(self):
        files = getattr(self, '_files_for_stt', None) or getattr(self, 'downloaded_file_paths', [])
        files = [f for f in files if os.path.exists(f)]
        if not files:
            QMessageBox.warning(self, "Không có file", "Chưa có file video nào!"); return

        tasks = []
        for vf in files:
            base = os.path.splitext(vf)[0]
            vi_srt = base + "_vi.srt"
            srt_goc = base + ".srt"
            if os.path.exists(vi_srt):
                tasks.append({"video": vf, "srt": vi_srt})
            elif os.path.exists(srt_goc):
                self.txt_stt_log.append(f"⚠️ Chưa có bản dịch _vi.srt cho {os.path.basename(vf)} — dùng srt gốc.")
                tasks.append({"video": vf, "srt": srt_goc})
            else:
                self.txt_stt_log.append(f"⏭ Bỏ qua (chưa có SRT): {os.path.basename(vf)}")

        if not tasks:
            QMessageBox.warning(self, "Không có SRT", "Chưa tìm thấy file .srt nào cạnh file video!\nHãy tách sub trước."); return

        sel = self.cmb_dub_voice.currentText() if hasattr(self, 'cmb_dub_voice') else ""
        voice_type = "BV074_streaming"
        if "[" in sel and sel.endswith("]"):
            voice_type = sel[sel.rfind("[")+1:-1]
        rate = f"{self.spn_dub_rate.value():.1f}" if hasattr(self, 'spn_dub_rate') else "1.0"

        # Nếu là giọng Edge TTS (có prefix 🌐) -> tra ra pitch riêng của giọng
        # đó trong EDGE_TTS_VOICES để giọng nghe khác biệt nhau thật sự
        # (không phải chỉ đổi tên mà âm sắc giống hệt do thiếu pitch).
        pitch = "+0Hz"
        if sel.startswith("🌐 "):
            label = sel[2:sel.rfind("[")].strip()
            preset = EDGE_TTS_VOICES.get(label)
            if preset:
                pitch = preset[1]

        self.txt_stt_log.show()
        self.txt_stt_log.append(f"\n🎙 Bắt đầu lồng tiếng {len(tasks)} file | giọng: {voice_type} | rate: {rate}x")
        self.btn_dub_now.setEnabled(False); self.btn_dub_now.setText("⏳ Đang lồng tiếng...")
        self.lbl_status.setText(f"🎙 Đang lồng tiếng {len(tasks)} file...")

        mute_orig = self.chk_mute_original.isChecked() if hasattr(self, 'chk_mute_original') else True
        orig_vol = self.spn_orig_volume.value() if hasattr(self, 'spn_orig_volume') else 15
        remove_bgm = self.chk_remove_bgm.isChecked() if hasattr(self, 'chk_remove_bgm') else False
        use_gpu = self.chk_use_gpu.isChecked() if hasattr(self, 'chk_use_gpu') else False

        tts_workers = self.spn_tts_workers.value() if hasattr(self, 'spn_tts_workers') else 4
        self._dub_thread = DubThread(tasks, voice_type=voice_type, rate=rate, pitch=pitch, mute_original=mute_orig, orig_volume=orig_vol, remove_bgm=remove_bgm, use_gpu=use_gpu, tts_workers=tts_workers)
        self._dub_thread.progress_signal.connect(self._on_stt_progress)   
        self._dub_thread.finished_signal.connect(self._on_dub_finished)
        self._keep_thread_alive(self._dub_thread)
        self._dub_thread.start()

    def _on_dub_finished(self, ok, failed):
        self.btn_dub_now.setEnabled(True); self.btn_dub_now.setText("🎙 Lồng tiếng ngay")
        summary = f"✅ Lồng tiếng xong: {ok} thành công, {failed} lỗi. File output: *_dubbed.mp4"
        self.lbl_status.setText(summary); self.txt_stt_log.append("\n" + summary)
        if ok > 0 and not getattr(self, '_batch_running', False):
            QMessageBox.information(self, "Lồng tiếng hoàn tất",
                f"Đã lồng tiếng thành công {ok} video!\nFile đầu ra: *_dubbed.mp4 cạnh file gốc.")

    def _on_auto_stt_toggled(self, checked):
        """Nếu bộ đã có sẵn trên máy, tích tự động sẽ chạy ngay thay vì chờ tải."""
        if not checked:
            return
        files = getattr(self, '_files_for_stt', None) or getattr(self, 'downloaded_file_paths', [])
        if files:
            QTimer.singleShot(0, self._run_stt_with_presync)

    def _run_stt_with_presync(self):
        """Chuẩn hóa cả bộ hiện có trước rồi mới bắt đầu STT."""
        files = getattr(self, '_files_for_stt', None) or getattr(self, 'downloaded_file_paths', [])
        files = sorted([os.path.abspath(f) for f in files if os.path.isfile(f)],
                       key=_natural_episode_sort_key)
        if not files:
            QMessageBox.warning(self, "Không có file", "Chưa có file video nào để tách sub!")
            return
        state = self._tab_data.get(getattr(self, 'table', None), {})
        if state.get("presync_done"):
            self._files_for_stt = list(files)
            self._run_stt_on_downloaded()
            return
        # Bộ có sẵn trên máy cũng ưu tiên tách sub trước bằng 10 luồng; khi STT
        # kết thúc, _on_stt_finished mới khóa file và chuẩn hóa toàn bộ.
        self._files_for_stt = list(files)
        self._stt_files = list(files)
        self._pending_presync_after_stt = True
        self._run_stt_on_downloaded()

    def _run_stt_on_downloaded(self):
        files = getattr(self, '_files_for_stt', None) or getattr(self, 'downloaded_file_paths', [])
        files = [f for f in files if os.path.exists(f)]
        if not files:
            QMessageBox.warning(self, "Không có file", "Chưa có file video nào để tách sub!"); return

        src  = self.cmb_stt_src.currentText() if hasattr(self, 'cmb_stt_src') else "zh-CN"
        out  = self.cmb_stt_out.currentText() if hasattr(self, 'cmb_stt_out') else "vi-VN"
        use_trans = src != out

        self.txt_stt_log.clear(); self.txt_stt_log.show()
        self.btn_stt_now.setEnabled(False); self.btn_stt_now.setText("⏳ Đang tách sub...")
        self.lbl_status.setText(f"🔤 Đang tách sub {len(files)} file...")
        self._stt_files = list(files)   
        self._stt_out_lang = out

        self._stt_thread = SttBatchThread(
            files, src_lang=src, out_lang=out, use_trans=use_trans,
            stt_workers=MAX_PARALLEL_STT)
        self._stt_thread.progress_signal.connect(self._on_stt_progress)
        self._stt_thread.finished_signal.connect(self._on_stt_finished)
        self._keep_thread_alive(self._stt_thread)
        self._stt_thread.start()

    def _on_stt_progress(self, msg):
        self.txt_stt_log.append(msg)
        self.txt_stt_log.verticalScrollBar().setValue(self.txt_stt_log.verticalScrollBar().maximum())

    def _get_merge_mode(self):
        """Chế độ gộp cho luồng TỰ ĐỘNG (sau tách sub / sau lồng tiếng).
        Đọc thẳng dropdown 'Gộp...' như nút gộp thủ công — trước đây luồng auto
        đọc biến _merge_mode_after (không ai gán -> luôn 0 -> KHÔNG BAO GIỜ gộp).
        0 = không gộp · 1 = gộp tất cả thành 1 · 2 = gộp theo nhóm."""
        try:
            return self.merge_mode_combo.currentIndex()
        except Exception:
            return 0

    def _maybe_merge_after_stt(self, files):
        mode = self._get_merge_mode()
        files = [f for f in (files or []) if os.path.exists(f)]
        if mode == 0 or len(files) <= 1:
            # Không ghép -> đây là điểm KẾT THÚC chuỗi (chỉ tách sub, không lồng).
            # Nếu đang tải hàng loạt thì sang bộ kế tiếp.
            if getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            return
        self.txt_stt_log.append(f"🔗 Đang ghép {len(files)} tập theo chế độ đã chọn...")
        self._do_merge(mode, files)

    def _on_stt_finished(self, ok, failed):
        if getattr(self, '_pending_presync_after_stt', False):
            self._pending_presync_after_stt = False
            files = sorted(
                [f for f in (getattr(self, '_stt_files', []) or []) if os.path.isfile(f)],
                key=_natural_episode_sort_key)
            if not files:
                self.lbl_status.setText("❌ Không còn video để chuẩn hóa sau tách sub.")
                if getattr(self, '_batch_running', False):
                    self._batch_tab_finished()
                return

            self.btn_stt_now.setEnabled(False)
            self.btn_stt_now.setText("⚙️ Đang chuẩn hóa...")
            self.lbl_status.setText(
                f"✅ Tách sub đã kết thúc · đang chuẩn hóa chung {len(files)} tập...")
            self.presync_thread = HonggouNormalizeSeriesThread(files)
            self.presync_thread.progress_msg.connect(lambda msg: self.lbl_status.setText(msg))

            def _done_after_stt():
                self._presync_complete = True
                try:
                    self._tab_data.get(self._active_dl_table, {})["presync_done"] = True
                except Exception:
                    pass
                self.btn_stt_now.setText("🔤 Tách sub ngay")
                self._on_stt_finished(ok, failed)

            def _error_after_stt(message):
                self.btn_stt_now.setEnabled(True)
                self.btn_stt_now.setText("🔤 Tách sub ngay")
                self.lbl_status.setText("❌ Chuẩn hóa sau tách sub thất bại.")
                if hasattr(self, 'txt_stt_log'):
                    self.txt_stt_log.append(f"❌ {message}")
                QMessageBox.critical(self, "Lỗi chuẩn hóa cả bộ", message)
                if getattr(self, '_batch_running', False):
                    self._batch_tab_finished()

            self.presync_thread.finished_signal.connect(_done_after_stt)
            self.presync_thread.error_signal.connect(_error_after_stt)
            self._keep_thread_alive(self.presync_thread)
            self.presync_thread.start()
            return

        self.btn_stt_now.setEnabled(True); self.btn_stt_now.setText("🔤 Tách sub ngay")
        summary = f"✅ Tách sub xong: {ok} thành công, {failed} lỗi."
        self.lbl_status.setText(summary); self.txt_stt_log.append("\n" + summary)

        # Thông báo cấu hình đang chọn + việc kế tiếp, để biết vì sao gộp/không gộp.
        try:
            _tr = hasattr(self, 'chk_do_translate') and self.chk_do_translate.isChecked()
            _dub = hasattr(self, 'chk_auto_dub') and self.chk_auto_dub.isChecked()
            _mmode = self._get_merge_mode()
            _merge_txt = {0: "Không gộp", 1: "Gộp tất cả thành 1 file",
                          2: "Gộp theo nhóm"}.get(_mmode, "Không gộp")
            self.txt_stt_log.append(
                f"⚙️ Cấu hình: Dịch={'BẬT' if _tr else 'TẮT'} · "
                f"Lồng tiếng={'BẬT' if _dub else 'TẮT'} · Gộp='{_merge_txt}'")
            # Cảnh báo trường hợp hay nhầm: chọn gộp nhưng chuỗi sẽ dừng sớm
            if _mmode != 0:
                nxt = "dịch → " if _tr else ""
                nxt += "lồng tiếng → " if _dub else ""
                nxt += "gộp file"
                self.txt_stt_log.append(f"➡️ Bước kế tiếp: {nxt}")
            elif ok > 1:
                self.txt_stt_log.append(
                    "ℹ️ Chưa chọn chế độ gộp (dropdown 'Gộp...' đang để 'Không gộp') "
                    "— sẽ dừng ở đây, không ghép trọn bộ.")
        except Exception:
            pass

        if ok <= 0:
            self._files_for_stt = None
            if getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            return
        if hasattr(self, 'btn_dub_now'): self.btn_dub_now.setEnabled(True)
        if hasattr(self, 'btn_bgm_only'): self.btn_bgm_only.setEnabled(True)

        srt_files = []
        for vid in getattr(self, '_stt_files', []) or []:
            sp = os.path.splitext(vid)[0] + ".srt"
            if os.path.exists(sp):
                srt_files.append((vid, sp))

        do_translate = hasattr(self, 'chk_do_translate') and self.chk_do_translate.isChecked()
        stt_files_list = list(getattr(self, '_stt_files', []) or [])
        use_deepseek_engine = hasattr(self, 'cb_translate_engine') and self.cb_translate_engine.currentText().startswith("🚀")

        if not do_translate:
            if not getattr(self, '_batch_running', False):
                QMessageBox.information(self, "Tách sub hoàn tất",
                    f"Đã tách sub {ok} file!\n(Chỉ lưu sub tiếng gốc — chưa bật dịch tự động.)")
            self._maybe_merge_after_stt(stt_files_list)
        elif use_deepseek_engine and DeepSeekTranslateThread and srt_files:
            # Dùng DeepSeek: không cần đăng nhập Gemini/AUTH_FILE, chỉ cần API key
            # (việc kiểm tra thiếu key đã nằm trong _start_gemini_translate).
            self.txt_stt_log.append("\n🚀 Bắt đầu dịch bằng DeepSeek V4 Pro...")
            self._start_gemini_translate(srt_files)
        elif _GEMINI_AVAILABLE and GeminiTranslateThread and srt_files:
            if not os.path.exists(AUTH_FILE):
                QMessageBox.warning(self, "Chưa đăng nhập Gemini",
                    "Bạn cần bấm nút 'Đồng bộ Gemini' để đăng nhập trước khi dịch.")
                self._maybe_merge_after_stt(stt_files_list)
                self._files_for_stt = None
                return
            self.txt_stt_log.append("\n🌐 Bắt đầu dịch bằng Gemini...")
            self._start_gemini_translate(srt_files)
        else:
            if not getattr(self, '_batch_running', False):
                QMessageBox.information(self, "Tách sub hoàn tất",
                    f"Đã tách sub {ok} file!\n(Chưa cấu hình engine dịch nên không dịch.)")
            self._maybe_merge_after_stt(stt_files_list)
        self._files_for_stt = None

    def _on_translate_engine_changed(self, text):
        QSettings("BoomStudio", "ClientApp").setValue("trans_engine_main", text)
        self.txt_ds_key_main.setVisible(text.startswith("🚀"))

    def _start_gemini_translate(self, srt_files):
        use_deepseek = self.cb_translate_engine.currentText().startswith("🚀") if hasattr(self, 'cb_translate_engine') else False

        if use_deepseek:
            api_key = self.txt_ds_key_main.text().strip()
            if not api_key:
                self.txt_stt_log.append("❌ Chưa nhập DeepSeek API key! Vào ô cạnh combo Engine để dán key.")
                return
            if DeepSeekTranslateThread is None:
                self.txt_stt_log.append("❌ Không tìm thấy module DeepSeek (deepseek_translate.py). Hãy đặt file này cạnh app.")
                return

            queue = [{"video": v, "srt": s} for (v, s) in srt_files]
            self._gemini_vi_map = {}
            self._gemini_total = len(queue)
            self._gemini_done_count = 0
            self._dub_queue = []
            self._dub_running = False
            self._auto_dub_on = hasattr(self, 'chk_auto_dub') and self.chk_auto_dub.isChecked()

            _total_eps = getattr(self, 'current_total_eps', 0)
            _is_full_series = (_total_eps > 0 and len(queue) >= _total_eps)
            self._gtrans_thread = DeepSeekTranslateThread(queue, api_key=api_key, full_series_mode=_is_full_series)
            self._gtrans_thread.log.connect(lambda m: self.txt_stt_log.append(m.strip()))

            def _on_item_done(idx, video_path, vi_path):
                self._gemini_vi_map[video_path] = vi_path
                if self._auto_dub_on and os.path.exists(vi_path):
                    self.txt_stt_log.append(f"✅ Dịch xong {os.path.basename(video_path)} → xếp hàng lồng tiếng.")
                    self._dub_queue.append(video_path)
                    self._pump_dub_queue()

            def _on_item_failed(idx, msg):
                self.txt_stt_log.append(f"⚠️ Dịch lỗi 1 file: {msg}")

            self._gtrans_thread.item_done.connect(_on_item_done)
            self._gtrans_thread.item_failed.connect(_on_item_failed)
            self._gtrans_thread.all_done.connect(self._on_gemini_all_done)
            self._keep_thread_alive(self._gtrans_thread)
            self._gtrans_thread.start()
            return

        settings = QSettings("BoomStudio", "ClientApp")
        preset = settings.value("trans_preset", list(PROMPT_PRESETS.keys())[0] if PROMPT_PRESETS else "")
        _CUSTOM_KEY = "✏️ Tự nhập prompt"
        if preset == _CUSTOM_KEY:
            custom_text = settings.value("trans_custom_prompt", "").strip()
            if not custom_text:
                self.txt_stt_log.append("⚠️ Chưa nhập prompt tùy chỉnh! Vào 'Đồng bộ Gemini' → 'Tự nhập prompt' để điền.")
                return
            PROMPT_PRESETS[_CUSTOM_KEY] = custom_text
        queue = [{"video": v, "srt": s} for (v, s) in srt_files]
        self._gemini_vi_map = {}
        self._gemini_total = len(queue)
        self._gemini_done_count = 0
        self._dub_queue = []            
        self._dub_running = False      
        self._auto_dub_on = hasattr(self, 'chk_auto_dub') and self.chk_auto_dub.isChecked()

        _show_browser = hasattr(self, 'chk_show_browser') and self.chk_show_browser.isChecked()
        _trans_workers = self.spn_trans_workers.value() if hasattr(self, 'spn_trans_workers') else 2
        # An toàn: khi bật "hiện trình duyệt" mà chạy nhiều tập song song sẽ có
        # nhiều cửa sổ Chrome bật cùng lúc, rất rối -> ép về 1 tập để dễ xem.
        if _show_browser and _trans_workers > 1:
            _trans_workers = 1
            self.txt_stt_log.append("👁 Đang bật 'Hiện trình duyệt' → tạm chạy 1 tập/lượt cho dễ xem.")
        self._gtrans_thread = GeminiTranslateThread(queue, preset, "Auto (Mặc định)", 80,
                                                    translate_workers=_trans_workers, show_browser=_show_browser)
        self._gtrans_thread.log.connect(lambda m: self.txt_stt_log.append(m.strip()))
        def _on_item_done(idx, video_path, vi_path):
            self._gemini_vi_map[video_path] = vi_path
            if self._auto_dub_on and os.path.exists(vi_path):
                self.txt_stt_log.append(f"✅ Dịch xong {os.path.basename(video_path)} → xếp hàng lồng tiếng.")
                self._dub_queue.append(video_path)
                self._pump_dub_queue()
        def _on_item_failed(idx, msg):
            self.txt_stt_log.append(f"⚠️ Dịch lỗi 1 file: {msg}")
        self._gtrans_thread.item_done.connect(_on_item_done)
        self._gtrans_thread.item_failed.connect(_on_item_failed)
        self._gtrans_thread.all_done.connect(self._on_gemini_all_done)
        self._keep_thread_alive(self._gtrans_thread)
        self._gtrans_thread.start()

    def _pump_dub_queue(self):
        if self._dub_running or not self._dub_queue:
            return
        video_path = self._dub_queue.pop(0)
        vi_srt = os.path.splitext(video_path)[0] + "_vi.srt"
        if not os.path.exists(vi_srt):
            QTimer.singleShot(100, self._pump_dub_queue)
            return
        self._dub_running = True
        voice_type_sel = self.cmb_dub_voice.currentText()
        voice_type = voice_type_sel[voice_type_sel.rfind("[")+1:-1] if "[" in voice_type_sel else "BV074_streaming"
        rate = str(self.spn_dub_rate.value()) if hasattr(self, 'spn_dub_rate') else "1.0"
        # Tra pitch riêng nếu là giọng Edge TTS - đồng bộ với logic ở _run_dub_on_downloaded
        pitch = "+0Hz"
        if voice_type_sel.startswith("🌐 "):
            _label = voice_type_sel[2:voice_type_sel.rfind("[")].strip()
            _preset = EDGE_TTS_VOICES.get(_label)
            if _preset:
                pitch = _preset[1]
        mute_orig = self.chk_mute_original.isChecked() if hasattr(self, 'chk_mute_original') else True
        orig_vol = self.spn_orig_volume.value() if hasattr(self, 'spn_orig_volume') else 15
        remove_bgm = self.chk_remove_bgm.isChecked() if hasattr(self, 'chk_remove_bgm') else False
        use_gpu = self.chk_use_gpu.isChecked() if hasattr(self, 'chk_use_gpu') else False
        tts_workers = self.spn_tts_workers.value() if hasattr(self, 'spn_tts_workers') else 4
        self.txt_stt_log.append(f"🎙 Lồng tiếng: {os.path.basename(video_path)}...")

        self._roll_dub_thread = DubThread([{"video": video_path, "srt": vi_srt}],
                                          voice_type=voice_type, rate=rate, pitch=pitch, mute_original=mute_orig,
                                          orig_volume=orig_vol, remove_bgm=remove_bgm, use_gpu=use_gpu, tts_workers=tts_workers)
        self._roll_dub_thread.progress_signal.connect(lambda m: self.txt_stt_log.append(m.strip()))
        def _one_done(ok, failed):
            self._dub_running = False
            if self._get_merge_mode() == 0:
                self._cleanup_one_episode(video_path, vi_srt)
            if self._dub_queue:
                self._pump_dub_queue()  
            else:
                trans_done = not (hasattr(self, '_gtrans_thread') and self._gtrans_thread.isRunning())
                if trans_done:
                    self._merge_after_dub()
        self._roll_dub_thread.finished_signal.connect(_one_done)
        self._keep_thread_alive(self._roll_dub_thread)
        self._roll_dub_thread.start()

    # ── TÁCH NHẠC NỀN ĐỘC LẬP BẰNG SUBPROCESS AN TOÀN ───────────────────
    def _run_bgm_only(self):
        """Wrapper: kiểm tra Demucs đã cài chưa (lazy-install), quản lý trạng thái
        nút bấm, rồi mới gọi _run_bgm_only_core() thực hiện tách nhạc."""
        if _DEMUCS_MANAGER_OK:
            from demucs_manager import is_demucs_ready
            if not is_demucs_ready():
                def _after_install():
                    self._run_bgm_only()  # cài xong -> tự chạy lại
                ensure_demucs_installed_ui(self, _after_install)
                return

        self.btn_bgm_only.setEnabled(False)
        self.btn_bgm_only.setText("⏳ Đang tách nhạc nền...")
        self._run_bgm_only_core()

    def _run_bgm_only_core(self):
        """Tách nhạc nền độc lập cho các video đã tải."""
        files = getattr(self, '_files_for_stt', None) or getattr(self, 'downloaded_file_paths', [])
        files = [f for f in files if os.path.exists(f)]
        if not files:
            QMessageBox.warning(self, "Không có file", "Chưa có file video nào!"); return

        del_orig = self.chk_bgm_del_original.isChecked() if hasattr(self, 'chk_bgm_del_original') else False
        use_gpu = self.chk_use_gpu.isChecked() if hasattr(self, 'chk_use_gpu') else False
        
        self.txt_stt_log.show()
        self.txt_stt_log.append(f"\n🎵 Bắt đầu tách nhạc nền {len(files)} file...")

        import threading
        def _worker():
            ffmpeg = get_ffmpeg_path()
            if not ffmpeg:
                self.txt_stt_log.append("❌ Không tìm thấy ffmpeg!"); return

            # Setup môi trường xử lý
            import os, subprocess, sys, tempfile, shutil
            _demucs_py_env = _resolve_demucs_python()  # xác định trước để build env đúng, tránh xung đột DLL
            env = _clean_subprocess_env(_demucs_py_env)

            if use_gpu:
                env.pop("CUDA_VISIBLE_DEVICES", None) # Mở khóa GPU cho subprocess
                device = "cuda"
                gpu_label = "GPU"
            else:
                env["KMP_DUPLICATE_LIB_OK"] = "TRUE"  # Chống xung đột thư viện CPU
                _n_threads = str(max(1, int(os.cpu_count() * 0.3)))
                env["OMP_NUM_THREADS"] = _n_threads # Ép chạy 30% luồng cho an toàn
                env["MKL_NUM_THREADS"] = _n_threads
                env["NUMEXPR_NUM_THREADS"] = _n_threads
                env["OPENBLAS_NUM_THREADS"] = _n_threads
                device = "cpu"
                gpu_label = "CPU (30% Công suất - An toàn)"

            # Dùng mdx_extra (KHÔNG _q) vì bản _q cần gói "diffq" - gói này không có
            # wheel cho Python 3.11 Windows nên pip phải tự biên dịch, cần cài thêm
            # Visual Studio Build Tools trên máy khách. mdx_extra không cần diffq.
            model_name = "mdx_extra"
            ok = failed = 0
            
            for idx, video_path in enumerate(files):
                bname = os.path.basename(video_path)
                self.txt_stt_log.append(f"[{idx+1}/{len(files)}] 🎵 {bname} ({gpu_label})...")
                tmp = tempfile.mkdtemp(prefix="bgm_only_")
                try:
                    si = None
                    if sys.platform == "win32":
                        si = subprocess.STARTUPINFO()
                        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW

                    raw_wav = os.path.join(tmp, "orig.wav")
                    subprocess.run([ffmpeg, "-y", "-i", video_path, "-vn", "-acodec", "pcm_s16le", raw_wav],
                                   startupinfo=si, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                    demucs_out = os.path.join(tmp, "out")
                    
                    # Gọi Demucs bằng subprocess. KHÔNG import trực tiếp trong app
                    _demucs_py = _demucs_py_env
                    cmd_demucs = [
                        _demucs_py, "-m", "demucs.separate",
                        "-n", model_name,
                        "--two-stems", "vocals",
                        "-d", device,
                        "--out", demucs_out,
                        raw_wav
                    ]
                    
                    res = subprocess.run(cmd_demucs, env=env, startupinfo=si, 
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    
                    if res.returncode != 0:
                        raise RuntimeError(res.stderr.decode("utf-8", errors="ignore")[-200:])

                    stem = os.path.splitext(os.path.basename(raw_wav))[0]
                    vocals_path = os.path.join(demucs_out, model_name, stem, "vocals.wav")
                    
                    if not os.path.exists(vocals_path):
                        raise FileNotFoundError("Không tìm thấy kết quả tách nhạc.")

                    out_video = os.path.splitext(video_path)[0] + "_vocals.mp4"
                    subprocess.run([ffmpeg, "-y", "-i", video_path, "-i", vocals_path,
                                    "-map", "0:v", "-map", "1:a",
                                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                                    "-shortest", out_video],
                                   startupinfo=si, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                    if del_orig and os.path.exists(out_video):
                        os.remove(video_path)
                        os.rename(out_video, video_path)
                        self.txt_stt_log.append(f"[{idx+1}] ✅ Xong! Đã ghi đè: {bname}")
                    else:
                        self.txt_stt_log.append(f"[{idx+1}] ✅ Xong! → {os.path.basename(out_video)}")
                    ok += 1
                except Exception as e:
                    self.txt_stt_log.append(f"[{idx+1}] ❌ Lỗi: {str(e)[:100]}")
                    failed += 1
                finally:
                    try: shutil.rmtree(tmp)
                    except: pass

            # Update UI khi xong
            def _done():
                summary = f"🎵 Tách nhạc nền xong: {ok} thành công, {failed} lỗi."
                self.txt_stt_log.append("\n" + summary)
                self.lbl_status.setText(summary)
                self.btn_bgm_only.setEnabled(True)
                self.btn_bgm_only.setText("🎵 Tách nhạc nền ngay")

            QTimer.singleShot(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _cleanup_one_episode(self, video_path, vi_srt):
        if not (hasattr(self, 'chk_del_original') and self.chk_del_original.isChecked()):
            return
        try:
            base = os.path.splitext(video_path)[0]      
            dubbed = base + "_dubbed.mp4"
            srt_goc = base + ".srt"
            txt_goc = base + ".txt"
            if not os.path.exists(dubbed):
                return  
            for f in (video_path, srt_goc, txt_goc):
                try:
                    if os.path.exists(f): os.remove(f)
                except Exception: pass
            try:
                if os.path.exists(video_path):  
                    pass
                else:
                    os.rename(dubbed, video_path)   
            except Exception: pass
            try:
                if os.path.exists(vi_srt):
                    os.rename(vi_srt, srt_goc)
            except Exception: pass
            self.txt_stt_log.append(f"🗑 Đã dọn file gốc, giữ bản Việt: {os.path.basename(video_path)}")
        except Exception as e:
            self.txt_stt_log.append(f"⚠️ Dọn file lỗi: {str(e)[:50]}")

    def _merge_after_dub(self):
        mode = self._get_merge_mode()
        if mode == 0:
            self.txt_stt_log.append("🎉 Hoàn tất tất cả: tách sub → dịch → lồng tiếng (từng tập rời)!")
            self.lbl_status.setText("🎉 Hoàn tất! Các tập đã lồng tiếng (rời).")
            if getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            return

        dubbed = sorted(getattr(self, '_gemini_vi_map', {}).keys(), key=_natural_episode_sort_key)

        # ── RETRY tối đa 3 LẦN các tập THIẾU bản _dubbed.mp4 TRƯỚC KHI GHÉP ──
        # Quan trọng với chế độ ghép trọn bộ: nếu 1 tập lồng lỗi (VD hết ổ
        # đĩa tạm thời, lỗi mạng) mà cứ ghép luôn thì bản trọn bộ sẽ THIẾU
        # HẲN tập đó. Nên gom các tập chưa có _dubbed.mp4, đẩy lại hàng đợi
        # lồng tiếng. Mỗi tập thử lại tối đa 3 lần (đếm bằng _dub_retry_count)
        # để không lặp vô hạn nếu tập đó hỏng thật.
        MAX_DUB_RETRY = 3
        if not hasattr(self, '_dub_retry_count'):
            self._dub_retry_count = {}
        missing = []
        for v in dubbed:
            df = os.path.splitext(v)[0] + "_dubbed.mp4"
            vi_srt = os.path.splitext(v)[0] + "_vi.srt"
            if (not os.path.exists(df)) and os.path.exists(vi_srt) \
                    and self._dub_retry_count.get(v, 0) < MAX_DUB_RETRY:
                missing.append(v)

        if missing:
            for v in missing:
                self._dub_retry_count[v] = self._dub_retry_count.get(v, 0) + 1
                self._dub_queue.append(v)
            _lan = self._dub_retry_count[missing[0]]
            self.txt_stt_log.append(
                f"🔁 Có {len(missing)} tập lồng tiếng lỗi → thử lồng lại (lần {_lan}/{MAX_DUB_RETRY}) trước khi ghép: "
                + ", ".join(os.path.basename(x) for x in missing))
            self._pump_dub_queue()   # lồng lại; xong sẽ tự quay lại _merge_after_dub
            return

        dub_files = []
        still_missing = []
        for v in dubbed:
            df = os.path.splitext(v)[0] + "_dubbed.mp4"
            if os.path.exists(df):
                dub_files.append(df)
            else:
                still_missing.append(os.path.basename(v))

        if still_missing:
            # Vẫn còn tập chưa lồng được sau khi đã retry -> KHÔNG ghép trọn bộ
            # (tránh bản ghép thiếu tập), KHÔNG xóa gốc (để bạn lồng lại tay).
            self.txt_stt_log.append(
                f"⚠️ Còn {len(still_missing)} tập chưa lồng được sau {MAX_DUB_RETRY} lần thử: "
                + ", ".join(still_missing)
                + ".\n   → TẠM DỪNG ghép trọn bộ để tránh thiếu tập. File gốc các tập này được GIỮ LẠI, "
                  "bạn hãy lồng tiếng lại thủ công rồi ghép sau.")
            self.lbl_status.setText(f"⚠️ Chưa ghép: còn {len(still_missing)} tập lồng lỗi. Đã giữ file gốc.")
            return

        if len(dub_files) <= 1:
            self.txt_stt_log.append("🎉 Hoàn tất! (Không đủ file để ghép.)")
            return
        if hasattr(self, 'chk_del_original') and self.chk_del_original.isChecked():
            for v in dubbed:
                b = os.path.splitext(v)[0]
                for f in (v, b + ".srt", b + ".txt"):  
                    try:
                        if os.path.exists(f): os.remove(f)
                    except Exception: pass
            self.txt_stt_log.append("🗑 Đã dọn file gốc trước khi ghép.")
        self.txt_stt_log.append(f"🔗 Đang ghép {len(dub_files)} tập đã lồng tiếng thành {'trọn bộ' if mode==1 else 'từng phần'}...")
        self._do_merge(mode, dub_files, after_dub=True)

    def _on_gemini_all_done(self):
        n = len(getattr(self, '_gemini_vi_map', {}))
        _engine_name = "DeepSeek" if (
            DeepSeekTranslateThread is not None
            and isinstance(getattr(self, '_gtrans_thread', None), DeepSeekTranslateThread)
        ) else "Gemini"

        # Nếu không dịch được file nào (vd: API hết tiền, lỗi kết nối...)
        # → hiện cảnh báo thay vì popup "Dịch hoàn tất" giả gây nhầm lẫn
        if n == 0:
            self.txt_stt_log.append(f"\n⚠️ {_engine_name}: Không dịch được file nào. Kiểm tra API key / số dư tài khoản.")
            if getattr(self, '_batch_running', False):
                self._batch_tab_finished()
            else:
                QMessageBox.warning(self, f"Dịch thất bại",
                    f"{_engine_name} không dịch được file nào.\n\n"
                    f"Nguyên nhân thường gặp:\n"
                    f"• Hết số dư tài khoản (HTTP 402)\n"
                    f"• API key sai hoặc hết hạn\n"
                    f"• Mất kết nối mạng\n\n"
                    f"Kiểm tra log bên dưới để xem chi tiết lỗi.")
            return

        self.txt_stt_log.append(f"\n✅ Dịch {_engine_name} xong toàn bộ: {n} file.")
        if self._auto_dub_on:
            self._pump_dub_queue()
            if not self._dub_queue and not self._dub_running:
                self._merge_after_dub()
        else:
            if not getattr(self, '_batch_running', False):
                QMessageBox.information(self, "Dịch hoàn tất",
                    f"Đã dịch {n} file sang tiếng Việt (_vi.srt).\nCó thể bấm Lồng tiếng.")
            self._maybe_merge_after_stt(list(getattr(self, '_gemini_vi_map', {}).keys()))

    def _change_folder(self):
        new_folder = QFileDialog.getExistingDirectory(self, "Chọn thư mục lưu phim", self.save_folder)
        if new_folder:
            self.save_folder = new_folder
            self.settings.setValue(f"download_folder_{self.username}", new_folder)
            self.lbl_folder.setText(f"📂 Lưu vào: {self.save_folder}")

    def _on_scan_error(self, error_msg):
        return self._on_scan_error_for_tab(self.table, error_msg)

    def _on_scan_error_for_tab(self, target_table, error_msg):
        if target_table in getattr(self, '_tab_data', {}):
            data = self._tab_data[target_table]
            data["scan_status"] = "error"
            data["scan_error"] = str(error_msg)
            idx = self.series_tabs.indexOf(target_table)
            if idx >= 0:
                self.series_tabs.setTabText(idx, "❌ Lỗi quét")
        self.lbl_status.setText(f"⚠️ Một bộ quét lỗi: {error_msg}")
        if getattr(self, '_scan_queue_running', False):
            if hasattr(self, 'txt_stt_log'):
                self.txt_stt_log.show()
                self.txt_stt_log.append(f"❌ Quét link lỗi: {error_msg}")
            self._scan_item_finished()
        else:
            self.btn_scan.setEnabled(True)
            self.btn_scan.setText("🔍 Tìm / Quét Phim")
            QMessageBox.critical(self, "Lỗi Hệ Thống", error_msg)

    def _on_url_resolved(self, resolved_url):
        self.url_input.setText(resolved_url)

# ==========================================
# AUTO-UPDATER: KIỂM TRA & CẬP NHẬT PHIÊN BẢN MỚI
# ==========================================
def _compare_versions(current: str, latest: str) -> bool:
    try: return [int(x) for x in latest.split(".")] > [int(x) for x in current.split(".")]
    except: return False

def _get_exe_path() -> str:
    if getattr(sys, 'frozen', False): return sys.executable
    else: return os.path.abspath(sys.argv[0])

class UpdateCheckThread(QThread):
    update_available = pyqtSignal(str, str, str, bool) 
    no_update = pyqtSignal()

    def run(self):
        try:
            res = requests.get(f"{SERVER_URL}/api/client/check_update", params={"current_version": APP_VERSION}, timeout=10)
            if res.status_code == 200:
                data = res.json()
                latest = data.get("latest_version", APP_VERSION)
                if _compare_versions(APP_VERSION, latest): self.update_available.emit(latest, data.get("download_url", ""), data.get("changelog", ""), data.get("force_update", False))
                else: self.no_update.emit()
            else: self.no_update.emit()
        except: pass

class DownloadUpdateThread(QThread):
    progress_signal = pyqtSignal(int)
    done_signal = pyqtSignal(str)
    error_signal = pyqtSignal(str)

    def __init__(self, download_url: str):
        super().__init__()
        self.download_url = download_url

    def _extract_file_id(self, drive_link):
        match_web = re.search(r'/d/([a-zA-Z0-9_-]+)', drive_link)
        if match_web: return match_web.group(1)
        match_dl = re.search(r'id=([a-zA-Z0-9_-]+)', drive_link)
        if match_dl: return match_dl.group(1)
        return None

    def run(self):
        try:
            url = self.download_url
            session = requests.Session()
            
            if 'drive.google.com' in url:
                file_id = self._extract_file_id(url)
                if file_id:
                    URL_BASE = "https://drive.google.com/uc?export=download"
                    resp = session.get(URL_BASE, params={'id': file_id}, stream=True, timeout=30)
                    
                    token = None
                    for key, value in resp.cookies.items():
                        if key.startswith('download_warning'):
                            token = value
                            break
                    
                    if token:
                        resp = session.get(URL_BASE, params={'id': file_id, 'confirm': token}, stream=True, timeout=30)
                    else:
                        content_type = resp.headers.get('Content-Type', '')
                        if 'text/html' in content_type:
                            match = re.search(r'confirm=([0-9A-Za-z_-]+)', resp.text)
                            if match:
                                token = match.group(1)
                                resp = session.get(URL_BASE, params={'id': file_id, 'confirm': token}, stream=True, timeout=30)
                            else:
                                resp = session.get(URL_BASE, params={'id': file_id, 'confirm': 't'}, stream=True, timeout=30)
                else:
                    resp = session.get(url, stream=True, timeout=30)
            else:
                resp = session.get(url, stream=True, timeout=30)

            if 'text/html' in resp.headers.get('Content-Type', '') and 'drive.google.com' in url:
                self.error_signal.emit("Lỗi: Không thể tải bản cập nhật (Bị chặn bởi Google Drive).")
                return

            total_size = int(resp.headers.get('content-length', 0))
            downloaded = 0
            # STANDALONE: bản cập nhật là .zip cả thư mục (không phải 1 .exe).
            temp_path = os.path.join(tempfile.gettempdir(), "BoomStudio_Update.zip")

            with open(temp_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total_size > 0: self.progress_signal.emit(int(downloaded * 100 / total_size))

            if os.path.getsize(temp_path) < 1_000_000:
                self.error_signal.emit("File tải về bị lỗi. Vui lòng báo cho Admin!")
                return
            self.done_signal.emit(temp_path)
        except Exception as e: self.error_signal.emit(str(e))

def _apply_update_and_restart(new_zip_path: str):
    """STANDALONE: giải nén .zip cập nhật rồi thay TOÀN BỘ thư mục app.
    Bản build .zip có 1 thư mục con 'BoomStudio' bên trong -> giải nén ra temp,
    copy đè nội dung thư mục đó vào thư mục app đang chạy, rồi khởi động lại."""
    current_exe = _get_exe_path()
    app_dir = os.path.dirname(current_exe)
    extract_dir = os.path.join(tempfile.gettempdir(), "BoomStudio_Update_extract")
    bat_path = os.path.join(tempfile.gettempdir(), "boomstudio_update.bat")

    # PowerShell giải nén; robocopy /MIR đồng bộ (thay cả thư mục, giữ file mới).
    # Nội dung zip: <extract>\BoomStudio\*  -> nguồn copy là thư mục con đó.
    bat_content = f'''@echo off
timeout /t 3 /nobreak >nul
rmdir /s /q "{extract_dir}" >nul 2>&1
powershell -NoProfile -Command "Expand-Archive -LiteralPath '{new_zip_path}' -DestinationPath '{extract_dir}' -Force"
set SRC="{extract_dir}\\BoomStudio"
if not exist %SRC% set SRC="{extract_dir}"
set RETRY=0
:COPY_LOOP
if %RETRY% GEQ 20 goto COPY_DONE
robocopy %SRC% "{app_dir}" /E /R:2 /W:1 >nul
if %ERRORLEVEL% LSS 8 goto COPY_DONE
set /a RETRY+=1
timeout /t 1 /nobreak >nul
goto COPY_LOOP
:COPY_DONE
timeout /t 2 /nobreak >nul
start "" "{current_exe}"
rmdir /s /q "{extract_dir}" >nul 2>&1
del /f /q "{new_zip_path}" >nul 2>&1
del /f /q "%~f0" >nul 2>&1
'''
    try:
        with open(bat_path, "w", encoding="utf-8") as f: f.write(bat_content)
        subprocess.Popen(["cmd", "/c", bat_path], creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        QMessageBox.critical(None, "Lỗi", f"Không thể khởi chạy trình cập nhật: {e}")
        return
    QApplication.instance().quit()

class AutoUpdater:
    def __init__(self, header_layout: QHBoxLayout, parent_widget=None):
        self.parent = parent_widget
        self._download_url = ""
        self._latest_version = ""
        self._changelog = ""

        self.btn_update = QPushButton()
        self.btn_update.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_update.setVisible(False)
        self.btn_update.clicked.connect(self._on_update_clicked)
        self.btn_update.setStyleSheet("QPushButton { padding: 8px 16px; background-color: #f59e0b; color: #000; border-radius: 6px; font-weight: bold; font-size: 13px; border: none; } QPushButton:hover { background-color: #d97706; }")

        logout_index = header_layout.count() - 1
        header_layout.insertWidget(logout_index, self.btn_update)
        header_layout.insertSpacing(logout_index + 1, 10)

        self._check_thread = UpdateCheckThread()
        self._check_thread.update_available.connect(self._on_update_found)
        self._check_thread.start()

    def _on_update_found(self, version, url, changelog, force):
        self._latest_version = version; self._download_url = url; self._changelog = changelog
        self.btn_update.setText(f"🔄 Cập nhật v{version}"); self.btn_update.setVisible(True)
        self._is_force = bool(force)
        if force:
            box = QMessageBox(self.parent)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Bắt buộc cập nhật")
            box.setText(f"Phiên bản mới v{version} là bản BẮT BUỘC.\n"
                        f"Bạn phải cập nhật để tiếp tục sử dụng.\n\n"
                        f"{changelog}\n\nNhấn OK để tải và cập nhật ngay.")
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
            box.exec()
            self._start_download(force=True)

    def _on_update_clicked(self):
        msg = f"Phiên bản mới: v{self._latest_version}\nHiện tại: v{APP_VERSION}\n\n"
        if self._changelog: msg += f"Thay đổi:\n{self._changelog}\n\n"
        msg += "Nhấn OK để tải bản mới.\nApp sẽ tự tắt → cập nhật → mở lại."
        if QMessageBox.question(self.parent, "Cập nhật phần mềm", msg, QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Ok: return
        self._start_download(force=False)

    def _start_download(self, force=False):
        self.progress = QProgressDialog("Đang tải phiên bản mới...", None, 0, 100, self.parent)
        self.progress.setWindowTitle("Cập nhật BOOM STUDIO")
        self.progress.setWindowModality(Qt.WindowModality.ApplicationModal if force else Qt.WindowModality.WindowModal)
        self.progress.setCancelButton(None); self.progress.setMinimumDuration(0); self.progress.setValue(0)
        if force:
            self.progress.setWindowFlags(self.progress.windowFlags() & ~Qt.WindowType.WindowCloseButtonHint)
        self.progress.setStyleSheet("QProgressDialog { background: #1e293b; color: white; } QProgressBar { border: 1px solid #374151; border-radius: 6px; background: #111827; text-align: center; color: white; } QProgressBar::chunk { background-color: #10b981; border-radius: 5px; }")
        self.progress.show()
        self.btn_update.setEnabled(False); self.btn_update.setText("⏳ Đang tải...")

        self._dl_thread = DownloadUpdateThread(self._download_url)
        self._dl_thread.progress_signal.connect(lambda p: (self.progress.setValue(p), self.progress.setLabelText(f"Đang tải... {p}%")))
        self._dl_thread.done_signal.connect(self._on_dl_done)
        self._dl_thread.error_signal.connect(self._on_dl_error)
        self._dl_thread.start()

    def _on_dl_done(self, new_zip_path):
        self.progress.close()
        QMessageBox.information(self.parent, "Sẵn sàng", "Tải xong bản mới!\nApp sẽ tự đóng, cập nhật, và mở lại.\nNhấn OK.")
        _apply_update_and_restart(new_zip_path)

    def _on_dl_error(self, error_msg):
        self.progress.close(); self.btn_update.setEnabled(True); self.btn_update.setText(f"🔄 Cập nhật v{self._latest_version}")
        QMessageBox.critical(self.parent, "Lỗi cập nhật", f"Không thể tải bản mới:\n{error_msg}")
        if getattr(self, "_is_force", False):
            QApplication.instance().quit()

# ==========================================
# MÀN HÌNH ĐĂNG NHẬP
# ==========================================
class LoginScreen(QWidget):
    login_success = pyqtSignal(str, str, bool)

    def __init__(self):
        super().__init__()
        self.setStyleSheet("background-color: #0f172a; color: white;")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.settings = QSettings("BoomStudio", "ClientApp")

        login_box = QWidget(); login_box.setFixedWidth(400)
        login_box.setStyleSheet("background-color: #1e293b; border-radius: 12px; border: 1px solid #334155;")
        box_layout = QVBoxLayout(login_box); box_layout.setContentsMargins(30, 40, 30, 40); box_layout.setSpacing(15)

        title = QLabel("ĐĂNG NHẬP HỆ THỐNG")
        title.setFont(QFont("Arial", 18, QFont.Weight.Bold)); title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("color: #38bdf8; border: none; margin-bottom: 15px;")
        box_layout.addWidget(title)

        self.inp_user = QLineEdit(); self.inp_user.setPlaceholderText("Tên đăng nhập")
        self.inp_user.setStyleSheet("padding: 14px; border-radius: 8px; border: 1px solid #475569; background: #0f172a;")
        box_layout.addWidget(self.inp_user)

        self.inp_pass = QLineEdit(); self.inp_pass.setPlaceholderText("Mật khẩu"); self.inp_pass.setEchoMode(QLineEdit.EchoMode.Password)
        self.inp_pass.setStyleSheet("padding: 14px; border-radius: 8px; border: 1px solid #475569; background: #0f172a;")
        box_layout.addWidget(self.inp_pass)

        saved_user = self.settings.value("username", ""); saved_pwd = self.settings.value("password", "")
        if saved_user: self.inp_user.setText(saved_user); self.inp_pass.setText(saved_pwd)

        self.btn_login = QPushButton("Đăng Nhập")
        self.btn_login.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_login.setStyleSheet("QPushButton { padding: 14px; background-color: #2563eb; color: white; border-radius: 8px; font-weight: bold; font-size: 14px; margin-top: 10px; border: none;} QPushButton:hover { background-color: #1d4ed8; }")
        self.btn_login.clicked.connect(self._handle_login)
        box_layout.addWidget(self.btn_login)

        lbl_note = QLabel("Tài khoản do Admin cấp. Vui lòng liên hệ Admin để được cấp tài khoản.")
        lbl_note.setWordWrap(True)
        lbl_note.setStyleSheet("color: #64748b; font-size: 12px; margin-top: 10px;")
        lbl_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box_layout.addWidget(lbl_note)
        layout.addWidget(login_box)

    def _handle_login(self):
        user = self.inp_user.text().strip(); pwd = self.inp_pass.text().strip()
        if not user or not pwd: QMessageBox.warning(self, "Lỗi", "Vui lòng nhập đủ thông tin!"); return
        self.btn_login.setText("Đang kết nối..."); self.btn_login.setEnabled(False)
        try: real_hwid = str(uuid.getnode())
        except: real_hwid = "unknown_hwid"

        try:
            res = requests.post(f"{SERVER_URL}/api/login", json={"username": user, "password": pwd, "hwid": real_hwid, "platform": "honggou"}, timeout=10)
            data = res.json()
            if data.get("status") == "success":
                self.settings.setValue("username", user); self.settings.setValue("password", pwd); self.settings.setValue("auth_token", data.get("token", "")) 
                self.login_success.emit(user, data.get("expiry", "Vô thời hạn"), bool(data.get("vip_unlocked", False)))
            else: QMessageBox.critical(self, "Lỗi", data.get("message", "Đăng nhập thất bại"))
        except Exception:
            QMessageBox.critical(self, "Máy chủ đang bận",
                                 "Máy chủ đang quá tải.\nVui lòng chờ 1-2 phút rồi bấm Đăng Nhập lại nhé!")
        self.btn_login.setText("Đăng Nhập"); self.btn_login.setEnabled(True)

    def _handle_register(self):
        # Đã bỏ tự đăng ký: tài khoản do Admin cấp.
        QMessageBox.information(self, "Thông báo", "Hệ thống không mở đăng ký. Vui lòng liên hệ Admin để được cấp tài khoản.")
        return

# ==========================================
# CỬA SỔ CHÍNH
# ==========================================
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"BOOM STUDIO v{APP_VERSION}")
        # Icon cửa sổ / taskbar (icon.ico đặt cạnh app; bỏ qua nếu không có)
        try:
            _ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
            if not os.path.exists(_ico) and getattr(sys, "frozen", False):
                _ico = os.path.join(os.path.dirname(sys.executable), "icon.ico")
            if os.path.exists(_ico):
                self.setWindowIcon(QIcon(_ico))
        except Exception:
            pass
        self.resize(1050, 780); self.setStyleSheet("background-color: #0f172a;")
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.login_screen = LoginScreen()
        self.login_screen.login_success.connect(self.show_main_app)
        self.stack.addWidget(self.login_screen)

    def show_main_app(self, username, expiry, vip_unlocked=False):
        main_widget = QWidget(); main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0); main_layout.setSpacing(0)

        header = QWidget(); header.setFixedHeight(65)
        header.setStyleSheet("background-color: #1e293b; border-bottom: 1px solid #334155;")
        header_layout = QHBoxLayout(header); header_layout.setContentsMargins(25, 0, 25, 0)

        lbl_logo = QLabel("⚡ BOOM STUDIO")
        lbl_logo.setFont(QFont("Arial", 16, QFont.Weight.Bold)); lbl_logo.setStyleSheet("color: #38bdf8;")
        vip_tag = "🔓 Đã kích hoạt" if vip_unlocked else "🔒 Chưa kích hoạt"
        lbl_user_info = QLabel(f"👤 Khách hàng: <b>{username}</b>  |  ⏳ Hạn: {expiry}  |  {vip_tag}")
        lbl_user_info.setStyleSheet("color: #cbd5e1; font-size: 14px;")

        self.lbl_balance = QLabel("💰 Số dư: --- đ")
        self.lbl_balance.setStyleSheet("color: #10b981; font-size: 14px; font-weight: bold;")
        
        self.lbl_quota = QLabel("🎯 Lượt tải: --/20")
        self.lbl_quota.setStyleSheet("color: #a855f7; font-size: 14px; font-weight: bold;")

        btn_logout = QPushButton("🚪 Đăng Xuất")
        btn_logout.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_logout.setStyleSheet("QPushButton { padding: 8px 16px; background-color: #ef4444; color: white; border-radius: 6px; font-weight: bold; border: none; } QPushButton:hover { background-color: #dc2626; }")
        btn_logout.clicked.connect(self.logout)

        self.btn_gemini = QPushButton()
        self.btn_gemini.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_gemini.clicked.connect(self._open_gemini_sync)
        self._refresh_gemini_btn()

        header_layout.addWidget(lbl_logo); header_layout.addStretch(); header_layout.addWidget(lbl_user_info)
        header_layout.addSpacing(20); header_layout.addWidget(self.lbl_balance)
        header_layout.addSpacing(20); header_layout.addWidget(self.lbl_quota)
        header_layout.addSpacing(15); header_layout.addWidget(self.btn_gemini)
        header_layout.addSpacing(20); header_layout.addWidget(btn_logout)

        self.updater = AutoUpdater(header_layout, parent_widget=self)
        main_layout.addWidget(header)

        self.honggou_tab = HonggouWidget(username, expiry=expiry, vip_unlocked=vip_unlocked)
        self.honggou_tab.balance_changed.connect(self._update_balance_display)
        self.honggou_tab.refresh_stats_signal.connect(lambda: self._fetch_balance(username))
        self.honggou_tab.quota_used_signal.connect(self._deduct_quota)

        # ── Bọc Hongguo + Render thành các TAB trong cùng cửa sổ ──────────
        self.main_tabs = QTabWidget()
        self.main_tabs.setStyleSheet("""
            QTabWidget::pane { border: none; background: #0f172a; }
            QTabBar::tab {
                background: #1e293b; color: #94a3b8;
                padding: 9px 22px; font-weight: bold; font-size: 13px;
                border: 1px solid #334155; border-bottom: none;
                margin-right: 2px;
            }
            QTabBar::tab:selected { background: #0f172a; color: #38bdf8; }
            QTabBar::tab:hover { color: #e2e8f0; }
        """)
        self.main_tabs.addTab(self.honggou_tab, "👑  Hongguo VIP")

        # ── Thêm các tab nền tảng (YouTube, TikTok, Douyin, Bilibili, Facebook, X, Render, Cookie) ──
        _platform_tabs = [
            ("youtube_tab",  "YouTubeWidget",  "🔴  YouTube"),
            ("tiktok_tab",   "TikTokWidget",   "🎵  TikTok"),
            ("douyin_tab",   "DouyinWidget",   "🎶  Douyin"),
            ("bilibili_tab", "BilibiliWidget", "📺  Bilibili"),
            ("facebook_tab", "FacebookWidget", "🔵  Facebook"),
            ("x_tab",        "XWidget",        "✖  X (Twitter)"),
        ]
        for _mod_name, _cls_name, _tab_label in _platform_tabs:
            try:
                import importlib
                _mod = importlib.import_module(_mod_name)
                _cls = getattr(_mod, _cls_name)
                _widget = _cls()
                self.main_tabs.addTab(_widget, _tab_label)
                setattr(self, f"_tab_{_mod_name}", _widget)
            except Exception as _tab_e:
                print(f"[WARN] Không nạp được tab {_tab_label}: {_tab_e}")

        # Render Video nằm sau X, trước Cookie
        if RenderWidget is not None:
            try:
                self.render_tab = RenderWidget()
                self.main_tabs.addTab(self.render_tab, "🎨  Render Video")
            except Exception as _rw_e:
                print(f"[WARN] Không tạo được tab Render: {_rw_e}")

        # Cookie cuối cùng
        try:
            import importlib
            _mod = importlib.import_module("cookie_tab")
            _widget = _mod.CookieWidget()
            self.main_tabs.addTab(_widget, "🍪  Cookie")
            self._tab_cookie_tab = _widget
        except Exception as _tab_e:
            print(f"[WARN] Không nạp được tab Cookie: {_tab_e}")

        main_layout.addWidget(self.main_tabs)

        self.stack.addWidget(main_widget); self.stack.setCurrentWidget(main_widget)
        self._fetch_balance(username)
        self._refresh_quota(username)
        self._hb_username = username
        self._hb_timer = QTimer(self); self._hb_timer.timeout.connect(self._send_heartbeat); self._hb_timer.start(20000); self._send_heartbeat()
    
    def _fetch_balance(self, username):
        try:
            token = self.honggou_tab.auth_token if hasattr(self, 'honggou_tab') else QSettings("BoomStudio", "ClientApp").value("auth_token", "")
            res = requests.get(f"{SERVER_URL}/api/client/balance/{username}", headers={"Authorization": f"Bearer {token}"}, timeout=5)
            if res.status_code == 200:
                balance = res.json().get("balance", 0)
                self._update_balance_display(balance)
            else:
                self._update_balance_display(0)
        except: 
            self._update_balance_display(0)

    def _update_balance_display(self, balance): 
        try:
            safe_bal = int(balance) if balance is not None else 0
            self.lbl_balance.setText(f"💰 Số dư: {safe_bal:,} đ".replace(",", "."))
        except:
            self.lbl_balance.setText("💰 Số dư: 0 đ")

    def _send_heartbeat(self):
        username = getattr(self, '_hb_username', '')
        if username:
            self._refresh_quota(username)

        try:
            token = QSettings("BoomStudio", "ClientApp").value("auth_token", "")
            if not token: return
            payload = {"current_job_id": "", "series_id": "", "action": ""}
            if hasattr(self, 'honggou_tab'):
                tab = self.honggou_tab
                if tab.current_series_id: payload["series_id"] = str(tab.current_series_id)
                if tab.current_episodes: payload["action"] = "Đang xem danh sách tập"
                else: payload["action"] = "Đang lướt kho phim"
            requests.post(f"{SERVER_URL}/api/client/heartbeat", json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=5)
        except: pass

    def _refresh_gemini_btn(self):
        try:
            logged = os.path.exists(AUTH_FILE)
        except Exception:
            logged = False
        if logged:
            self.btn_gemini.setText("🟢 Gemini")
            self.btn_gemini.setStyleSheet("QPushButton { padding: 8px 16px; background-color: #16a34a; color: white; border-radius: 6px; font-weight: bold; border: none; } QPushButton:hover { background-color: #15803d; }")
        else:
            self.btn_gemini.setText("🔑 Đồng bộ Gemini")
            self.btn_gemini.setStyleSheet("QPushButton { padding: 8px 16px; background-color: #7c3aed; color: white; border-radius: 6px; font-weight: bold; border: none; } QPushButton:hover { background-color: #6d28d9; }")

    def _open_gemini_sync(self):
        if not _GEMINI_AVAILABLE:
            QMessageBox.warning(self, "Thiếu module", "Không tìm thấy tab dịch (translate_tab.py). Hãy đặt file này cạnh app.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Đồng bộ Gemini")
        dlg.setMinimumWidth(460)
        dlg.setStyleSheet("QDialog { background:#0f172a; } QLabel { color:#e2e8f0; } QComboBox, QTextEdit { background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:6px; padding:6px; } QPushButton { padding:8px 14px; border:none; border-radius:6px; font-weight:bold; color:white; }")
        lay = QVBoxLayout(dlg)

        logged = os.path.exists(AUTH_FILE)
        lbl_status = QLabel("🟢 Đã đăng nhập Gemini" if logged else "🔴 Chưa đăng nhập Gemini")
        lay.addWidget(lbl_status)

        btn_login = QPushButton("🔑 Đăng nhập Gemini (1 lần)")
        btn_login.setStyleSheet("background:#7c3aed;")
        lay.addWidget(btn_login)

        btn_relogin = QPushButton("🚪 Thoát Gemini / Đăng nhập lại")
        btn_relogin.setStyleSheet("background:#dc2626;")
        lay.addWidget(btn_relogin)

        _gem_settings = QSettings("BoomStudio", "ClientApp")
        CUSTOM_KEY = "✏️ Tự nhập prompt"

        lay.addWidget(QLabel("Chọn prompt dịch:"))
        cb_preset = QComboBox()
        preset_keys = list(PROMPT_PRESETS.keys()) + [CUSTOM_KEY]
        cb_preset.addItems(preset_keys)
        _default_preset = preset_keys[0] if preset_keys else CUSTOM_KEY
        saved_preset = _gem_settings.value("trans_preset", _default_preset)
        if saved_preset in preset_keys:
            cb_preset.setCurrentText(saved_preset)
        else:
            cb_preset.setCurrentText(CUSTOM_KEY)
        lay.addWidget(cb_preset)

        lbl_prompt = QLabel("Nội dung prompt:")
        lay.addWidget(lbl_prompt)

        txt_preview = QTextEdit()
        txt_preview.setFixedHeight(160)
        lay.addWidget(txt_preview)

        saved_custom = _gem_settings.value("trans_custom_prompt", "")

        def _update_preview():
            sel = cb_preset.currentText()
            if sel == CUSTOM_KEY:
                lbl_prompt.setText("✏️ Nhập prompt của bạn (tự do):")
                txt_preview.setReadOnly(False)
                txt_preview.setStyleSheet(
                    "QTextEdit { background:#1e293b; color:#fde68a; border:2px solid #f59e0b; "
                    "border-radius:6px; padding:6px; }")
                txt_preview.setPlaceholderText(
                    "Nhập prompt tùy ý của bạn vào đây...\n"
                    "Ví dụ: Dịch sang tiếng Việt tự nhiên, giữ nguyên tên nhân vật...")
                if txt_preview.toPlainText() == "" or txt_preview.isReadOnly():
                    txt_preview.setPlainText(saved_custom)
            else:
                lbl_prompt.setText("Nội dung prompt:")
                txt_preview.setReadOnly(True)
                txt_preview.setStyleSheet(
                    "QTextEdit { background:#1e293b; color:#e2e8f0; border:1px solid #334155; "
                    "border-radius:6px; padding:6px; }")
                txt_preview.setPlainText(PROMPT_PRESETS.get(sel, ""))

        cb_preset.currentTextChanged.connect(lambda _: _update_preview())
        _update_preview()

        log_box = QTextEdit(); log_box.setReadOnly(True); log_box.setFixedHeight(70)
        lay.addWidget(log_box)

        def _do_login():
            btn_login.setEnabled(False)
            log_box.append("⏳ Đang mở trình duyệt đăng nhập Gemini...")
            self._gemini_login_thread = GoogleManualLoginThread()
            self._gemini_login_thread.log.connect(lambda m: log_box.append(m.strip()))
            def _fin(ok):
                btn_login.setEnabled(True)
                lbl_status.setText("🟢 Đã đăng nhập Gemini" if ok else "🔴 Đăng nhập thất bại")
                self._refresh_gemini_btn()
            self._gemini_login_thread.finished_signal.connect(_fin)
            self._gemini_login_thread.start()
        btn_login.clicked.connect(_do_login)

        def _logout_relogin():
            if QMessageBox.question(
                    self, "Đăng nhập lại Gemini",
                    "Tool sẽ dừng phiên Gemini automation hiện tại, xóa phiên đăng nhập "
                    "và dữ liệu Chrome riêng của BOOM Studio rồi mở đăng nhập mới.\n\n"
                    "Chrome cá nhân và tài khoản BOOM Studio không bị ảnh hưởng. Tiếp tục?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            btn_login.setEnabled(False); btn_relogin.setEnabled(False)
            log_box.append("⏳ Đang đóng phiên Gemini automation cũ...")
            thread = getattr(self, "_gemini_login_thread", None)
            if thread is not None and thread.isRunning():
                try: thread.requestInterruption()
                except Exception: pass
                try: thread.wait(5000)
                except Exception: pass
            errors = []
            try:
                if os.path.isfile(AUTH_FILE): os.remove(AUTH_FILE)
            except Exception as exc:
                errors.append(f"gemini_auth.json: {exc}")
            profile_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "BoomStudio_ChromeData")
            try:
                if os.path.isdir(profile_dir): shutil.rmtree(profile_dir)
            except Exception as exc:
                errors.append(f"BoomStudio_ChromeData: {exc}")
            if errors:
                log_box.append("❌ Chưa xóa sạch phiên cũ: " + " | ".join(errors))
                btn_login.setEnabled(True); btn_relogin.setEnabled(True)
                return
            lbl_status.setText("🔴 Đã thoát Gemini — đang mở đăng nhập mới")
            self._refresh_gemini_btn()
            log_box.append("✅ Đã xóa phiên Gemini và Chrome riêng của tool.")
            btn_relogin.setEnabled(True)
            _do_login()
        btn_relogin.clicked.connect(_logout_relogin)

        btn_save = QPushButton("💾 Lưu prompt & Đóng")
        btn_save.setStyleSheet("background:#16a34a;")
        def _save_close():
            sel = cb_preset.currentText()
            _gem_settings.setValue("trans_preset", sel)
            if sel == CUSTOM_KEY:
                _gem_settings.setValue("trans_custom_prompt", txt_preview.toPlainText().strip())
            dlg.accept()
        btn_save.clicked.connect(_save_close)
        lay.addWidget(btn_save)

        dlg.exec()
        self._refresh_gemini_btn()

    def _refresh_quota(self, username):
        settings = QSettings("BoomStudio", "ClientApp")
        today = datetime.now().strftime("%Y-%m-%d")
        saved_date = settings.value(f"quota_date_{username}", "")
        
        if saved_date != today:
            settings.setValue(f"quota_date_{username}", today)
            settings.setValue(f"quota_left_{username}", 20)
            quota = 20
        else:
            try: quota = int(settings.value(f"quota_left_{username}", 20))
            except: quota = 20
            
        self.lbl_quota.setText(f"🎯 Lượt tải: {quota}/20")
        self.honggou_tab.current_quota = quota

    def _deduct_quota(self):
        username = getattr(self, '_hb_username', '')
        if not username: return
        
        self._refresh_quota(username)
        
        settings = QSettings("BoomStudio", "ClientApp")
        try: quota = int(settings.value(f"quota_left_{username}", 20))
        except: quota = 20
        
        if quota > 0:
            quota -= 1
            settings.setValue(f"quota_left_{username}", quota)
            self.lbl_quota.setText(f"🎯 Lượt tải: {quota}/20")
            self.honggou_tab.current_quota = quota

    def logout(self):
        reply = QMessageBox.question(self, "Đăng xuất", "Bạn có chắc chắn muốn đăng xuất không?\n(Sẽ xóa thông tin tài khoản đã ghi nhớ)", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            if hasattr(self, '_hb_timer'): self._hb_timer.stop()
            settings = QSettings("BoomStudio", "ClientApp")
            settings.remove("username"); settings.remove("password")
            self.login_screen.inp_user.clear(); self.login_screen.inp_pass.clear() 
            if hasattr(self, 'honggou_tab') and self.honggou_tab.monitor_thread: self.honggou_tab.monitor_thread.stop()
            self.stack.setCurrentWidget(self.login_screen)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet("""
        QMessageBox { background-color: #1e293b; }
        QMessageBox QLabel { color: #f1f5f9; font-size: 13px; }
        QMessageBox QPushButton {
            background-color: #2563eb; color: white; border: none;
            border-radius: 6px; padding: 6px 18px; font-weight: bold; min-width: 70px;
        }
        QMessageBox QPushButton:hover { background-color: #1d4ed8; }
        QInputDialog { background-color: #1e293b; }
        QInputDialog QLabel { color: #f1f5f9; }
        QDialog { background-color: #1e293b; }
        QDialog QLabel { color: #f1f5f9; }
    """)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
