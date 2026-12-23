import os
import subprocess
import requests
import time
import signal
import json
import shutil
import gc
import math
import re
import threading
import queue
import concurrent.futures
import ctypes  # 🔥 [关键修改1] 必须引入这个库才能操作底层内存
import tempfile
from datetime import datetime

try:
    import syslog
except ImportError:
    class _SyslogFallback:
        LOG_PID = 0
        LOG_USER = 0
        LOG_INFO = 0

        @staticmethod
        def openlog(*args, **kwargs):
            pass

        @staticmethod
        def syslog(*args, **kwargs):
            pass

    syslog = _SyslogFallback()

import logging
from logging.handlers import RotatingFileHandler

# ================= 📜 系统日志 =================
# 有 systemd 的主机：任务日志经 syslog 进入 journald（journalctl -t arup）。
# 无 systemd 的环境（容器、沙箱 VM、Windows）没有 journald，syslog 会被静默丢弃，
# 这时改写到项目目录下的 system.log（滚动，单文件上限 SYSTEM_LOG_MAX_BYTES，保留 1 个备份）。
# SCANNER_LOG_BACKEND=journald|file 可强制指定；SCANNER_SYSTEM_LOG_PATH 可改文件位置。
SYSTEM_LOG_PATH = os.environ.get('SCANNER_SYSTEM_LOG_PATH') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'system.log')
SYSTEM_LOG_MAX_BYTES = 20 * 1024 * 1024
SYSTEM_LOG_BACKUP_COUNT = 1
_system_log_lock = threading.Lock()
_system_log_handler = None
_system_log_backend_cache = None


def system_log_backend():
    global _system_log_backend_cache
    forced = (os.environ.get('SCANNER_LOG_BACKEND') or '').strip().lower()
    if forced in ('journald', 'file'):
        return forced
    if _system_log_backend_cache is None:
        has_journald = os.name != 'nt' and bool(shutil.which('journalctl')) and os.path.isdir('/run/systemd/system')
        _system_log_backend_cache = 'journald' if has_journald else 'file'
    return _system_log_backend_cache


def _get_system_log_handler():
    global _system_log_handler
    if _system_log_handler is None:
        log_dir = os.path.dirname(SYSTEM_LOG_PATH)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(SYSTEM_LOG_PATH, maxBytes=SYSTEM_LOG_MAX_BYTES,
                                      backupCount=SYSTEM_LOG_BACKUP_COUNT, encoding='utf-8', delay=True)
        # 与 journalctl --output short-iso 同格式，/api/system_logs 用同一套解析去掉前缀
        handler.setFormatter(logging.Formatter('%(asctime)s scanner arup[%(process)d]: %(message)s',
                                               datefmt='%Y-%m-%dT%H:%M:%S'))
        _system_log_handler = handler
    return _system_log_handler


def write_system_log(msg):
    """Append one line to the file-backed system log (used when journald is unavailable)."""
    record = logging.LogRecord('scanner.system', logging.INFO, __file__, 0,
                               str(msg).replace('\r', ' ').replace('\n', ' ⏎ '), None, None)
    with _system_log_lock:
        _get_system_log_handler().handle(record)


def _tail_file_lines(path, limit):
    if limit <= 0 or not os.path.isfile(path):
        return []
    block = 64 * 1024
    with open(path, 'rb') as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        data = b''
        while pos > 0 and data.count(b'\n') <= limit:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            data = fh.read(step) + data
    lines = data.decode('utf-8', errors='replace').splitlines()
    return lines[-limit:]


def read_system_log_tail(limit=9999):
    """Return the last `limit` lines across the rotated backup and the current file, oldest first."""
    limit = max(0, int(limit))
    with _system_log_lock:
        if _system_log_handler is not None and _system_log_handler.stream:
            _system_log_handler.flush()
        current = _tail_file_lines(SYSTEM_LOG_PATH, limit)
        backups = []
        for idx in range(SYSTEM_LOG_BACKUP_COUNT, 0, -1):
            backups.extend(_tail_file_lines(f'{SYSTEM_LOG_PATH}.{idx}', limit))
    return (backups + current)[-limit:] if limit else []


def clear_system_log_file():
    global _system_log_handler
    with _system_log_lock:
        if _system_log_handler is not None:
            _system_log_handler.close()
            _system_log_handler = None
        for idx in range(1, SYSTEM_LOG_BACKUP_COUNT + 1):
            backup = f'{SYSTEM_LOG_PATH}.{idx}'
            if os.path.exists(backup):
                os.remove(backup)
        if os.path.exists(SYSTEM_LOG_PATH):
            open(SYSTEM_LOG_PATH, 'w', encoding='utf-8').close()

# ================= ⚙️ 核心配置区域 =================
local_inference_condition = threading.Condition()
local_inference_active = 0
local_inference_session_seq = 0
local_inference_session_order = {}
local_inference_session_waiting = {}
local_inference_session_active = {}

BASE_DIR = os.getcwd()
MODELS_ROOT = os.path.join(BASE_DIR, "models")
SCAN_IGNORED_CHARS_RE = re.compile(r'[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
IMAGE_SUBTITLE_CODECS = {'hdmv_pgs_subtitle', 'dvd_subtitle', 'dvb_subtitle', 'xsub'}
# 文本字幕按原格式导出，便于逐行剔除后回封；其余文本编码统一导出为 srt
SUBTITLE_EXPORT_FORMATS = {'ass': ('ass', 'ass'), 'ssa': ('ass', 'ass'), 'webvtt': ('vtt', 'webvtt')}
SUBTITLE_TAG_RE = re.compile(r'\{[^}]*\}|<[^>]+>')
MOV_TEXT_EXTENSIONS = {'.mp4', '.m4v', '.mov'}


def normalize_keyword_identity(value):
    return SCAN_IGNORED_CHARS_RE.sub('', str(value or '')).strip().casefold()


def deduplicate_keyword_values(values):
    unique_values = []
    duplicate_values = []
    seen = set()
    for value in values:
        value = str(value or '').strip()
        identity = normalize_keyword_identity(value)
        if not identity:
            continue
        if identity in seen:
            duplicate_values.append(value)
            continue
        seen.add(identity)
        unique_values.append(value)
    return unique_values, duplicate_values


VIDEO_EXTENSIONS = {
    '.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.webm',
    '.m4v', '.ts', '.mts', '.m2ts', '.vob', '.mpg', '.mpeg',
    '.3gp', '.rmvb', '.dat', '.asf', '.divx'
}

# 通过 RPC 进来的单文件下载请求中，这些类型直接丢弃（图片与 NFO 刮削文件）。
# 固定常量，不通过设置页暴露。
DISCARD_DOWNLOAD_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tbn',
    '.tif', '.tiff', '.svg', '.ico', '.heic', '.heif', '.avif',
    '.nfo'
}


def is_discarded_download_name(name):
    """文件名是否属于需要丢弃的图片/NFO 类型。"""
    if not name:
        return False
    cleaned = str(name).strip().strip('"\'')
    cleaned = cleaned.split('?', 1)[0].split('#', 1)[0]
    cleaned = cleaned.replace('\\', '/').rstrip('/')
    cleaned = cleaned.rsplit('/', 1)[-1]
    if not cleaned:
        return False
    return os.path.splitext(cleaned)[1].lower() in DISCARD_DOWNLOAD_EXTENSIONS


# 字幕单文件下载不进 Aria2 常规队列，由 Scanner 隐式字幕队列直接下载。
SUBTITLE_DOWNLOAD_EXTENSIONS = {
    '.ass', '.ssa', '.srt', '.vtt', '.sub', '.idx', '.sup', '.smi', '.sami',
    '.ttml', '.dfxp', '.usf'
}


def is_subtitle_download_name(name):
    """文件名（或 URI）是否为字幕类型。"""
    if not name:
        return False
    cleaned = str(name).strip().strip('"\'')
    cleaned = cleaned.split('?', 1)[0].split('#', 1)[0]
    cleaned = cleaned.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
    return bool(cleaned) and os.path.splitext(cleaned)[1].lower() in SUBTITLE_DOWNLOAD_EXTENSIONS


# ===================================================

def get_sensevoice_gguf_paths(base_dir=None):
    root = os.path.join(base_dir or BASE_DIR, "models", "sensevoice-gguf")
    binary_name = "llama-funasr-sensevoice.exe" if os.name == 'nt' else "llama-funasr-sensevoice"
    return {
        'root': root,
        'binary': os.path.join(root, binary_name),
        'model': os.path.join(root, "gguf", "sensevoice-small-q8.gguf"),
        'vad': os.path.join(root, "gguf", "fsmn-vad.gguf"),
    }


def sensevoice_gguf_ready(base_dir=None):
    paths = get_sensevoice_gguf_paths(base_dir)
    checks = [
        (paths['binary'], 1024 * 1024),
        (paths['model'], 100 * 1024 * 1024),
        (paths['vad'], 100 * 1024),
    ]
    for path, min_size in checks:
        try:
            if not os.path.exists(path) or os.path.getsize(path) < min_size:
                return False
            if path == paths['binary'] and os.name != 'nt' and not os.access(path, os.X_OK):
                return False
        except:
            return False
    return True

class ScannerCore:
    CLOUD_ASR_CHUNK_OVERLAP = 2.0
    RUNTIME_CLOUD_ASR_CONFIG_KEYS = ('cloud_asr_proxy_enabled', 'cloud_asr_proxy')
    _cloud_asr_cond = threading.Condition()
    _cloud_asr_active_total = 0
    _cloud_asr_active_by_key = {}
    _cloud_asr_next_key = 0
    _cloud_asr_session_seq = 0
    _cloud_asr_session_order = {}
    _cloud_asr_session_waiting = {}
    _cloud_asr_session_active = {}

    def __init__(self, logger_callback=None, progress_callback=None, task_id=None, root_dir_name="downloads",
                 rclone_remote="s25", config_refresh_callback=None):
        self.log_cb = logger_callback if logger_callback else print
        self.prog_cb = progress_callback if progress_callback else lambda p, s, e: None
        self.task_id = task_id
        self.root_dir_name = root_dir_name
        self.rclone_remote = rclone_remote
        self.config_refresh_callback = config_refresh_callback
        self.current_proc = None
        self._stopped = False
        self.cloud_asr_session_token = None
        self.local_inference_session_token = None
        self._child_lock = threading.Lock()
        self._child_cores = set()
        try:
            syslog.openlog("arup", syslog.LOG_PID, syslog.LOG_USER)
        except:
            pass

    def log(self, msg):
        timestamp = datetime.now().strftime('%H:%M:%S')
        self.log_cb(f"[{timestamp}] {msg}")
        line = msg if not self.task_id else f"[Task-{self.task_id}] {msg}"
        if system_log_backend() == 'file':
            try:
                write_system_log(line)
            except Exception:
                pass
            return
        try:
            syslog.syslog(syslog.LOG_INFO, line)
        except:
            pass

    def stop(self):
        self._stopped = True
        self.log("🛑 收到停止指令...")

        self._kill_current_proc()
        with self._child_lock:
            children = list(self._child_cores)
        for child in children:
            child.stop()

    def _register_child_core(self, child):
        with self._child_lock:
            self._child_cores.add(child)

    def _unregister_child_core(self, child):
        with self._child_lock:
            self._child_cores.discard(child)

    def _popen_group_kwargs(self):
        if os.name == 'posix':
            return {'preexec_fn': os.setsid}
        if os.name == 'nt':
            flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            return {'creationflags': flags} if flags else {}
        return {}

    def _kill_current_proc(self):
        proc = self.current_proc
        if not proc:
            return
        try:
            if os.name == 'posix':
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except:
            pass

    def get_cloud_asr_concurrency(self, config):
        try:
            return max(1, int(config.get('cloud_asr_concurrency', 3)))
        except:
            return 3

    def get_cloud_asr_per_key_concurrency(self, config):
        try:
            return max(1, int(config.get('cloud_asr_per_key_concurrency', 3)))
        except:
            return 3

    def resolve_cloud_asr_limits(self, config, api_keys):
        # Per-key cap x key count is the real ceiling. Asking for a higher global
        # limit can never be reached, so degrade the global limit to the true
        # capacity instead of leaving workers blocked on slots that never open.
        global_limit = self.get_cloud_asr_concurrency(config)
        per_key_limit = self.get_cloud_asr_per_key_concurrency(config)
        key_count = len(api_keys or [])
        if key_count <= 0:
            return global_limit, per_key_limit, global_limit
        capacity = per_key_limit * key_count
        effective_limit = min(global_limit, capacity)
        return global_limit, per_key_limit, effective_limit

    def get_cloud_api_keys(self, config):
        raw_keys = config.get('cloud_asr_api_keys') or ''
        if isinstance(raw_keys, (list, tuple)):
            candidates = raw_keys
        else:
            candidates = str(raw_keys).splitlines()
        keys = []
        seen = set()
        for key in candidates:
            key = str(key or '').strip()
            if key and key not in seen:
                keys.append(key)
                seen.add(key)
        legacy_key = str(config.get('api_key') or '').strip()
        if not keys and legacy_key:
            keys.append(legacy_key)
        return keys

    def get_cloud_asr_proxies(self, config):
        if not config.get('cloud_asr_proxy_enabled', False):
            return None
        proxy_url = str(config.get('cloud_asr_proxy') or '').strip()
        if not proxy_url:
            return None
        return {'http': proxy_url, 'https': proxy_url}

    def get_runtime_cloud_asr_config(self, config):
        runtime_config = dict(config or {})
        if not self.config_refresh_callback:
            return runtime_config
        try:
            updates = self.config_refresh_callback() or {}
            for key in type(self).RUNTIME_CLOUD_ASR_CONFIG_KEYS:
                if key in updates:
                    runtime_config[key] = updates[key]
        except Exception as e:
            self.log(f"⚠️ 刷新云端代理设置失败，沿用任务启动时配置: {e}")
        return runtime_config

    def get_positive_int_config(self, config, key, default):
        try:
            return max(1, int(config.get(key, default)))
        except:
            return default

    def begin_cloud_asr_session(self):
        cls = type(self)
        token = f"{self.task_id or 'task'}-{id(self)}-{time.time()}"
        with cls._cloud_asr_cond:
            cls._cloud_asr_session_seq += 1
            cls._cloud_asr_session_order[token] = cls._cloud_asr_session_seq
            cls._cloud_asr_session_waiting[token] = 0
            cls._cloud_asr_session_active[token] = 0
            cls._cloud_asr_cond.notify_all()
        return token

    def end_cloud_asr_session(self, token):
        if not token:
            return
        cls = type(self)
        with cls._cloud_asr_cond:
            cls._cloud_asr_session_order.pop(token, None)
            cls._cloud_asr_session_waiting.pop(token, None)
            cls._cloud_asr_session_active.pop(token, None)
            cls._cloud_asr_cond.notify_all()

    @classmethod
    def _cloud_asr_session_has_priority(cls, token):
        if not token or token not in cls._cloud_asr_session_order:
            return True
        own_order = cls._cloud_asr_session_order[token]
        for other_token, order in cls._cloud_asr_session_order.items():
            if other_token != token and order < own_order and cls._cloud_asr_session_waiting.get(other_token, 0) > 0:
                return False
        return True

    def acquire_cloud_asr_slot(self, api_keys, global_limit, per_key_limit=None):
        if not api_keys:
            raise RuntimeError("云端 API Key 未配置")
        cls = type(self)
        if per_key_limit is None:
            per_key_limit = len(api_keys) + global_limit
        per_key_limit = max(1, int(per_key_limit))
        session_token = getattr(self, 'cloud_asr_session_token', None)
        waited = False
        counted_wait = False
        with cls._cloud_asr_cond:
            if session_token in cls._cloud_asr_session_order:
                cls._cloud_asr_session_waiting[session_token] = cls._cloud_asr_session_waiting.get(session_token, 0) + 1
                counted_wait = True
            try:
                while not self._stopped:
                    has_priority = cls._cloud_asr_session_has_priority(session_token)
                    if has_priority and cls._cloud_asr_active_total < global_limit:
                        # Round-robin from the next index, but skip keys already at
                        # their per-key cap so one key cannot absorb every slot.
                        key = None
                        total = len(api_keys)
                        for offset in range(total):
                            idx = (cls._cloud_asr_next_key + offset) % total
                            candidate = api_keys[idx]
                            if cls._cloud_asr_active_by_key.get(candidate, 0) < per_key_limit:
                                key = candidate
                                cls._cloud_asr_next_key = (idx + 1) % total
                                break
                        if key is not None:
                            cls._cloud_asr_active_total += 1
                            cls._cloud_asr_active_by_key[key] = cls._cloud_asr_active_by_key.get(key, 0) + 1
                            if counted_wait:
                                cls._cloud_asr_session_waiting[session_token] = max(0, cls._cloud_asr_session_waiting.get(session_token, 0) - 1)
                                cls._cloud_asr_session_active[session_token] = cls._cloud_asr_session_active.get(session_token, 0) + 1
                                counted_wait = False
                            return key
                        if not waited:
                            self.log(f"⏳ 等待单 Key 并发释放... (单 Key 上限 {per_key_limit}, Key数 {total})")
                            waited = True
                    elif not waited:
                        if has_priority:
                            self.log(f"⏳ 等待云端模型并发槽... (全局上限 {global_limit}, 单 Key 上限 {per_key_limit}, Key数 {len(api_keys)})")
                        else:
                            self.log(f"⏳ 等待前序音频任务释放云端槽... (全局上限 {global_limit}, 单 Key 上限 {per_key_limit}, Key数 {len(api_keys)})")
                        waited = True
                    cls._cloud_asr_cond.wait(timeout=1)
            finally:
                if counted_wait:
                    cls._cloud_asr_session_waiting[session_token] = max(0, cls._cloud_asr_session_waiting.get(session_token, 0) - 1)
        return None

    def release_cloud_asr_slot(self, api_key):
        if not api_key:
            return
        cls = type(self)
        session_token = getattr(self, 'cloud_asr_session_token', None)
        with cls._cloud_asr_cond:
            cls._cloud_asr_active_total = max(0, cls._cloud_asr_active_total - 1)
            current = cls._cloud_asr_active_by_key.get(api_key, 0) - 1
            if current > 0:
                cls._cloud_asr_active_by_key[api_key] = current
            else:
                cls._cloud_asr_active_by_key.pop(api_key, None)
            if session_token in cls._cloud_asr_session_active:
                cls._cloud_asr_session_active[session_token] = max(0, cls._cloud_asr_session_active.get(session_token, 0) - 1)
            cls._cloud_asr_cond.notify_all()

    def run_cmd(self, cmd, timeout=300, capture=True):
        if self._stopped: return None
        try:
            self.current_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='ignore', **self._popen_group_kwargs()
            )
            stdout, stderr = self.current_proc.communicate(timeout=timeout)
            result = subprocess.CompletedProcess(cmd, self.current_proc.returncode, stdout, stderr)
            if result.returncode != 0 and capture and not self._stopped:
                self.log(f"⚠️ 命令失败 ({cmd[0]}, code={result.returncode})")
                detail = (stderr or stdout or '').strip()
                if detail:
                    self.log(f"↳ {detail[-1200:]}")
            return result
        except subprocess.TimeoutExpired:
            self.log(f"⚠️ 命令超时 ({timeout}s)")
            self._kill_current_proc()
            return None
        except Exception as e:
            if not self._stopped: self.log(f"命令出错: {e}")
            return None
        finally:
            self.current_proc = None

    def send_tg_msg(self, config, msg):
        token = config.get('tg_bot_token')
        chat_id = config.get('tg_chat_id')
        if token and chat_id:
            try:
                requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              data={"chat_id": chat_id, "text": msg}, timeout=10)
            except:
                pass

    # 🔥 [关键修改2] 彻底的内存释放函数
    def drop_caches(self):
        try:
            # 1. 清理 Python 对象垃圾
            gc.collect()

            # 2. 🔥【核心】强制 C 语言层面的内存管理器归还物理内存给系统
            # 如果没有这一步，top 命令里的 RES/RSS 内存占用很难降下来
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except:
                pass

            # 3. 清理系统层面的 PageCache (辅助)
            subprocess.run(['sync'])
            with open('/proc/sys/vm/drop_caches', 'w') as f:
                f.write('3')
        except:
            pass

    def cleanup_empty_dirs(self, file_path):
        try:
            parent_dir = os.path.dirname(file_path)
            if not os.listdir(parent_dir):
                os.rmdir(parent_dir)
                self.log(f"🗑️ 已删除空目录: {os.path.basename(parent_dir)}")
                grand_parent = os.path.dirname(parent_dir)
                if os.path.basename(grand_parent) != self.root_dir_name:
                    if not os.listdir(grand_parent): os.rmdir(grand_parent)
        except:
            pass

    def normalize_scan_text(self, text):
        if not text: return ""
        return SCAN_IGNORED_CHARS_RE.sub('', str(text)).lower()

    def find_keywords(self, text, keywords):
        if not text or not keywords: return []
        scan_text = self.normalize_scan_text(text)
        hit_words = []
        for kw in keywords:
            normalized_kw = self.normalize_scan_text(kw)
            if normalized_kw and normalized_kw in scan_text:
                hit_words.append(kw)
        return hit_words

    def clean_track_title(self, title, meta_keywords):
        """Remove keyword-hit segments from a track title, keep the remaining description.

        Only the matched keyword text and separators around it are removed;
        whatever is left (e.g. a language name) stays. Matching follows the
        metadata keyword table, so new ad markers are handled by adding them
        there, not in code. Returns '' when nothing meaningful remains.
        """
        original = SCAN_IGNORED_CHARS_RE.sub('', str(title or ''))
        if not original.strip():
            return ''
        text = original
        for kw in sorted({str(k) for k in meta_keywords if k}, key=len, reverse=True):
            needle = SCAN_IGNORED_CHARS_RE.sub('', kw)
            if needle:
                text = re.sub(re.escape(needle), '\x00', text, flags=re.IGNORECASE)
        if text == original:
            return original.strip()
        # Remove separators adjacent to each removed segment, then empty brackets.
        text = re.sub(r'[\s._\-@|/\\]*\x00[\s._\-@|/\\]*', ' ', text)
        text = re.sub(r'[\[(（【]\s*[\])）】]', ' ', text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text if re.search(r'\w', text) else ''

    def get_track_label_tags(self, file_path):
        """Return {source stream index: {'language', 'title'}} for audio and subtitle streams."""
        res = self.run_cmd([
            'ffprobe', '-v', 'error', '-show_entries',
            'stream=index,codec_type:stream_tags=language,title', '-of', 'json', file_path
        ], timeout=30)
        if not res or res.returncode != 0 or not res.stdout:
            return {}
        try:
            data = json.loads(res.stdout)
        except Exception:
            return {}
        labels = {}
        for stream in data.get('streams', []):
            if stream.get('codec_type') in ('audio', 'subtitle') and stream.get('index') is not None:
                tags = stream.get('tags') or {}
                labels[str(stream['index'])] = {
                    'type': stream['codec_type'],
                    'language': tags.get('language') or '',
                    'title': tags.get('title') or '',
                }
        return labels

    def get_track_label_restore_args(self, source, audio_map_args, meta_keywords):
        """Re-apply language codes and keyword-cleaned titles to output audio/subtitle streams.

        Metadata cleanup clears every stream tag. Language codes are restored
        as-is; titles keep only the text that remains after removing keyword hits.
        """
        labels = self.get_track_label_tags(source)
        if not labels:
            return []
        mapped_audio = [arg.split(':', 1)[1] for arg in audio_map_args[1::2] if re.fullmatch(r'0:\d+', arg)]
        if not mapped_audio:  # Fallback '-map 0:a?' keeps every audio stream in order.
            mapped_audio = [idx for idx, info in labels.items() if info['type'] == 'audio']
        subtitles = [idx for idx, info in labels.items() if info['type'] == 'subtitle']
        args = []
        for spec, indexes in (('a', mapped_audio), ('s', subtitles)):
            for out_index, src_index in enumerate(indexes):
                info = labels.get(src_index)
                if not info:
                    continue
                if info['language']:
                    args.extend([f'-metadata:s:{spec}:{out_index}', f"language={info['language']}"])
                title = self.clean_track_title(info['title'], meta_keywords)
                if title:
                    args.extend([f'-metadata:s:{spec}:{out_index}', f'title={title}'])
        return args

    def get_audio_streams(self, file_path):
        res = self.run_cmd(
            ['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries', 'stream=index,codec_name', '-of',
             'json', file_path], timeout=30)
        if not res or res.returncode != 0 or not res.stdout:
            return None
        try:
            data = json.loads(res.stdout)
        except Exception as e:
            self.log(f"⚠️ 音频流解析失败: {e}")
            return None

        streams = []
        for stream in data.get('streams', []):
            index = stream.get('index')
            if index is None:
                continue
            streams.append({
                'index': str(index),
                'codec': (stream.get('codec_name') or '').strip().lower()
            })
        return streams

    def is_copyable_audio_stream(self, stream):
        codec = stream.get('codec')
        return bool(codec and codec not in ('unknown', 'none'))

    def get_safe_audio_map_args(self, file_path):
        streams = self.get_audio_streams(file_path)
        if streams is None:
            self.log("⚠️ 音频流探测失败，退回默认音频映射")
            return ['-map', '0:a?']

        args = []
        skipped = []
        for stream in streams:
            if self.is_copyable_audio_stream(stream):
                args.extend(['-map', f"0:{stream['index']}"])
            else:
                skipped.append(f"#{stream['index']}({stream.get('codec') or 'unknown'})")

        if skipped:
            self.log(f"⚠️ 跳过无法复制的音频流: {', '.join(skipped)}")
        if streams and not args:
            self.log("⚠️ 未发现可复制音频流，输出将不包含音频")
        return args

    def get_stream_metadata_scan_text(self, probe_data):
        values = []
        for stream in (probe_data or {}).get('streams', []):
            for value in (stream.get('tags') or {}).values():
                if value is not None:
                    values.append(str(value))
        return "\n".join(values)

    def get_stream_metadata_clear_args(self):
        return [
            '-metadata:s', 'title=', '-metadata:s', 'handler_name=',
            '-metadata:s', 'name='
        ]

    def get_stream_tags_probe_data(self, file_path):
        res = self.run_cmd([
            'ffprobe', '-v', 'error', '-show_entries', 'stream_tags', '-of', 'json', file_path
        ], timeout=30)
        if not res or res.returncode != 0 or not res.stdout:
            return None
        try:
            return json.loads(res.stdout)
        except Exception as e:
            self.log(f"⚠️ 流元数据解析失败: {e}")
            return None

    def get_stream_metadata_scan_text_from_file(self, file_path):
        return self.get_stream_metadata_scan_text(self.get_stream_tags_probe_data(file_path))

    def ffprobe_reports_track_names(self, probe_data):
        return any('name' in (stream.get('tags') or {}) for stream in (probe_data or {}).get('streams', []))

    def get_mp4_track_name_metadata_scan_text(self, file_path):
        container_types = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'udta'}
        names = []

        def walk(handle, start, end, in_track=False):
            pos = start
            while pos + 8 <= end:
                handle.seek(pos)
                header = handle.read(16)
                if len(header) < 8:
                    return
                size = int.from_bytes(header[:4], 'big')
                box_type = header[4:8]
                header_size = 8
                if size == 1:
                    if len(header) < 16:
                        return
                    size = int.from_bytes(header[8:16], 'big')
                    header_size = 16
                elif size == 0:
                    size = end - pos
                if size < header_size or pos + size > end:
                    return
                payload_start = pos + header_size
                payload_end = pos + size
                next_in_track = in_track or box_type == b'trak'
                if box_type == b'name' and in_track:
                    handle.seek(payload_start)
                    value = handle.read(min(payload_end - payload_start, 4096)).decode('utf-8', errors='ignore').strip('\x00')
                    if value:
                        names.append(value)
                elif box_type in container_types:
                    walk(handle, payload_start, payload_end, next_in_track)
                pos = payload_end

        try:
            with open(file_path, 'rb') as handle:
                handle.seek(0, os.SEEK_END)
                walk(handle, 0, handle.tell())
        except Exception as e:
            self.log(f"⚠️ MP4 音轨名称元数据解析失败: {e}")
        return "\n".join(names)

    def get_container_format_name(self, file_path):
        res = self.run_cmd([
            'ffprobe', '-v', 'error', '-show_entries', 'format=format_name', '-of',
            'default=noprint_wrappers=1:nokey=1', file_path
        ], timeout=30)
        return (res.stdout or '').strip() if res and res.returncode == 0 else ''

    def get_metadata_remux_muxer(self, format_name, output_path):
        formats = {part.strip().lower() for part in str(format_name or '').split(',')}
        if 'matroska' in formats or 'webm' in formats:
            return 'matroska'
        return None

    def get_subtitle_streams(self, file_path):
        res = self.run_cmd(
            ['ffprobe', '-v', 'error', '-select_streams', 's', '-show_entries',
             'stream=index,codec_name:stream_disposition=default,forced:stream_tags=language,title,handler_name',
             '-of', 'json', file_path], timeout=30)
        if not res or res.returncode != 0 or not res.stdout:
            return None
        try:
            data = json.loads(res.stdout)
        except Exception as e:
            self.log(f"⚠️ 字幕流解析失败: {e}")
            return None

        streams = []
        for stream in data.get('streams', []):
            index = stream.get('index')
            if index is None:
                continue
            tags = stream.get('tags') or {}
            disposition = stream.get('disposition') or {}
            streams.append({
                'index': str(index),
                'disposition': '+'.join(k for k in ('default', 'forced') if disposition.get(k)) or '0',
                'codec': (stream.get('codec_name') or '').strip().lower(),
                'language': tags.get('language') or '',
                'title': tags.get('title') or '',
                'handler_name': tags.get('handler_name') or ''
            })
        return streams

    def is_text_subtitle_stream(self, stream):
        codec = stream.get('codec') or ''
        return codec not in IMAGE_SUBTITLE_CODECS

    def subtitle_metadata_text(self, stream):
        return "\n".join([
            stream.get('codec') or '',
            stream.get('language') or '',
            stream.get('title') or '',
            stream.get('handler_name') or ''
        ])

    def extract_subtitle_texts(self, source, streams, tmp_dir):
        """一次 ffmpeg 批量按原格式导出文本字幕轨，返回 {idx: (path, fmt, content)}。"""
        if not streams: return {}
        timeout = max(120, min(300, 30 + len(streams) * 5))
        exported = {}
        outputs = {}
        cmd = ['ffmpeg', '-v', 'error', '-y', '-i', source]
        for stream in streams:
            idx = stream['index']
            ext, fmt = SUBTITLE_EXPORT_FORMATS.get(stream.get('codec') or '', ('srt', 'srt'))
            output = os.path.join(tmp_dir, f"sub_{idx}.{ext}")
            outputs[idx] = (output, fmt)
            cmd.extend(['-map', f'0:{idx}', '-f', fmt, output])

        res = self.run_cmd(cmd, timeout=timeout)
        if not res:
            return exported

        for idx, (output, fmt) in outputs.items():
            if not os.path.exists(output):
                continue
            try:
                with open(output, 'r', encoding='utf-8', errors='ignore') as f:
                    exported[idx] = (output, fmt, f.read())
            except Exception as e:
                self.log(f"⚠️ 字幕轨 #{idx} 读取失败: {e}")
        return exported

    def _subtitle_cues(self, lines, fmt):
        """遍历字幕事件，产出 (起始行号, 结束行号, 文本行列表)；ass 的文本行按 \\N 拆分。"""
        if fmt == 'ass':
            for i, line in enumerate(lines):
                if line.lstrip().lower().startswith('dialogue:'):
                    parts = line.split(',', 9)
                    if len(parts) == 10:
                        yield i, i + 1, re.split(r'\\[Nn]', parts[9])
            return
        i = 0
        while i < len(lines):
            if not lines[i].strip():
                i += 1
                continue
            start = i
            while i < len(lines) and lines[i].strip():
                i += 1
            timing = next((j for j in range(start, i) if '-->' in lines[j]), None)
            if timing is not None:
                yield timing + 1, i, lines[timing + 1:i]

    def subtitle_dialogue_text(self, content, fmt):
        lines = content.splitlines()
        return "\n".join(SUBTITLE_TAG_RE.sub('', text)
                         for _, _, texts in self._subtitle_cues(lines, fmt) for text in texts)

    def subtitle_event_scan_text(self, texts):
        """Join all lines of one subtitle event so a keyword split by a line break still matches."""
        return ''.join(SUBTITLE_TAG_RE.sub('', text) for text in texts)

    def find_subtitle_content_keywords(self, content, fmt, keywords):
        """Keywords hit by any subtitle event, matched per event (never across events)."""
        hits = []
        for _, _, texts in self._subtitle_cues(content.splitlines(), fmt):
            for kw in self.find_keywords(self.subtitle_event_scan_text(texts), keywords):
                if kw not in hits:
                    hits.append(kw)
        return hits

    def clean_subtitle_content(self, content, fmt, keywords):
        """删除命中关键词的整条字幕事件，保留其他时段；返回 (新内容, 删除的文本行数)。"""
        lines = content.splitlines()
        removed = 0
        replacements = []
        for start, end, texts in self._subtitle_cues(lines, fmt):
            if not self.find_keywords(self.subtitle_event_scan_text(texts), keywords):
                continue
            removed += len(texts)
            if fmt == 'ass':
                replacements.append((start, end, []))
            else:
                # 连同序号行、时间行及其后空行一起删除。
                cue_start = start - 1
                while cue_start > 0 and lines[cue_start - 1].strip():
                    cue_start -= 1
                replacements.append((cue_start, end + 1, []))
        for start, end, new_lines in reversed(replacements):
            lines[start:end] = new_lines
        return "\n".join(lines) + "\n", removed

    def get_smart_audio_map(self, file_path):
        """返回检测用音轨映射；探测成功但确无音轨时返回 None，探测失败仍退回 0:a:0。"""
        try:
            streams = self.get_audio_streams(file_path)
            if streams == []:
                return None
            if streams:
                streams = [s for s in streams if self.is_copyable_audio_stream(s)]
                if streams and 'flac' in streams[0]['codec'] and len(streams) > 1:
                    second = streams[1]['index']
                    self.log(f"⚠️ 首选音轨为 FLAC，自动切换至 Stream #{second}")
                    return f"0:{second}"
                if streams:
                    return f"0:{streams[0]['index']}"
        except:
            pass
        return "0:a:0"

    def get_media_duration(self, path):
        res = self.run_cmd(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1',
             path], timeout=30)
        try:
            return float(res.stdout.strip()) if res and res.stdout.strip() else 0
        except:
            return 0

    def get_audio_scan_duration(self, path, audio_map):
        """Use the selected audio stream, not subtitle-inflated container duration."""
        selector = audio_map.split(':', 1)[1]
        res = self.run_cmd([
            'ffprobe', '-v', 'error', '-select_streams', selector,
            '-show_entries', 'stream=duration:stream_tags=DURATION', '-of', 'json', path
        ], timeout=30)

        def stream_duration(result):
            if not result or result.returncode != 0:
                return 0
            try:
                streams = json.loads(result.stdout).get('streams', [])
            except (ValueError, TypeError, AttributeError):
                return 0
            for stream in streams:
                for value in (stream.get('duration'), (stream.get('tags') or {}).get('DURATION')):
                    try:
                        seconds = 0.0
                        for part in str(value).split(':'):
                            seconds = seconds * 60 + float(part)
                        if math.isfinite(seconds) and seconds > 0:
                            return seconds
                    except (TypeError, ValueError):
                        continue
            return 0

        duration = stream_duration(res)
        if not duration:
            duration = stream_duration(self.run_cmd([
                'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=duration:stream_tags=DURATION', '-of', 'json', path
            ], timeout=30))
        if not duration:
            duration = self.get_media_duration(path)
        if not math.isfinite(duration) or duration <= 0:
            raise RuntimeError('无法获取有效音频检测时长')
        return duration

    def verify_integrity(self, path):
        if not os.path.exists(path) or os.path.getsize(path) < 1024: return False
        return self.get_media_duration(path) > 0

    def verify_audio_segment(self, path, min_duration=1.0):
        if not os.path.exists(path) or os.path.getsize(path) < 1024:
            return False
        return self.get_media_duration(path) >= min_duration

    def check_keywords(self, text, keywords):
        hit_words = self.find_keywords(text, keywords)
        if hit_words:
            self.log(f"💥 [音频违规] 命中: {', '.join(hit_words)}")
            return True, f"命中: {', '.join(hit_words)}"
        return False, None

    def extract_audio(self, video, start, duration, output, map_arg="0:a:0", min_duration=1.0):
        cmd = ['ffmpeg', '-ss', str(start), '-t', str(duration), '-i', video,
               '-map', map_arg, '-vn', '-acodec', 'pcm_s16le', '-ar', '16000', '-ac', '1', '-y', output]
        res = self.run_cmd(cmd, timeout=120)
        if not res or res.returncode != 0:
            return False
        if not self.verify_audio_segment(output, min_duration=min_duration):
            self.log(f"⚠️ 提取音频无有效时长: {os.path.basename(output)}")
            self.remove_audio_cache(output)
            return False
        return True

    def get_cloud_flac_path(self, audio_path):
        base, _ = os.path.splitext(audio_path)
        return f"{base}_cloud.flac"

    def prepare_cloud_audio(self, audio_path, use_flac=False, quiet=False):
        if not self.verify_audio_segment(audio_path):
            if not quiet:
                self.log("⚠️ ASR 音频无有效时长，跳过云端上传")
            return None, None

        if not use_flac:
            return audio_path, None

        cloud_path = self.get_cloud_flac_path(audio_path)
        try:
            src_size = os.path.getsize(audio_path)
            src_mtime = os.path.getmtime(audio_path)
        except:
            return audio_path, None

        try:
            if (os.path.exists(cloud_path) and self.verify_audio_segment(cloud_path)
                    and os.path.getmtime(cloud_path) >= src_mtime):
                if not quiet:
                    self.log(f"♻️ 复用 FLAC 音频: {os.path.basename(cloud_path)} ({os.path.getsize(cloud_path) / 1048576:.1f}MB)")
                return cloud_path, 'audio/flac'
        except:
            pass

        self.remove_audio_cache(cloud_path)
        cmd = ['ffmpeg', '-i', audio_path, '-vn', '-acodec', 'flac', '-y', cloud_path]
        res = self.run_cmd(cmd, timeout=120)
        try:
            cloud_size = os.path.getsize(cloud_path)
        except:
            cloud_size = 0

        if res and res.returncode == 0 and self.verify_audio_segment(cloud_path):
            if not quiet:
                self.log(f"☁️ ASR 音频源: FLAC 无损 ({src_size / 1048576:.1f}MB -> {cloud_size / 1048576:.1f}MB)")
            return cloud_path, 'audio/flac'

        self.remove_audio_cache(cloud_path)
        if not quiet:
            self.log("⚠️ FLAC 生成失败，回退使用 WAV 音频源")
        return audio_path, None

    def extract_cloud_audio_chunk(self, audio_path, start, duration, output):
        cmd = ['ffmpeg', '-ss', str(start), '-t', str(duration), '-i', audio_path,
               '-vn', '-acodec', 'pcm_s16le', '-ar', '16000', '-ac', '1', '-y', output]
        res = self.run_cmd(cmd, timeout=120)
        min_duration = min(1.0, max(0.2, float(duration) * 0.5))
        if res and res.returncode == 0 and self.verify_audio_segment(output, min_duration=min_duration):
            return True
        self.remove_audio_cache(output, self.get_cloud_flac_path(output))
        return False

    def get_audio_cache_paths(self, task_id, segment_name):
        label = str(segment_name)
        prefix_match = re.match(r'(\d+)', label)
        prefix = prefix_match.group(1) if prefix_match else ''
        if '片头' in label:
            safe_segment = f"{prefix}_head" if prefix else 'head'
        elif '片尾' in label:
            safe_segment = f"{prefix}_tail" if prefix else 'tail'
        elif '中间' in label:
            safe_segment = f"{prefix}_middle" if prefix else 'middle'
        elif '抽样' in label:
            m = re.search(r'(\d+)', label)
            safe_segment = f"{prefix}_sample" if prefix else (f"sample_{m.group(1)}" if m else None)
        elif '全片' in label:
            safe_segment = f"{prefix}_full" if prefix else 'full'
        else:
            safe_segment = None
        safe_segment = safe_segment or re.sub(r'[^a-zA-Z0-9_-]+', '_', label).strip('_')
        if not safe_segment:
            safe_segment = 'segment'
        task_part = str(task_id) if task_id is not None else 'manual'
        base = os.path.join(tempfile.gettempdir(), f"scan_{task_part}_{safe_segment}")
        return f"{base}.wav", f"{base}.json"

    def get_audio_cache_meta(self, video, task, map_arg):
        try:
            size = os.path.getsize(video)
            mtime = int(os.path.getmtime(video))
        except:
            size = 0
            mtime = 0
        return {
            'source': os.path.abspath(video),
            'size': size,
            'mtime': mtime,
            'segment': task.get('name'),
            'start': round(float(task.get('start', 0)), 3),
            'duration': round(float(task.get('duration', 0)), 3),
            'map': map_arg
        }

    def can_reuse_audio_cache(self, audio_path, meta_path, expected_meta, min_duration=1.0):
        if not os.path.exists(audio_path) or not os.path.exists(meta_path):
            return False
        try:
            if not self.verify_audio_segment(audio_path, min_duration=min_duration):
                return False
            with open(meta_path, 'r', encoding='utf-8') as f:
                return json.load(f) == expected_meta
        except:
            return False

    def write_audio_cache_meta(self, meta_path, meta):
        try:
            with open(meta_path, 'w', encoding='utf-8') as f:
                json.dump(meta, f, ensure_ascii=False)
        except:
            pass

    def remove_audio_cache(self, *paths):
        for path in paths:
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except:
                pass

    def clean_transcription(self, text):
        if not text: return ""
        text = re.sub(r'<\|[^|]*\|>', '', text)
        text = re.sub(r'[\U00010000-\U0010ffff]', '', text)
        text = re.sub(r'[🎼♪♫♬♭♮♯😡😔]', '', text)
        return text.strip()

    def extract_local_asr_text(self, output):
        if not output:
            return ""
        lines = [line.strip() for line in str(output).splitlines() if line.strip()]
        filtered = []
        noise_prefixes = ('main:', 'ggml_', 'llama_', 'build:', 'system_info:', 'load_', 'init:', '[sensevoice]')
        for line in lines:
            lower = line.lower()
            if lower.startswith(noise_prefixes):
                continue
            filtered.append(line)
        return "\n".join(filtered or lines).strip()

    def run_local_sensevoice_gguf(self, audio_path, segment_duration):
        paths = get_sensevoice_gguf_paths()
        if not sensevoice_gguf_ready():
            raise RuntimeError("本地 GGUF 模型资源缺失，请在设置页下载")

        timeout = max(300, int(float(segment_duration or 0) * 3) + 120)
        cmd = [paths['binary'], '-m', paths['model'], '--vad', paths['vad'], '-a', audio_path]
        res = self.run_cmd(cmd, timeout=timeout)
        if not res or res.returncode != 0:
            raise RuntimeError("GGUF 推理命令失败")
        text = self.extract_local_asr_text((res.stdout or '') + "\n" + (res.stderr or ''))
        return self.clean_transcription(text)

    def get_retry_attempt_label(self, config):
        try:
            current = int(config.get('current_retry', 1))
            retry_limit = int(config.get('retry_limit', 3))
        except:
            current = 1
            retry_limit = 3
        total = max(1, retry_limit + 1, current)
        return current, total

    def get_audio_segment_len(self, config):
        try:
            fallback = int(float(config.get('audio_len_mid', 360)))
        except:
            fallback = 360
        try:
            return max(1, int(float(config.get('audio_segment_len', fallback))))
        except:
            return max(1, fallback)

    def get_audio_max_segments(self, config):
        try:
            return max(1, min(24, int(float(config.get('audio_max_segments', 8)))))
        except:
            return 8

    def build_audio_scan_tasks(self, duration, config):
        segment_len = self.get_audio_segment_len(config)
        max_segments = self.get_audio_max_segments(config)
        try:
            duration = max(0.0, float(duration or 0))
        except:
            duration = 0.0

        if duration <= 0:
            return [{"start": 0, "duration": segment_len, "name": "片尾"}]

        sample_len = min(float(segment_len), duration)
        dynamic_sample = config.get('audio_double_sample') is True or str(config.get('audio_double_sample')).lower() == 'true'
        if not dynamic_sample:
            tasks = [{"start": max(0.0, duration - sample_len), "duration": sample_len, "name": "片尾"}]
            if duration > segment_len * 3:
                tasks.append({"start": max(0.0, (duration / 2) - (sample_len / 2)), "duration": sample_len, "name": "中间"})
                tasks.append({"start": 0, "duration": sample_len, "name": "片头"})
            return tasks

        if duration <= segment_len * 3:
            return [{"start": 0, "duration": duration, "name": "01全片"}]

        duration_ratio = duration / float(segment_len)
        if duration_ratio <= 4:
            sample_count = 4
        elif duration_ratio <= 5:
            sample_count = 5
        elif duration_ratio <= 7:
            sample_count = 6
        else:
            sample_count = max(7, math.ceil(duration_ratio * 0.8))
        sample_count = max(1, min(max_segments, sample_count))

        max_start = max(0.0, duration - sample_len)
        if sample_count == 1:
            sample_points = [(0, 0.0)]
        else:
            sample_points = [
                (idx, (max_start * idx) / (sample_count - 1))
                for idx in range(sample_count)
            ]
        ordered_points = [sample_points[0]]
        if len(sample_points) > 1:
            ordered_points.append(sample_points[-1])
            ordered_points.extend(sample_points[1:-1])

        tasks = []
        for order_idx, (_, start) in enumerate(ordered_points, 1):
            if order_idx == 1:
                name = "01片头"
            elif order_idx == 2:
                name = "02片尾"
            else:
                name = f"{order_idx:02d}抽样"
            tasks.append({"start": start, "duration": sample_len, "name": name})
        return tasks

    def get_local_model_concurrency(self, config):
        try:
            return max(1, min(8, int(config.get('local_model_concurrency', 2))))
        except:
            return 2

    def begin_local_inference_session(self):
        global local_inference_session_seq
        token = f"{self.task_id or 'task'}-{id(self)}-{time.time()}"
        with local_inference_condition:
            local_inference_session_seq += 1
            local_inference_session_order[token] = local_inference_session_seq
            local_inference_session_waiting[token] = 0
            local_inference_session_active[token] = 0
            local_inference_condition.notify_all()
        return token

    def end_local_inference_session(self, token):
        if not token:
            return
        with local_inference_condition:
            local_inference_session_order.pop(token, None)
            local_inference_session_waiting.pop(token, None)
            local_inference_session_active.pop(token, None)
            local_inference_condition.notify_all()

    def local_inference_session_has_priority(self, token):
        if not token or token not in local_inference_session_order:
            return True
        own_order = local_inference_session_order[token]
        for other_token, order in local_inference_session_order.items():
            if other_token != token and order < own_order and local_inference_session_waiting.get(other_token, 0) > 0:
                return False
        return True

    def acquire_local_inference_slot(self, limit):
        global local_inference_active
        session_token = getattr(self, 'local_inference_session_token', None)
        counted_wait = False
        with local_inference_condition:
            if session_token in local_inference_session_order:
                local_inference_session_waiting[session_token] = local_inference_session_waiting.get(session_token, 0) + 1
                counted_wait = True
            try:
                while local_inference_active >= limit or not self.local_inference_session_has_priority(session_token):
                    if self._stopped:
                        return 0
                    local_inference_condition.wait(timeout=1)
                local_inference_active += 1
                if counted_wait:
                    local_inference_session_waiting[session_token] = max(0, local_inference_session_waiting.get(session_token, 0) - 1)
                    local_inference_session_active[session_token] = local_inference_session_active.get(session_token, 0) + 1
                    counted_wait = False
                return local_inference_active
            finally:
                if counted_wait:
                    local_inference_session_waiting[session_token] = max(0, local_inference_session_waiting.get(session_token, 0) - 1)

    def release_local_inference_slot(self):
        global local_inference_active
        session_token = getattr(self, 'local_inference_session_token', None)
        with local_inference_condition:
            local_inference_active = max(0, local_inference_active - 1)
            if session_token in local_inference_session_active:
                local_inference_session_active[session_token] = max(0, local_inference_session_active.get(session_token, 0) - 1)
            local_inference_condition.notify_all()
            return local_inference_active

    def sanitize_metadata(self, source, meta_keywords):
        if source.lower().endswith('.rmvb'): return
        self.log("🧹 [检测] 检查元数据标签...")
        res_format = self.run_cmd(['ffprobe', '-v', 'error', '-show_entries', 'format_tags', '-of', 'csv=p=0', source],
                                  timeout=30)
        stream_probe = self.get_stream_tags_probe_data(source)
        stream_scan_text = self.get_stream_metadata_scan_text(stream_probe)
        container_format = self.get_container_format_name(source)
        mp4_track_names = ''
        # 仅当 ffprobe 未读出轨道 name 标签时，才直接解析 MP4 trak/udta/name 作为兜底
        if 'mp4' in container_format.split(',') and not self.ffprobe_reports_track_names(stream_probe):
            mp4_track_names = self.get_mp4_track_name_metadata_scan_text(source)
            if mp4_track_names:
                self.log(f"🔎 ffprobe 未读出轨道名称，已从 MP4 原始结构补充 {len(mp4_track_names.splitlines())} 条")

        scan_text = ""
        if res_format and res_format.stdout:
            scan_text += res_format.stdout + "\n"
        if stream_scan_text:
            scan_text += stream_scan_text
        if mp4_track_names:
            scan_text += "\n" + mp4_track_names
        hit_words = self.find_keywords(scan_text, meta_keywords)

        if hit_words:
            self.log(f"🚫 发现敏感标签: {hit_words} -> 执行清洗...")
            dir_name = os.path.dirname(source);
            name, ext = os.path.splitext(os.path.basename(source))
            output = os.path.join(dir_name, f"{name}_clean_meta{ext}")
            output_muxer = self.get_metadata_remux_muxer(container_format, output)
            cmd = ['ffmpeg', '-err_detect', 'ignore_err', '-i', source, '-map', '0:v:0']
            audio_map_args = self.get_safe_audio_map_args(source)
            cmd.extend(audio_map_args)
            cmd.extend(['-map', '0:s?', '-c', 'copy', '-dn', '-ignore_unknown', '-strict', '-2', '-map_metadata', '-1',
                   '-metadata', 'title=', '-metadata', 'comment=',
                   '-metadata', 'description=', '-metadata', 'synopsis=',
                   '-metadata', 'artist=', '-metadata', 'album=', '-metadata', 'copyright='])
            cmd.extend(self.get_stream_metadata_clear_args())
            cmd.extend(self.get_track_label_restore_args(source, audio_map_args, meta_keywords))
            if output_muxer:
                self.log(f"ℹ️ 文件扩展名 {ext} 与实际容器 {container_format} 不一致，按 {output_muxer} 重封装")
                cmd.extend(['-f', output_muxer])
            cmd.extend(['-y', output])
            res = self.run_cmd(cmd, timeout=300)
            if res and res.returncode == 0 and self.verify_integrity(output):
                shutil.move(output, source);
                self.log("✅ 元数据已清洗")
                return True
            else:
                if os.path.exists(output): os.remove(output)
                self.log("⚠️ 元数据清洗失败，保留原文件继续检测")
        return False

    def check_subtitles(self, source, sub_keywords):
        if not sub_keywords: return None
        started_at = time.time()
        self.log(f"📝 [检测] 分析字幕内容...")
        streams = self.get_subtitle_streams(source)
        if not streams: return None

        all_idxs = [stream['index'] for stream in streams]
        dirty_idxs = set()
        image_count = 0

        # Language, title, and handler_name can all be player-facing track
        # labels. A keyword in a label alone is not evidence that its subtitle
        # content is dirty; only matching dialogue events are removed.
        text_streams = []
        for stream in streams:
            if not self.is_text_subtitle_stream(stream):
                image_count += 1
                continue
            text_streams.append(stream)

        self.log(f"ℹ️ 字幕轨 {len(streams)} 条，待扫文本轨 {len(text_streams)} 条，图片轨 {image_count} 条")
        with tempfile.TemporaryDirectory(prefix='subscan_') as tmp_dir:
            exported = self.extract_subtitle_texts(source, text_streams, tmp_dir)
            cleaned = {}
            for stream in text_streams:
                idx = stream['index']
                if idx not in exported:
                    continue
                path, fmt, content = exported[idx]
                hit_words = self.find_subtitle_content_keywords(content, fmt, sub_keywords)
                if not hit_words:
                    continue
                self.log(f"🚫 字幕轨 #{idx} 内容命中: {', '.join(hit_words)}")
                new_content, removed = self.clean_subtitle_content(content, fmt, sub_keywords)
                remaining = sum(1 for _, _, texts in self._subtitle_cues(new_content.splitlines(), fmt)
                                if self.subtitle_event_scan_text(texts).strip())
                if removed and remaining:
                    clean_path = os.path.join(tmp_dir, f"clean_{os.path.basename(path)}")
                    with open(clean_path, 'w', encoding='utf-8') as f:
                        f.write(new_content)
                    cleaned[idx] = clean_path
                    self.log(f"✂️ 字幕轨 #{idx} 剔除命中事件（共 {removed} 行文本），保留该轨")
                else:
                    # Detection and cleaning share the same per-event rule, so a hit
                    # always removes at least one event; an empty result means the
                    # track contained nothing but ad events.
                    total_events = sum(1 for _ in self._subtitle_cues(content.splitlines(), fmt))
                    self.log(f"🗑️ 字幕轨 #{idx} 仅含广告（{total_events} 条事件全部命中），整轨剔除")
                    dirty_idxs.add(idx)

            self.log(f"⏱️ 字幕分析完成: {len(streams)}轨/命中{len(dirty_idxs) + len(cleaned)}轨，"
                     f"用时 {time.time() - started_at:.1f}s")
            if not dirty_idxs and not cleaned:
                return None

            remux_started_at = time.time()
            self.log(f"🧹 清洗字幕: 修改 {len(cleaned)} 轨，删除 {len(dirty_idxs)} 轨...")
            dir_name = os.path.dirname(source)
            name, ext = os.path.splitext(os.path.basename(source))
            output = os.path.join(dir_name, f"{name}_clean{ext}")
            cmd = ['ffmpeg', '-err_detect', 'ignore_err', '-i', source]
            clean_inputs = {}
            for idx, clean_path in cleaned.items():
                clean_inputs[idx] = len(clean_inputs) + 1
                cmd.extend(['-i', clean_path])
            cmd.extend(['-map', '0:v:0'])
            audio_map_args = self.get_safe_audio_map_args(source)
            cmd.extend(audio_map_args)
            # Any per-stream -map_metadata disables ffmpeg's default per-stream
            # metadata copy for ALL streams, so map every output stream explicitly;
            # otherwise untouched tracks lose their language/title labels.
            stream_args = ['-map_metadata', '0', '-map_metadata:s:v:0', '0:s:v:0']
            audio_indexes = [arg.split(':', 1)[1] for arg in audio_map_args[1::2]
                             if re.fullmatch(r'0:\d+', arg)]
            if audio_indexes:
                for out_index, src_index in enumerate(audio_indexes):
                    stream_args.extend([f'-map_metadata:s:a:{out_index}', f'0:s:{src_index}'])
            else:
                for out_index, src_index in enumerate(
                        idx for idx, info in self.get_track_label_tags(source).items() if info['type'] == 'audio'):
                    stream_args.extend([f'-map_metadata:s:a:{out_index}', f'0:s:{src_index}'])
            sub_out = 0
            for stream in streams:
                idx = stream['index']
                if idx in dirty_idxs:
                    continue
                stream_args.extend([f'-map_metadata:s:s:{sub_out}', f'0:s:{idx}'])
                if idx in clean_inputs:
                    cmd.extend(['-map', f'{clean_inputs[idx]}:0'])
                    stream_args.extend([f'-disposition:s:{sub_out}', stream.get('disposition') or '0'])
                    if ext.lower() in MOV_TEXT_EXTENSIONS:
                        stream_args.extend([f'-c:s:{sub_out}', 'mov_text'])
                else:
                    cmd.extend(['-map', f'0:{idx}'])
                sub_out += 1
            cmd.extend(['-c', 'copy'])
            cmd.extend(stream_args)
            cmd.extend(['-dn', '-ignore_unknown', '-y', output])
            res = self.run_cmd(cmd, timeout=300)
            if res and res.returncode == 0 and self.verify_integrity(output):
                os.remove(source)
                self.log(f"✅ 字幕清洗完成，用时 {time.time() - remux_started_at:.1f}s")
                return output
            if os.path.exists(output): os.remove(output)
        return None

    def scan_one_audio_task(self, file_path, task_id, audio_map, audio_keywords, enable_local, config, task):
        try:
            CLOUD_MAX_DURATION = max(0, int(config.get('cloud_asr_max_duration', 60)))
        except:
            CLOUD_MAX_DURATION = 60

        if self._stopped:
            return {"status": "cancelled"}

        temp_audio, temp_meta = self.get_audio_cache_paths(task_id, task['name'])
        min_audio_duration = min(5.0, max(1.0, float(task['duration']) * 0.05))
        extract_tasks = [task]
        if '片尾' in str(task['name']) and task['start'] > 0:
            fallback_start = max(0, task['start'] - task['duration'])
            if fallback_start < task['start']:
                fallback_task = dict(task)
                fallback_task['start'] = fallback_start
                extract_tasks.append(fallback_task)

        cache_meta = None
        reused = False
        for cache_idx, cache_task in enumerate(extract_tasks):
            candidate_meta = self.get_audio_cache_meta(file_path, cache_task, audio_map)
            if self.can_reuse_audio_cache(temp_audio, temp_meta, candidate_meta, min_duration=min_audio_duration):
                cache_meta = candidate_meta
                reused = True
                if cache_idx > 0:
                    self.log(f"♻️ 复用回退音频 [{task['name']}]: {os.path.basename(temp_audio)}")
                else:
                    self.log(f"♻️ 复用音频 [{task['name']}]: {os.path.basename(temp_audio)}")
                break

        if not reused:
            cache_meta = self.get_audio_cache_meta(file_path, task, audio_map)
            self.remove_audio_cache(temp_audio, temp_meta, self.get_cloud_flac_path(temp_audio))

            extracted = False
            for extract_idx, extract_task in enumerate(extract_tasks):
                if extract_idx > 0:
                    self.remove_audio_cache(temp_audio, self.get_cloud_flac_path(temp_audio))
                    self.log(f"↩️ 音频片尾为空，向前重试: {extract_task['start']:.1f}s - {extract_task['duration']}s")
                else:
                    self.log(f"✂️ 提取音频 [{task['name']}]: {extract_task['start']:.1f}s - {extract_task['duration']}s")

                if self.extract_audio(file_path, extract_task['start'], extract_task['duration'], temp_audio,
                                      map_arg=audio_map, min_duration=min_audio_duration):
                    cache_meta = self.get_audio_cache_meta(file_path, extract_task, audio_map)
                    extracted = True
                    break

            if not extracted:
                self.remove_audio_cache(temp_audio, temp_meta, self.get_cloud_flac_path(temp_audio))
                if self._stopped:
                    return {"status": "cancelled"}
                raise RuntimeError(f"音频提取失败: {task['name']}")
            self.write_audio_cache_meta(temp_meta, cache_meta)

        cloud_success = False
        cloud_audio = None
        cloud_artifacts = []
        cloud_chunked = False
        try:
            if not config.get('enable_cloud_asr', True):
                self.log("☁️ 云端 API 已停用，跳过云端识别")
            else:
                upload_timeout = self.get_positive_int_config(config, 'cloud_asr_upload_timeout', 20)
                read_timeout_key = 'cloud_asr_long_read_timeout' if task['duration'] >= 450 else 'cloud_asr_read_timeout'
                read_timeout_default = 180 if task['duration'] >= 450 else 120
                read_timeout = self.get_positive_int_config(config, read_timeout_key, read_timeout_default)
                data = {"model": config.get('api_model'), "language": "zh", "response_format": "json"}
                api_keys = self.get_cloud_api_keys(config)
                cloud_global_limit, cloud_per_key_limit, cloud_effective_limit = self.resolve_cloud_asr_limits(config, api_keys)
                if cloud_effective_limit < cloud_global_limit:
                    self.log(
                        f"⚙️ 云端并发自适应: 全局上限 {cloud_global_limit} 超过 Key 池容量 "
                        f"({len(api_keys)}Key x 单Key{cloud_per_key_limit}={cloud_effective_limit})，本次按 {cloud_effective_limit} 执行"
                    )
                cloud_global_limit = cloud_effective_limit

                def submit_cloud_audio(source_audio, label=None, log_request=True):
                    nonlocal cloud_audio
                    runtime_config = self.get_runtime_cloud_asr_config(config)
                    cloud_proxies = self.get_cloud_asr_proxies(runtime_config)
                    cloud_audio, cloud_mime = self.prepare_cloud_audio(source_audio, config.get('asr_use_flac'), quiet=not log_request)
                    if not cloud_audio:
                        raise RuntimeError("ASR 音频无有效时长")
                    if cloud_audio != source_audio:
                        cloud_artifacts.append(cloud_audio)
                    cloud_size = os.path.getsize(cloud_audio) if os.path.exists(cloud_audio) else 0
                    source_type = 'FLAC' if cloud_mime else 'WAV'
                    label_text = f" [{label}]" if label else ""
                    if log_request:
                        if cloud_proxies:
                            self.log("☁️ 云端音频上传代理已启用")
                        self.log(f"☁️ 云端识别中{label_text}... (source={source_type}, timeout=上传{upload_timeout}s/识别{read_timeout}s, size={cloud_size / 1048576:.1f}MB)")
                    api_key = self.acquire_cloud_asr_slot(api_keys, cloud_global_limit, cloud_per_key_limit)
                    if not api_key:
                        raise RuntimeError("云端识别已停止")
                    try:
                        headers = {"Authorization": f"Bearer {api_key}"}
                        with open(cloud_audio, "rb") as f:
                            if cloud_mime:
                                files = {"file": (os.path.basename(cloud_audio), f, cloud_mime)}
                            else:
                                files = {"file": f}
                            return requests.post(config.get('api_url'), headers=headers, files=files, data=data,
                                                 timeout=(upload_timeout, read_timeout), proxies=cloud_proxies)
                    finally:
                        self.release_cloud_asr_slot(api_key)

                actual_audio_duration = self.get_media_duration(temp_audio) or float(task['duration'])
                if CLOUD_MAX_DURATION and actual_audio_duration > CLOUD_MAX_DURATION:
                    cloud_chunked = True
                    chunks = []
                    chunk_start = 0.0
                    chunk_overlap = min(type(self).CLOUD_ASR_CHUNK_OVERLAP, max(0.0, float(CLOUD_MAX_DURATION) - 1.0))
                    chunk_step = max(1.0, float(CLOUD_MAX_DURATION) - chunk_overlap)
                    while chunk_start < actual_audio_duration - 0.5:
                        chunk_duration = min(float(CLOUD_MAX_DURATION), actual_audio_duration - chunk_start)
                        if chunk_duration < 1.0 and chunks:
                            break
                        chunks.append((chunk_start, chunk_duration))
                        chunk_start += chunk_step

                    self.log(f"☁️ 云端切块识别 [{task['name']}]: {actual_audio_duration:.1f}s -> {len(chunks)}块，每块≤{CLOUD_MAX_DURATION}s，重叠{chunk_overlap:.0f}s")
                    chunk_statuses = []
                    chunk_base, _ = os.path.splitext(temp_audio)
                    for chunk_idx, (chunk_start, chunk_duration) in enumerate(chunks, 1):
                        chunk_audio = f"{chunk_base}_cloud_part{chunk_idx:02d}.wav"
                        chunk_flac = self.get_cloud_flac_path(chunk_audio)
                        cloud_artifacts.extend([chunk_audio, chunk_flac])
                        self.remove_audio_cache(chunk_audio, chunk_flac)
                        if not self.extract_cloud_audio_chunk(temp_audio, chunk_start, chunk_duration, chunk_audio):
                            chunk_statuses.append(f"{chunk_idx}/{len(chunks)}提取失败")
                            self.log(f"⚠️ 云端切块失败 [{task['name']}]: {' '.join(chunk_statuses)}")
                            raise RuntimeError(f"云端切块音频提取失败: {chunk_idx}/{len(chunks)}")
                        resp = submit_cloud_audio(chunk_audio, f"{task['name']} {chunk_idx}/{len(chunks)}", log_request=False)
                        if resp.status_code != 200:
                            c, m = self.get_retry_attempt_label(config)
                            chunk_statuses.append(f"{chunk_idx}/{len(chunks)}×{resp.status_code}")
                            self.log(f"⚠️ 云端切块失败 [{task['name']}] (第{c}/{m}次): {' '.join(chunk_statuses)}")
                            cloud_success = False
                            break

                        text = self.clean_transcription(resp.json().get('text', ''))
                        hit, reason = self.check_keywords(text, audio_keywords)
                        if hit:
                            hit_text = text or '<空>'
                            chunk_statuses.append(f"{chunk_idx}/{len(chunks)} 命中 {hit_text}")
                            self.log(f"☁️ 云端切块命中 [{task['name']}]: {' '.join(chunk_statuses)}")
                            self.log(f"☁️ [违规] 段 {task['name']} 块 {chunk_idx}/{len(chunks)} 内容: {text}")
                            self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                            return {"status": "dirty", "reason": reason, "segment": task['name']}
                        if config.get('detailed_mode'):
                            chunk_text = text or '<空>'
                            chunk_statuses.append(f"{chunk_idx}/{len(chunks)} {chunk_text}")
                        else:
                            chunk_statuses.append(f"{chunk_idx}/{len(chunks)}✓")
                    else:
                        cloud_success = True
                    if cloud_success:
                        self.log(f"✅ 云端切块识别通过 [{task['name']}]: {' '.join(chunk_statuses)}")
                else:
                    resp = submit_cloud_audio(temp_audio, task['name'])
                    if resp.status_code == 200:
                        text = self.clean_transcription(resp.json().get('text', ''))
                        hit, reason = self.check_keywords(text, audio_keywords)
                        if hit:
                            self.log(f"☁️ [违规] 段 {task['name']} 内容: {text}")
                            self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                            return {"status": "dirty", "reason": reason, "segment": task['name']}

                        if config.get('detailed_mode'):
                            self.log(f"✅ [通过] 段 {task['name']} 内容: {text}")
                        else:
                            self.log(f"✅ 云端识别通过 [{task['name']}]")
                        cloud_success = True
                    else:
                        c, m = self.get_retry_attempt_label(config)
                        self.log(f"⚠️ 云端 API 报错 [{task['name']}] (第{c}/{m}次): {resp.status_code}")

        except Exception as e:
            cloud_success = False
            c, m = self.get_retry_attempt_label(config)
            self.log(f"⚠️ 云端连接异常 [{task['name']}] (第{c}/{m}次): {str(e)}")

        if not cloud_success:
            if self._stopped:
                return {"status": "cancelled"}
            if cloud_chunked:
                self.remove_audio_cache(cloud_audio, *cloud_artifacts)

            if not enable_local:
                if not config.get('enable_cloud_asr', True):
                    self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                    raise RuntimeError("云端 API 已停用且本地模型未启用")
                try:
                    has_retry = int(config.get('current_retry', 1)) <= int(config.get('retry_limit', 3))
                except:
                    has_retry = True
                if has_retry:
                    self.log(f"♻️ 保留音频供重试复用: {task['name']}")
                else:
                    self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                raise RuntimeError(f"云端失败且策略限制本地模型 -> 请求重排队")

            local_limit = self.get_local_model_concurrency(config)
            self.log(f"⏳ 等待本地模型资源槽... (并发上限 {local_limit})")
            active_slots = self.acquire_local_inference_slot(local_limit)
            if not active_slots:
                return {"status": "cancelled"}
            try:
                if self._stopped:
                    return {"status": "cancelled"}

                self.log(f"🔒 获得本地模型资源槽 ({active_slots}/{local_limit})，本地 GGUF 推理中...")
                self.drop_caches()

                try:
                    st = time.time();
                    text = self.run_local_sensevoice_gguf(temp_audio, task['duration'])
                    dur = time.time() - st

                    hit, reason = self.check_keywords(text, audio_keywords)
                    if hit:
                        self.log(f"🏠 [违规] 本地内容: {text}")
                        self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                        return {"status": "dirty", "reason": f"本地拦截: {reason}", "segment": task['name']}

                    if config.get('detailed_mode'):
                        self.log(f"✅ [通过] 本地内容: {text or '<空>'}")
                    elif not text:
                        self.log(f"✅ 本地识别无文本，按无关键词通过 ({dur:.1f}s)")
                    else:
                        self.log(f"✅ 本地识别通过 ({dur:.1f}s)")

                except Exception as e:
                    self.log(f"❌ 本地模型崩溃: {e}")
                    self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
                    raise RuntimeError(f"本地模型失败: {e}")
            finally:
                self.drop_caches()
                remaining_slots = self.release_local_inference_slot()
                self.log(f"🧹 [系统] 本地 GGUF 推理资源已释放 (运行中 {remaining_slots}/{local_limit})")

        self.remove_audio_cache(temp_audio, temp_meta, cloud_audio, *cloud_artifacts)
        return {"status": "passed", "segment": task['name']}

    def run_audio_pending_tasks(self, file_path, task_id, audio_map, audio_keywords, enable_local, config,
                                pending, completed, total_segments, progress_pct, checkpoint_cb):
        if config.get('enable_cloud_asr', True):
            # Spawning more segment workers than the key pool can serve only
            # parks them on the slot condition, so use the adaptive ceiling.
            _, _, worker_limit = self.resolve_cloud_asr_limits(config, self.get_cloud_api_keys(config))
        elif enable_local:
            worker_limit = self.get_local_model_concurrency(config)
        else:
            worker_limit = 1
        worker_limit = max(1, min(len(pending), int(worker_limit or 1)))

        def mark_passed(seg_name):
            nonlocal completed
            if checkpoint_cb:
                checkpoint_cb(seg_name, 'passed')
            completed += 1
            self.log(f"🚦 音频段绿灯: {seg_name} ({completed}/{total_segments})")
            self.prog_cb(progress_pct(completed), "检测进行中", "")

        def mark_failed(seg_name, reason):
            if checkpoint_cb:
                checkpoint_cb(seg_name, 'failed', reason)
            self.log(f"🟥 音频段红灯: {seg_name} -> {reason}")

        if worker_limit <= 1:
            for _, task in pending:
                if self._stopped:
                    return False, None
                try:
                    result = self.scan_one_audio_task(file_path, task_id, audio_map, audio_keywords, enable_local, config, task)
                except Exception as e:
                    mark_failed(task['name'], str(e))
                    raise
                if result.get('status') == 'cancelled':
                    return False, None
                if result.get('status') == 'dirty':
                    return True, result.get('reason')
                mark_passed(task['name'])
            return False, None

        self.log(f"🚦 同任务音频并发: {len(pending)}段待测，最多{worker_limit}段同时识别；全部绿灯后通过")
        log_queue = queue.Queue()

        def flush_child_logs():
            while True:
                try:
                    self.log_cb(log_queue.get_nowait())
                except queue.Empty:
                    break

        def run_child(task):
            child = ScannerCore(logger_callback=lambda msg: log_queue.put(msg), task_id=self.task_id,
                                root_dir_name=self.root_dir_name, rclone_remote=self.rclone_remote,
                                config_refresh_callback=self.config_refresh_callback)
            child.prog_cb = lambda p, s, e: None
            child.cloud_asr_session_token = self.cloud_asr_session_token
            child.local_inference_session_token = self.local_inference_session_token
            self._register_child_core(child)
            try:
                if self._stopped:
                    child.stop()
                    return {"status": "cancelled", "segment": task['name']}
                return child.scan_one_audio_task(file_path, task_id, audio_map, audio_keywords, enable_local, config, task)
            finally:
                self._unregister_child_core(child)

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=worker_limit)
        future_map = {}
        try:
            for _, task in pending:
                future_map[executor.submit(run_child, task)] = task

            first_error = None
            dirty_result = None
            while future_map:
                done, _ = concurrent.futures.wait(
                    future_map.keys(), timeout=0.5, return_when=concurrent.futures.FIRST_COMPLETED
                )
                flush_child_logs()
                if self._stopped:
                    for future in future_map:
                        future.cancel()
                    return False, None
                if not done:
                    continue

                for future in done:
                    task = future_map.pop(future)
                    try:
                        result = future.result()
                    except Exception as e:
                        first_error = first_error or e
                        mark_failed(task['name'], str(e))
                        self.log(f"⚠️ 音频段失败: {task['name']} -> {e}")
                        continue

                    if result.get('status') == 'cancelled':
                        return False, None
                    if result.get('status') == 'dirty':
                        dirty_result = dirty_result or result
                        self.log(f"🚫 音频段命中: {result.get('segment') or task['name']}")
                        continue
                    mark_passed(result.get('segment') or task['name'])

                if dirty_result:
                    for future in future_map:
                        future.cancel()
                    with self._child_lock:
                        children = list(self._child_cores)
                    for child in children:
                        child.stop()
                    concurrent.futures.wait(future_map.keys())
                    flush_child_logs()
                    return True, dirty_result.get('reason')

            flush_child_logs()
            if first_error:
                raise first_error
            return False, None
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
            flush_child_logs()

    def scan_audio_cloud_fallback_local(self, file_path, duration, task_id, audio_map, audio_keywords, enable_local,
                                        config, passed_segments=None, checkpoint_cb=None, audio_plan_cb=None):
        tasks = self.build_audio_scan_tasks(duration, config)
        if audio_plan_cb:
            stat = os.stat(file_path)
            plan = {'path': os.path.abspath(file_path), 'size': stat.st_size,
                    'mtime_ns': stat.st_mtime_ns, 'audio_map': audio_map, 'tasks': tasks}
            passed_segments = audio_plan_cb(plan)
        segment_len = self.get_audio_segment_len(config)
        max_segments = self.get_audio_max_segments(config)
        dynamic_sample = config.get('audio_double_sample') is True or str(config.get('audio_double_sample')).lower() == 'true'
        if dynamic_sample:
            names = " -> ".join(task['name'] for task in tasks)
            if len(tasks) == 1 and '全片' in tasks[0]['name']:
                self.log(f"🎚️ 动态抽样开启: 全片 {tasks[0]['duration']:.0f}s，片段长度 {segment_len}s")
            else:
                self.log(f"🎚️ 动态抽样开启: {len(tasks)}段 x {segment_len}s，最大{max_segments}段，顺序 {names}")

        audio_progress_base = 50
        audio_progress_span = 45
        total_segments = max(1, len(tasks))
        passed_set = set(passed_segments or [])
        completed = 0
        pending = []

        def progress_pct(done_count):
            return int(audio_progress_base + (done_count * audio_progress_span / total_segments))

        for idx, task in enumerate(tasks):
            if task['name'] in passed_set:
                completed += 1
                self.log(f"⏭️ [断点] 跳过: {task['name']}")
                self.prog_cb(progress_pct(completed), f"跳过: {task['name']}", "")
            else:
                pending.append((idx, task))

        if not pending:
            return False, None

        session_token = None
        local_session_token = None
        previous_token = self.cloud_asr_session_token
        previous_local_token = self.local_inference_session_token
        if config.get('enable_cloud_asr', True):
            session_token = self.begin_cloud_asr_session()
            self.cloud_asr_session_token = session_token
            self.log(f"🎧 云端音频优先会话已建立: {len(pending)}段待测；先进入音频检测的任务优先使用 API 槽")
        if enable_local:
            local_session_token = self.begin_local_inference_session()
            self.local_inference_session_token = local_session_token
            self.log(f"🎧 本地模型优先会话已建立: {len(pending)}段待测；先进入音频检测的任务优先使用本地槽")
        try:
            return self.run_audio_pending_tasks(
                file_path, task_id, audio_map, audio_keywords, enable_local, config,
                pending, completed, total_segments, progress_pct, checkpoint_cb
            )
        finally:
            if session_token:
                self.end_cloud_asr_session(session_token)
            if local_session_token:
                self.end_local_inference_session(local_session_token)
            self.cloud_asr_session_token = previous_token
            self.local_inference_session_token = previous_local_token

    def process_file(self, file_path, config, keywords_config, passed_segments=None, checkpoint_cb=None,
                     rename_cb=None, audio_plan_cb=None):
        if self._stopped: return {"status": "cancelled"}
        try:
            if config.get('direct_upload'):
                self.log("⏩ 直传模式")
                return {"status": "ready_to_upload"}
            if not os.path.exists(file_path):
                return {"status": "error", "msg": "文件不存在"}

            current_path = file_path

            _, ext = os.path.splitext(current_path)
            if ext.lower() not in VIDEO_EXTENSIONS:
                self.log(f"⏩ 非视频文件 ({ext}) -> 跳过检测，直接上传")
                return {"status": "ready_to_upload"}

            if self._stopped: return {"status": "cancelled"}
            if config.get('sanitize_metadata'): self.sanitize_metadata(current_path, keywords_config.get('meta', []))
            self.prog_cb(10, "元数据处理完毕", "")

            if self._stopped: return {"status": "cancelled"}
            if config.get('check_subtitles'):
                new_path = self.check_subtitles(current_path, keywords_config.get('subtitle', []))
                if new_path:
                    current_path = new_path
                    if rename_cb: rename_cb(current_path)
            self.prog_cb(30, "字幕处理完毕", "")

            if self._stopped: return {"status": "cancelled"}
            if config.get('check_audio'):
                self.drop_caches();
                self.log("🔍 准备音频检测...");
                self.prog_cb(40, "准备音频检测", "")
                map_arg = self.get_smart_audio_map(current_path)
                if map_arg is None:
                    msg = "文件无音轨，请更换片源"
                    self.log(f"❌ {msg}")
                    return {"status": "error", "msg": msg, "retryable": False}
                duration = self.get_audio_scan_duration(current_path, map_arg)
                if duration > 0:
                    hit, reason = self.scan_audio_cloud_fallback_local(
                        current_path, duration, self.task_id, map_arg,
                        keywords_config.get('audio', []),
                        config.get('enable_local_model', True),
                        config,
                        passed_segments=passed_segments,
                        checkpoint_cb=checkpoint_cb,
                        audio_plan_cb=audio_plan_cb
                    )

                    if self._stopped:
                        self.log("🛑 检测过程已中断")
                        return {"status": "cancelled"}

                    if hit: return {"status": "dirty", "msg": reason}

            if self._stopped:
                self.log("🛑 最终阶段收到停止指令")
                return {"status": "cancelled"}

            self.log("✅ 全流程通过")
            self.prog_cb(100, "检测完成", "")
            return {"status": "ready_to_upload", "new_filepath": current_path if current_path != file_path else None}

        except Exception as e:
            err_str = str(e)
            if "请求重排队" in err_str:
                self.log(f"⚠️ {err_str}")
            else:
                self.log(f"❌ 流程中断: {e}")
            return {"status": "error", "msg": err_str}

    UPLOAD_WATCHDOG_MIN_FILE_SIZE = 500 * 1024 * 1024
    UPLOAD_WATCHDOG_MIN_SPEED = 3 * 1024 * 1024
    UPLOAD_WATCHDOG_GRACE_SECONDS = 35
    UPLOAD_WATCHDOG_MAX_RETRIES = 3
    upload_slow_restart_enabled = True
    # 网盘账号上传额度/存储空间用尽（如 Google Drive 每日 750GB 上传上限）
    UPLOAD_LIMIT_RE = re.compile(
        r'upload ?limit|userRateLimitExceeded|user rate limit exceeded|storageQuotaExceeded|storage quota|'
        r'teamDriveFileLimitExceeded|dailyLimitExceeded|quotaExceeded|quotaLimitReached|insufficient ?storage',
        re.IGNORECASE)

    @classmethod
    def can_retry_slow_upload(cls, retry_count):
        return retry_count < cls.UPLOAD_WATCHDOG_MAX_RETRIES

    def get_upload_rclone_cmd(self, local_path, remote_path):
        return [
            'rclone', 'moveto', local_path, remote_path,
            '--use-json-log', '--stats', '1s', '-v', '--ignore-size', '--no-traverse',
            '--drive-chunk-size', '128M',
            '--timeout', '60s', '--low-level-retries', '20', '--drive-stop-on-upload-limit'
        ]

    @classmethod
    def should_restart_slow_upload(cls, file_size, speed_bytes, low_speed_started_at, now=None):
        if file_size < cls.UPLOAD_WATCHDOG_MIN_FILE_SIZE or speed_bytes >= cls.UPLOAD_WATCHDOG_MIN_SPEED:
            return False
        if low_speed_started_at is None:
            return False
        return (time.monotonic() if now is None else now) - low_speed_started_at >= cls.UPLOAD_WATCHDOG_GRACE_SECONDS

    @classmethod
    def is_upload_limit_error(cls, message):
        return bool(cls.UPLOAD_LIMIT_RE.search(str(message or '')))

    def upload_with_progress(self, local_path, remote_path=None):
        self.upload_restart_requested = False
        self.upload_limit_hit = False
        if self._stopped: return False
        if not remote_path:
            filename = os.path.basename(local_path)
            parent_dir = os.path.dirname(local_path)
            folder_name = os.path.basename(parent_dir)
            remote_prefix = self.rclone_remote if (folder_name == self.root_dir_name or not folder_name) else folder_name
            remote_path = f"{remote_prefix}:{filename}"

        self.log(f"☁️ 上传: {remote_path}")
        cmd = self.get_upload_rclone_cmd(local_path, remote_path)
        file_size = os.path.getsize(local_path)
        low_speed_started_at = None

        try:
            self.current_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                                 encoding='utf-8', errors='ignore', **self._popen_group_kwargs())
            while True:
                if self._stopped:
                    self._kill_current_proc()
                    return False
                line = self.current_proc.stderr.readline()
                if not line and self.current_proc.poll() is not None:
                    break
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                level = str(data.get('level', '')).lower()
                message = str(data.get('msg', '')).strip()
                if level in ('warning', 'error') and message:
                    self.log(f"rclone {level}: {message}")
                    if self.is_upload_limit_error(message):
                        self.upload_limit_hit = True

                if 'stats' not in data:
                    continue
                st = data['stats']
                trans = st.get('transferring', [{}])[0]
                transferred = trans.get('bytes', 0)
                transfer_size = trans.get('size', file_size) or file_size
                pct = int((transferred / max(1, transfer_size)) * 100)
                speed_bytes = float(st.get('speed', 0) or 0)
                now = time.monotonic()
                if (self.upload_slow_restart_enabled and file_size >= self.UPLOAD_WATCHDOG_MIN_FILE_SIZE
                        and speed_bytes < self.UPLOAD_WATCHDOG_MIN_SPEED):
                    low_speed_started_at = low_speed_started_at or now
                    if self.should_restart_slow_upload(file_size, speed_bytes, low_speed_started_at, now):
                        self.upload_restart_requested = True
                        self.log(
                            f"⚠️ 上传持续低速 {speed_bytes / 1048576:.2f} MB/s 已达 "
                            f"{self.UPLOAD_WATCHDOG_GRACE_SECONDS}s，自动重试上传"
                        )
                        self._kill_current_proc()
                        return False
                else:
                    low_speed_started_at = None

                eta_val = int(st.get('eta', 0) or 0)
                if eta_val > 60:
                    h = eta_val // 3600
                    m = (eta_val % 3600) // 60
                    s = eta_val % 60
                    eta_str = f"{h}h {m}m {s}s" if h > 0 else f"{m}m {s}s"
                else:
                    eta_str = f"{eta_val}s"
                self.prog_cb(pct, f"{speed_bytes / 1048576:.1f} MB/s", eta_str)
            return self.current_proc.returncode == 0
        except Exception as e:
            self.log(f"上传出错: {e}")
            return False
        finally:
            self.current_proc = None
