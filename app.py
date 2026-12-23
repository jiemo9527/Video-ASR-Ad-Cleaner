import os
import json
import shutil
import subprocess
import sys
import threading
import queue
import secrets
import time
import random
import re
import socket
import ipaddress
import concurrent.futures
import contextlib
import requests
from datetime import datetime, timedelta
from flask import Flask, request, jsonify, render_template, redirect, url_for
from flask_login import LoginManager, login_user, login_required, logout_user, current_user
from werkzeug.security import check_password_hash, generate_password_hash
from database import db, Task, Config, Keyword, User
from core_logic import (ScannerCore, sensevoice_gguf_ready, VIDEO_EXTENSIONS, deduplicate_keyword_values,
                        normalize_keyword_identity, DISCARD_DOWNLOAD_EXTENSIONS, is_discarded_download_name,
                        is_subtitle_download_name,
                        system_log_backend, read_system_log_tail, clear_system_log_file)
from urllib.parse import unquote, urlsplit
from sqlalchemy import text
from monitor import monitor_login_return, register_monitor

app = Flask(__name__)
APP_ROOT = os.path.dirname(os.path.abspath(__file__))
def resolve_aria2_config_path(env=None):
    """Locate aria2.conf: an explicit file path wins, then the installer's config dir."""
    env = os.environ if env is None else env
    path = (env.get('SCANNER_ARIA2_CONFIG_PATH') or '').strip()
    if path:
        return path
    config_dir = (env.get('SCANNER_ARIA2_CONFIG_DIR') or '').strip()
    if config_dir:
        # install.sh writes SCANNER_ARIA2_CONFIG_DIR to scanner.env (a non-default dir when /root/.aria2c is taken)
        return os.path.join(config_dir, 'aria2.conf')
    return '/root/.aria2c/aria2.conf'


ARIA2_CONFIG_PATH = resolve_aria2_config_path()
PROJECT_URL = 'https://github.com/jiemo9527/Video-ASR-Ad-Cleaner'
# Settings that no longer exist; removed from the DB at startup.
LEGACY_CONFIG_KEYS = ('downloader_ui',)

# ================= 🔐 Session 密钥持久化 =================
secret_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.flask_secret')
if os.path.exists(secret_file):
    try:
        with open(secret_file, 'rb') as f:
            app.secret_key = f.read()
    except:
        app.secret_key = os.urandom(24)
else:
    new_key = os.urandom(24)
    try:
        with open(secret_file, 'wb') as f:
            f.write(new_key)
    except:
        pass
    app.secret_key = new_key
app.permanent_session_lifetime = timedelta(days=30)

# ================= 🔧 基础配置 =================
# SCANNER_DATABASE_URI lets tests point at a scratch DB. It must be read here,
# before db.init_app() binds the engine; assigning app.config afterwards is too
# late and silently keeps using the production database.
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('SCANNER_DATABASE_URI', 'sqlite:///tasks.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

APP_VERSION = os.environ.get('APP_VERSION', 'v20261223')

login_manager = LoginManager(app)
login_manager.login_view = 'login'


class FrontQueue(queue.Queue):
    def put_front(self, item, block=True, timeout=None):
        with self.not_full:
            if self.maxsize > 0:
                if not block:
                    if self._qsize() >= self.maxsize:
                        raise queue.Full
                elif timeout is None:
                    while self._qsize() >= self.maxsize:
                        self.not_full.wait()
                elif timeout < 0:
                    raise ValueError("'timeout' must be a non-negative number")
                else:
                    endtime = time.time() + timeout
                    while self._qsize() >= self.maxsize:
                        remaining = endtime - time.time()
                        if remaining <= 0.0:
                            raise queue.Full
                        self.not_full.wait(remaining)
            self.queue.appendleft(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()

    def move_to_front(self, item):
        """把已经排队的元素提到队首，不改变未完成计数。不在队列中时返回 False。"""
        with self.mutex:
            try:
                self.queue.remove(item)
            except ValueError:
                return False
            self.queue.appendleft(item)
            return True

    def snapshot(self):
        with self.mutex:
            return list(self.queue)


detect_queue = FrontQueue()
upload_queue = queue.Queue()
running_tasks = {}
active_detect_tasks = set()
active_upload_tasks = set()
task_state_lock = threading.Lock()
trigger_task_lock = threading.Lock()
download_proc = None;
download_logs = [];
download_lock = threading.Lock()
LOGIN_ATTEMPTS = {}


def enqueue_detect_task(task_id, priority=False):
    if priority:
        detect_queue.put_front(task_id)
    else:
        detect_queue.put(task_id)


def claim_task_stage(task_id, stage):
    current_set = active_detect_tasks if stage == 'detect' else active_upload_tasks
    other_set = active_upload_tasks if stage == 'detect' else active_detect_tasks
    with task_state_lock:
        if task_id in current_set or task_id in other_set:
            return False
        current_set.add(task_id)
        return True


def release_task_stage(task_id, stage):
    current_set = active_detect_tasks if stage == 'detect' else active_upload_tasks
    with task_state_lock:
        current_set.discard(task_id)


def clear_running_task(task_id, core):
    with task_state_lock:
        if running_tasks.get(task_id) is core:
            del running_tasks[task_id]


def stage_resubmitted_after_stop(task):
    """手动停止后工作线程收尾前调用：读取库中最新状态。

    停止后到线程真正退出之间（例如等在途的云端识别返回），用户可能已经点了直传/重试，
    请求把任务改回 pending / pending_upload 并入队；但任务还被本线程占着，
    另一个线程取到后 claim 失败就丢弃了。返回需要重新入队的阶段，没有则返回 None。
    刷新也避免用本线程的旧对象把请求写入的状态和日志覆盖掉。
    """
    try:
        db.session.refresh(task)
    except Exception:
        return None
    if task.status == 'pending':
        return 'detect'
    if task.status == 'pending_upload':
        return 'upload'
    return None


def requeue_resubmitted_task(task_id, stage):
    if stage == 'detect':
        enqueue_detect_task(task_id, priority=True)
    elif stage == 'upload':
        upload_queue.put(task_id)


def get_active_task_ids():
    with task_state_lock:
        return set(running_tasks.keys()) | set(active_detect_tasks) | set(active_upload_tasks)


# 运行中被删除的任务：先停止，待工作线程退出后删除记录与本地文件
pending_delete_ids = set()


def finish_pending_delete(task_id):
    """任务已不在运行时执行延后删除；返回是否删除。工作线程与删除接口都会调用，只有一方会执行。"""
    with task_state_lock:
        if (task_id not in pending_delete_ids or task_id in running_tasks
                or task_id in active_detect_tasks or task_id in active_upload_tasks):
            return False
        pending_delete_ids.discard(task_id)
    try:
        task = Task.query.get(task_id)
        if task:
            remove_task_files(task)
            db.session.delete(task)
            db.session.commit()
        return True
    except Exception as e:
        safe_db_rollback(f"pending delete {task_id}")
        print(f"⚠️ 延后删除任务失败[{task_id}]: {e}")
        return False


def stop_and_delete_tasks(tasks, wait_seconds=5):
    """删除任务；运行中的先停止再删除。返回 (已删除数, 删除文件数, 停止后待删数)。"""
    deleted_count = 0
    deleted_files = 0
    stopping_ids = []
    active_ids = get_active_task_ids()
    for task in tasks:
        if task.id in active_ids:
            with task_state_lock:
                pending_delete_ids.add(task.id)
                core = running_tasks.get(task.id)
            if core:
                core.stop()
            task.status = 'cancelled'
            task.finished_at = datetime.now()
            task.log = (task.log or '') + "\n⏹ 已停止，结束后自动删除\n"
            stopping_ids.append(task.id)
            continue
        deleted_files += len(remove_task_files(task))
        db.session.delete(task)
        deleted_count += 1
    db.session.commit()

    deadline = time.time() + wait_seconds
    while stopping_ids:
        for task_id in list(stopping_ids):
            with task_state_lock:
                handled = task_id not in pending_delete_ids
            if handled or finish_pending_delete(task_id):
                stopping_ids.remove(task_id)
                deleted_count += 1
        if not stopping_ids or time.time() >= deadline:
            break
        time.sleep(0.2)
    return deleted_count, deleted_files, len(stopping_ids)


def safe_db_rollback(context="db"):
    try:
        db.session.rollback()
    except Exception as e:
        print(f"⚠️ DB回滚失败[{context}]: {e}")


def safe_db_commit(context="db"):
    try:
        db.session.commit()
        return True
    except Exception as e:
        safe_db_rollback(context)
        print(f"⚠️ DB提交失败[{context}]: {e}")
        return False


def check_ip_ban(ip):
    now = datetime.now()
    if ip in LOGIN_ATTEMPTS:
        r = LOGIN_ATTEMPTS[ip]
        if r['ban_until']:
            if now < r['ban_until']:
                return True, int((r['ban_until'] - now).total_seconds() / 60)
            else:
                LOGIN_ATTEMPTS.pop(ip)
    return False, 0


def record_login_fail(ip):
    now = datetime.now()
    if ip not in LOGIN_ATTEMPTS: LOGIN_ATTEMPTS[ip] = {'count': 0, 'ban_until': None}
    LOGIN_ATTEMPTS[ip]['count'] += 1
    if LOGIN_ATTEMPTS[ip]['count'] >= 3:
        LOGIN_ATTEMPTS[ip]['ban_until'] = now + timedelta(minutes=60)
        print(f"🚫 IP {ip} 封禁 60 分钟")


def reset_login_fail(ip):
    if ip in LOGIN_ATTEMPTS: LOGIN_ATTEMPTS.pop(ip)


@login_manager.user_loader
def load_user(user_id): return User.query.get(user_id)


AUDIO_BLACKLIST_INIT = ["加群", "交流群", "TG群", "QQ群", "Q群", "资源群", "微信号", "微信群", "微信公众号", "关注公众号",
                        "群36", "资源区"]
AUDIO_KEYWORDS_TO_REMOVE = {normalize_keyword_identity("Telegram")}
SUBTITLE_BLACKLIST_INIT = ["加群", "交流群", "微信号", "微信群", "QQ", "qq", "q群", "公众号", "网址", ".com", "Q群","http",
                           "www", "link3.cc", "ysepan.com", "Tacit0924", "资源群", "资源君"]
SUB_META_BLACKLIST_INIT = ["http", "www", "weixin", "Telegram", "TG@", "TG频道@", "群：", "群:", "资源群", "加群",
                            "微信号", "微信群", "QQ", "qq", "q群", "公众号", "微博", "b站", "资源站", "资源网", "发布页",
                            "荣誉出品", "link3.cc", "ysepan.com", "GyWEB", "Qqun", "hehehe", ".com", "PTerWEB",
                            "panclub", "BT之家", "CMCT", "Byakuya", "ed3000", "yunpantv", "KKYY", "盘酱酱", "TREX",
                            "£yhq@tv", "1000fr", "HDCTV", "HHWEB", "ADWeb", "PanWEB", "BestWEB", "hanWEB", "it.com",
                            "HDSky", "HDsky", "Feibanyama", "==無雙==", "Cxuan", "HiveWeb", "禁止转载"]


def normalize_keyword_records():
    seen = set()
    removed = 0
    for row in Keyword.query.order_by(Keyword.id.asc()).all():
        identity = normalize_keyword_identity(row.content)
        key = (row.type, identity)
        if row.type == 'audio' and identity in AUDIO_KEYWORDS_TO_REMOVE:
            db.session.delete(row)
            removed += 1
        elif not identity or key in seen:
            db.session.delete(row)
            removed += 1
        else:
            seen.add(key)
    return removed


def seed_default_keywords():
    try:
        normalize_keyword_records()
        for keyword_type, defaults in [
            ('audio', AUDIO_BLACKLIST_INIT),
            ('subtitle', SUBTITLE_BLACKLIST_INIT),
            ('meta', SUB_META_BLACKLIST_INIT),
        ]:
            existing = {
                normalize_keyword_identity(row.content)
                for row in Keyword.query.filter_by(type=keyword_type).all()
            }
            for kw in defaults:
                identity = normalize_keyword_identity(kw)
                if identity not in existing:
                    db.session.add(Keyword(type=keyword_type, content=kw, enabled=True))
                    existing.add(identity)
        db.session.commit()
    except:
        db.session.rollback()
        pass


def get_final_config(overrides_json=None):
    final_conf = {
        "check_audio": True, "check_subtitles": True, "sanitize_metadata": True, "enable_cloud_asr": True,
        "cloud_asr_proxy_enabled": False,
        "enable_local_model": False, "detailed_mode": False, "asr_use_flac": False, "audio_double_sample": False,
        "tg_bot_token": "", "tg_chat_id": "",
        "audio_threshold_multi": 600, "audio_threshold_long": 3600,
        "audio_len_head": 240, "audio_len_mid": 240, "audio_len_tail": 300, "audio_len_tail_long": 600,
        "audio_segment_len": 360, "audio_max_segments": 8,
        "api_url": "https://api.siliconflow.cn/v1/audio/transcriptions",
        "api_key": "", "cloud_asr_api_keys": "", "cloud_asr_proxy": "",
        "api_model": "FunAudioLLM/SenseVoiceSmall", "cloud_asr_max_duration": 60, "cloud_asr_concurrency": 3,
        "cloud_asr_per_key_concurrency": 3,
        "cloud_asr_upload_timeout": 20, "cloud_asr_read_timeout": 120, "cloud_asr_long_read_timeout": 180,
        "scan_path": "/root/downloads", "rclone_remote": "s25", "upload_remote_hijack_enabled": False,
        "upload_remote_hijack_remote": "", "upload_remote_hijack_candidates": "", "upload_remote_auto_switch": True, "upload_slow_restart": True, "api_token": "8pUoqOTHhEAhRnacl3c19",
        "notify_upload_success": False, "notify_errors": True,
        "cleanup_scanner_history": True,
        "cleanup_scanner_uploaded": True, "cleanup_scanner_dirty": True,
        "cleanup_scanner_error": True, "cleanup_scanner_cancelled": True,
        "cleanup_detect_dirty": False, "cleanup_detect_error": False, "cleanup_detect_cancelled": False,
        "cleanup_upload_uploaded": True, "cleanup_upload_error": False, "cleanup_upload_cancelled": False,
        "cleanup_aria2_completed": True,
        "discard_images": True, "discard_nfo": True,
        "discard_extra_extensions": "",
        "download_stall_pause": True, "download_stall_seconds": DOWNLOAD_STALL_DEFAULT_SECONDS,
        "download_idle_resume": True,
        "concurrency_detect": 2, "concurrency_upload": 9, "detect_retry_limit": 3,
        "local_model_concurrency": 2
    }
    db_configs = {c.key: c.value for c in Config.query.all()}
    for k, v in db_configs.items():
        if k in ["download_proxy", "cleanup_upload_dirty"]:
            continue
        if k in ["check_audio", "check_subtitles", "sanitize_metadata", "enable_cloud_asr", "cloud_asr_proxy_enabled", "enable_local_model", "detailed_mode", "asr_use_flac", "audio_double_sample", "upload_remote_hijack_enabled", "upload_remote_auto_switch", "upload_slow_restart", "download_stall_pause", "download_idle_resume",
                   "notify_upload_success", "notify_errors", "cleanup_scanner_history", "cleanup_scanner_uploaded", "cleanup_scanner_dirty", "cleanup_scanner_error", "cleanup_scanner_cancelled",
                   "cleanup_detect_dirty", "cleanup_detect_error", "cleanup_detect_cancelled", "cleanup_upload_uploaded", "cleanup_upload_error", "cleanup_upload_cancelled", "cleanup_aria2_completed",
                   "discard_images", "discard_nfo"]:
            final_conf[k] = (str(v).lower() == 'true')
        elif k in ["audio_threshold_multi", "audio_threshold_long", "audio_len_head", "audio_len_mid", "audio_len_tail",
                   "audio_len_tail_long", "audio_segment_len", "audio_max_segments", "cloud_asr_max_duration", "cloud_asr_concurrency", "cloud_asr_per_key_concurrency", "cloud_asr_upload_timeout", "cloud_asr_read_timeout", "cloud_asr_long_read_timeout", "concurrency_detect", "concurrency_upload", "detect_retry_limit",
                   "local_model_concurrency", "download_stall_seconds"]:
            try:
                final_conf[k] = int(v)
            except:
                pass
        else:
            final_conf[k] = v
    cleanup_queue_status_keys = [
        'cleanup_detect_dirty', 'cleanup_detect_error', 'cleanup_detect_cancelled',
        'cleanup_upload_uploaded', 'cleanup_upload_error', 'cleanup_upload_cancelled',
    ]
    legacy_cleanup_key_targets = {
        'cleanup_scanner_uploaded': ['cleanup_upload_uploaded'],
        'cleanup_scanner_dirty': ['cleanup_detect_dirty'],
        'cleanup_scanner_error': ['cleanup_detect_error', 'cleanup_upload_error'],
        'cleanup_scanner_cancelled': ['cleanup_detect_cancelled', 'cleanup_upload_cancelled'],
    }
    # Migrate persisted global cleanup choices only until the granular choices are saved.
    if not any(key in db_configs for key in cleanup_queue_status_keys):
        if 'cleanup_scanner_history' in db_configs and not any(key in db_configs for key in legacy_cleanup_key_targets):
            legacy_cleanup_enabled = str(db_configs['cleanup_scanner_history']).lower() == 'true'
            for key in cleanup_queue_status_keys:
                final_conf[key] = legacy_cleanup_enabled
        for legacy_key, target_keys in legacy_cleanup_key_targets.items():
            if legacy_key in db_configs:
                legacy_cleanup_enabled = str(db_configs[legacy_key]).lower() == 'true'
                for key in target_keys:
                    final_conf[key] = legacy_cleanup_enabled
    if overrides_json:
        try:
            ov = json.loads(overrides_json)
            for k, v in ov.items():
                if v is not None:
                    if k in final_conf and isinstance(final_conf[k], bool):
                        final_conf[k] = (str(v).lower() == 'true' or v is True)
                    elif k in final_conf and isinstance(final_conf[k], int):
                        try:
                            final_conf[k] = int(v)
                        except:
                            pass
                    else:
                        final_conf[k] = v
        except:
            pass
    return final_conf


def prepare_audio_scan_plan(task, plan):
    """Only reuse checkpoints from the same source, audio map and sample ranges."""
    ov = get_task_overrides(task)
    if ov.get('_audio_scan_plan') != plan:
        for key in ('_passed', '_passed_file', '_audio_segments', '_audio_segments_file'):
            ov.pop(key, None)
        ov['_audio_scan_plan'] = plan
        set_task_overrides(task, ov)
        if not safe_db_commit('audio scan plan'):
            raise RuntimeError('保存音频抽样计划失败')
        return []
    passed = ov.get('_passed', [])
    states = ov.get('_audio_segments', {})
    passed = set(passed if isinstance(passed, list) else [])
    if isinstance(states, dict):
        passed.update(name for name, state in states.items()
                      if isinstance(state, dict) and state.get('status') == 'passed')
    return sorted(passed)


def get_runtime_cloud_asr_config(overrides_json=None):
    conf = get_final_config(overrides_json)
    return {
        'cloud_asr_proxy_enabled': conf.get('cloud_asr_proxy_enabled', False),
        'cloud_asr_proxy': conf.get('cloud_asr_proxy', '')
    }


def normalize_cloud_api_key_config(data):
    if 'cloud_asr_api_keys' not in data and 'api_key' not in data:
        return data
    raw_keys = str(data.get('cloud_asr_api_keys') or data.get('api_key') or '')
    keys = []
    seen = set()
    for key in raw_keys.splitlines():
        key = key.strip()
        if key and key not in seen:
            keys.append(key)
            seen.add(key)
    data['cloud_asr_api_keys'] = "\n".join(keys)
    data['api_key'] = keys[0] if keys else ""
    return data


def get_task_overrides(task):
    try:
        if not task or not task.overrides:
            return {}
        data = json.loads(task.overrides)
        return data if isinstance(data, dict) else {}
    except:
        return {}


def set_task_overrides(task, data):
    task.overrides = json.dumps(data) if data else None


def update_task_overrides(task, patch=None, remove_keys=None):
    data = get_task_overrides(task)
    if patch:
        data.update(patch)
    if remove_keys:
        for key in remove_keys:
            data.pop(key, None)
    set_task_overrides(task, data)
    return data


def replace_public_task_overrides(task, new_values):
    private_data = {k: v for k, v in get_task_overrides(task).items() if str(k).startswith('_')}
    if new_values:
        private_data.update(new_values)
    set_task_overrides(task, private_data)
    return private_data


def is_directory_task(task, overrides=None):
    ov = overrides if overrides is not None else get_task_overrides(task)
    return bool(ov.get('_dir_task'))


UPLOAD_LOG_MARKERS = (
    '☁️ 上传:',
    '=== 批量重传 ===',
    '=== 直传 ===',
    '❌ 上传失败',
    '上传异常',
    '上传中断',
    '上传已停止',
    '✅ 上传成功',
    '🎉 上传成功',
    '目录任务上传完成',
    '文件上传成功',
)


def is_upload_task(task, overrides=None):
    ov = overrides if overrides is not None else get_task_overrides(task)
    if task.status in ['pending_upload', 'uploading', 'uploaded']:
        return True
    if ov.get('_dir_stage') == 'upload':
        return True
    if task.status in ['error', 'cancelled', 'dirty']:
        if ov.get('direct_upload') is True:
            return True
        if task.upload_speed:
            return True
        if task.upload_eta and task.upload_eta != '-':
            return True
        log = task.log or ''
        if any(marker in log for marker in UPLOAD_LOG_MARKERS):
            return True
    return False


REMOTE_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]*')
# 超限 remote 在进程内冷却 24 小时（Google Drive 上传额度按滚动 24 小时恢复），服务重启后清空
UPLOAD_LIMIT_COOLDOWN_SECONDS = 24 * 3600
upload_limit_exhausted = {}
upload_limit_lock = threading.Lock()


def normalize_remote_candidates(values):
    candidates = []
    for value in values or []:
        remote = str(value or '').strip().rstrip(':')
        if REMOTE_NAME_RE.fullmatch(remote) and remote not in candidates:
            candidates.append(remote)
    return candidates


def pick_next_upload_remote(current_remote, candidates, now=None):
    """标记 current_remote 超限，按候选顺序返回其后第一个未超限的 remote；全部超限返回 None。"""
    now = time.monotonic() if now is None else now
    with upload_limit_lock:
        if current_remote:
            upload_limit_exhausted[current_remote] = now
        for remote, hit_at in list(upload_limit_exhausted.items()):
            if now - hit_at >= UPLOAD_LIMIT_COOLDOWN_SECONDS:
                del upload_limit_exhausted[remote]
        start = candidates.index(current_remote) + 1 if current_remote in candidates else 0
        for remote in candidates[start:] + candidates[:start]:
            if remote not in upload_limit_exhausted:
                return remote
    return None


def switch_upload_remote_on_limit(task, current_remote):
    """超限自动切换：任务改传下一个候选 remote，全局劫持同步指向它。未开启或无可用候选返回 None。"""
    config = get_final_config(None)
    if not config.get('upload_remote_auto_switch'):
        return None
    candidates = normalize_remote_candidates(str(config.get('upload_remote_hijack_candidates') or '').split('\n'))
    next_remote = pick_next_upload_remote(current_remote, candidates)
    if not next_remote:
        return None
    overrides = get_task_overrides(task)
    overrides['upload_remote'] = next_remote
    set_task_overrides(task, overrides)
    for key, value in {'upload_remote_hijack_enabled': 'true', 'upload_remote_hijack_remote': next_remote}.items():
        item = Config.query.get(key) or Config(key=key)
        item.value = value
        db.session.add(item)
    return next_remote


def apply_upload_remote_hijack(task, source):
    config = get_final_config(None)
    remote = str(config.get('upload_remote_hijack_remote') or '').strip().rstrip(':')
    if not config.get('upload_remote_hijack_enabled') or not REMOTE_NAME_RE.fullmatch(remote):
        return False
    overrides = get_task_overrides(task)
    if overrides.get('upload_remote') == remote:
        return False
    overrides['upload_remote'] = remote
    set_task_overrides(task, overrides)
    task.log = (task.log or '') + f"\n=== 远端劫持: {remote}: ({source}) ===\n"
    return True


def get_batch_task_list(data):
    requested_ids = data.get('ids') if isinstance(data, dict) else None
    if not isinstance(requested_ids, list):
        return Task.query.all()
    task_ids = []
    for task_id in requested_ids:
        try:
            task_ids.append(int(task_id))
        except:
            pass
    return Task.query.filter(Task.id.in_(sorted(set(task_ids)))).all() if task_ids else []


def list_directory_task_files(root_path):
    files = []
    if not root_path or not os.path.isdir(root_path):
        return files

    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith('.aria2'):
                continue
            full_path = os.path.join(dirpath, name)
            if os.path.isfile(full_path):
                files.append(full_path)
    return files


def resolve_directory_task_path(file_path, file_count, scan_path):
    if os.path.isdir(file_path):
        return file_path
    if not file_path or file_count <= 1:
        return file_path

    abs_path = os.path.abspath(file_path)
    abs_scan = os.path.abspath(scan_path.rstrip('/\\'))
    candidate = os.path.dirname(abs_path)

    while candidate and candidate.startswith(abs_scan):
        count = 0
        try:
            for dirpath, dirnames, filenames in os.walk(candidate):
                dirnames.sort()
                for name in filenames:
                    if name.endswith('.aria2'):
                        continue
                    count += 1
                    if count >= file_count:
                        return candidate
        except:
            break

        if os.path.normpath(candidate) == os.path.normpath(abs_scan):
            break
        parent = os.path.dirname(candidate)
        if parent == candidate:
            break
        candidate = parent

    return os.path.dirname(abs_path)


def resolve_path_remote(path, scan_path, default_remote):
    """scan_path 下第一级目录名即 remote；更深的子目录（如 g01/Season 3）不参与，上传时丢弃。"""
    parent = os.path.abspath(os.path.dirname(str(path or '').rstrip('/\\')))
    abs_scan = os.path.abspath(str(scan_path or '/root/downloads').rstrip('/\\') or os.sep)
    try:
        rel = os.path.relpath(parent, abs_scan)
    except ValueError:
        rel = os.pardir
    if rel == os.curdir:
        return default_remote
    if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
        return rel.split(os.sep)[0]
    folder_name = os.path.basename(parent)
    root_name = os.path.basename(abs_scan)
    return default_remote if (folder_name == root_name or not folder_name) else folder_name


def build_directory_remote_path(root_path, file_path, scan_path, default_remote, remote_override=None):
    normalized_root = root_path.rstrip('/\\')
    root_name = os.path.basename(normalized_root)
    remote_prefix = remote_override or resolve_path_remote(normalized_root, scan_path, default_remote)
    rel_path = os.path.relpath(file_path, root_path).replace(os.sep, '/')
    remote_rel = f"{root_name}/{rel_path}" if rel_path and rel_path != '.' else root_name
    return remote_prefix, f"{remote_prefix}:{remote_rel}"


def get_task_upload_target(task, config=None):
    final_settings = config or get_final_config(task.overrides)
    task_overrides = get_task_overrides(task)
    upload_remote = str(task_overrides.get('upload_remote') or '').strip()
    rclone_remote = str(upload_remote or final_settings.get('rclone_remote') or '').strip()
    if is_directory_task(task, task_overrides):
        current_path = task_overrides.get('_current_item') or task.filepath
        if current_path:
            _, remote_path = build_directory_remote_path(task.filepath, current_path, final_settings.get('scan_path'),
                                                          final_settings.get('rclone_remote', 's25'),
                                                          remote_override=upload_remote)
            return remote_path
    filepath = str(task.filepath or '')
    filename = os.path.basename(filepath or task.filename or '')
    remote_prefix = upload_remote or resolve_path_remote(filepath, final_settings.get('scan_path'), rclone_remote)
    return f"{remote_prefix}:{filename}" if remote_prefix else filename


def get_server_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(('8.8.8.8', 80))
            return sock.getsockname()[0]
    except:
        return ''


def send_task_tg_msg(core, config, task, message):
    core.send_tg_msg(
        config,
        f"{message}\n处理服务器 IP: {get_server_ip() or '未知'}\n任务 ID: {task.id}"
    )


PUBLIC_IP_SERVICES = (
    'https://api.ipify.org',
    'https://ipv4.icanhazip.com',
    'https://ifconfig.me/ip',
)
PUBLIC_IP_TTL = 6 * 3600
PUBLIC_IP_RETRY = 300
public_ip_cache = {'ip': '', 'checked_at': 0.0, 'refreshing': False}
public_ip_lock = threading.Lock()


def fetch_public_ip():
    for url in PUBLIC_IP_SERVICES:
        try:
            resp = requests.get(url, timeout=4)
            value = resp.text.strip()
            if resp.ok and ipaddress.ip_address(value).is_global:
                return value
        except Exception:
            continue
    return ''


def refresh_public_ip():
    ip = ''
    try:
        ip = fetch_public_ip()
    finally:
        with public_ip_lock:
            if ip:
                public_ip_cache['ip'] = ip
            public_ip_cache['checked_at'] = time.time() if ip else time.time() - PUBLIC_IP_TTL + PUBLIC_IP_RETRY
            public_ip_cache['refreshing'] = False


def get_public_ip():
    # 公网 IP 在后台线程里查询并缓存，页面请求不等待外部服务。
    with public_ip_lock:
        stale = time.time() - public_ip_cache['checked_at'] > PUBLIC_IP_TTL
        if stale and not public_ip_cache['refreshing']:
            public_ip_cache['refreshing'] = True
            threading.Thread(target=refresh_public_ip, daemon=True).start()
        return public_ip_cache['ip']


def mask_ip(value):
    value = str(value or '').strip()
    if not value:
        return 'x.x.x.x'
    if ':' in value:
        groups = [g for g in value.split(':') if g]
        return ':'.join(groups[:2] + ['x', 'x']) if len(groups) >= 2 else 'x:x'
    parts = value.split('.')
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.x.x"
    return 'x.x.x.x'


def get_masked_server_ip():
    return mask_ip(get_public_ip() or get_server_ip())


def get_disk_usage_info(path):
    # 优先统计下载目录所在磁盘；目录不存在时退回项目目录。
    for candidate in (path, APP_ROOT):
        if candidate and os.path.isdir(candidate):
            try:
                usage = shutil.disk_usage(candidate)
                return {'path': candidate, 'total': usage.total, 'used': usage.used, 'free': usage.free}
            except OSError:
                continue
    return {'path': '', 'total': None, 'used': None, 'free': None}


DIR_SIZE_TTL = 30
dir_size_cache = {}


def get_path_size(path):
    if not path:
        return None
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        if not os.path.isdir(path):
            return None
    except OSError:
        return None
    cached = dir_size_cache.get(path)
    now = time.time()
    if cached and now - cached[0] < DIR_SIZE_TTL:
        return cached[1]
    total = 0
    for file_path in list_directory_task_files(path):
        try:
            total += os.path.getsize(file_path)
        except OSError:
            pass
    dir_size_cache[path] = (now, total)
    return total


def get_task_file_size(task, overrides=None):
    ov = overrides if overrides is not None else get_task_overrides(task)
    stored = ov.get('_file_size')
    stored = stored if isinstance(stored, int) and stored >= 0 else None
    # 目录任务上传时文件会被逐个移走，优先使用入队时记录的总大小。
    if stored is not None and is_directory_task(task, ov):
        return stored
    live = get_path_size(task.filepath)
    return live if live is not None else stored


def get_aria2_rpc_config():
    port = 6800
    secret = ''
    try:
        with open(ARIA2_CONFIG_PATH, encoding='utf-8') as config_file:
            for raw_line in config_file:
                key, separator, value = raw_line.strip().partition('=')
                if not separator:
                    continue
                if key == 'rpc-listen-port':
                    try:
                        port = int(value)
                    except ValueError:
                        pass
                elif key == 'rpc-secret':
                    secret = value
    except OSError:
        pass
    return port if 1 <= port <= 65535 else 6800, secret


def add_aria2_rpc_token(command, secret):
    if not secret or not isinstance(command, dict):
        return
    params = command.get('params')
    if params is None:
        params = []
        command['params'] = params
    if not isinstance(params, list):
        return
    if command.get('method') == 'system.multicall':
        if params and isinstance(params[0], list):
            for call in params[0]:
                add_aria2_rpc_token(call, secret)
        return
    token = f'token:{secret}'
    if params and isinstance(params[0], str) and params[0].startswith('token:'):
        params[0] = token
    else:
        params.insert(0, token)


def call_aria2_rpc(method, params):
    port, secret = get_aria2_rpc_config()
    command = {'jsonrpc': '2.0', 'id': 'scanner-history-cleanup', 'method': method, 'params': params}
    add_aria2_rpc_token(command, secret)
    try:
        response = requests.post(f'http://127.0.0.1:{port}/jsonrpc', json=command, timeout=(3, 30))
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as e:
        raise RuntimeError(f'Aria2 RPC 请求失败: {e}') from e
    if not isinstance(payload, dict) or payload.get('error') or 'result' not in payload:
        raise RuntimeError('Aria2 RPC 返回异常')
    return payload['result']


def remove_aria2_download_results(gids):
    if not gids:
        return 0, 0
    port, secret = get_aria2_rpc_config()
    removed = 0
    failed = 0
    for start in range(0, len(gids), 100):
        batch = gids[start:start + 100]
        commands = [
            {'jsonrpc': '2.0', 'id': f'scanner-history-cleanup-{start + index}',
             'method': 'aria2.removeDownloadResult', 'params': [gid]}
            for index, gid in enumerate(batch)
        ]
        for command in commands:
            add_aria2_rpc_token(command, secret)
        try:
            response = requests.post(f'http://127.0.0.1:{port}/jsonrpc', json=commands, timeout=(3, 30))
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as e:
            raise RuntimeError(f'Aria2 RPC 请求失败: {e}') from e
        if not isinstance(payload, list):
            raise RuntimeError('Aria2 RPC 批量返回异常')
        results = {str(item.get('id')): item for item in payload if isinstance(item, dict)}
        for command in commands:
            result = results.get(str(command['id']), {})
            if result.get('result') == 'OK':
                removed += 1
            else:
                failed += 1
    return removed, failed


def clear_aria2_completed_results():
    cleaned = 0
    failed = 0
    offset = 0
    page_size = 1000
    try:
        while True:
            stopped = call_aria2_rpc('aria2.tellStopped', [offset, page_size, ['gid', 'status']])
            if not isinstance(stopped, list):
                raise RuntimeError('Aria2 停止记录格式异常')
            completed_gids = [
                item.get('gid') for item in stopped
                if isinstance(item, dict) and item.get('status') == 'complete' and item.get('gid')
            ]
            removed, remove_failed = remove_aria2_download_results(completed_gids)
            cleaned += removed
            failed += remove_failed
            # Removed results shift the list left; keep the offset on entries still present.
            offset += len(stopped) - removed
            if len(stopped) < page_size:
                break
    except RuntimeError as e:
        print(f'⚠️ 清理 Aria2 已完成记录失败: {e}')
        return {'cleaned': cleaned, 'failed': failed, 'error': str(e)}
    return {'cleaned': cleaned, 'failed': failed, 'error': ''}


def configured_discard_extensions(config):
    """把用户输入的后缀列表限定为安全、明确的文件扩展名。"""
    raw = str(config.get('discard_extra_extensions') or '')
    return {'.' + ext.lower().lstrip('.') for ext in re.split(r'[,，\s]+', raw)
            if re.fullmatch(r'\.?[A-Za-z0-9]{1,16}', ext)
            and ext.lower().lstrip('.') not in ('mp4', 'mkv')}


def valid_discard_extensions(value):
    entries = [ext for ext in re.split(r'[,，\s]+', str(value).strip()) if ext]
    return len(entries) <= 100 and all(
        re.fullmatch(r'\.?[A-Za-z0-9]{1,16}', ext)
        and ext.lower().lstrip('.') not in ('mp4', 'mkv') for ext in entries
    )


def is_enabled_discard_name(name, config):
    if is_discarded_download_name(name):
        extension = os.path.splitext(str(name).split('?', 1)[0].split('#', 1)[0])[1].lower()
        if extension == '.nfo' and config.get('discard_nfo', True):
            return True
        if extension != '.nfo' and config.get('discard_images', True):
            return True
    cleaned = str(name).split('?', 1)[0].split('#', 1)[0].replace('\\', '/')
    extension = os.path.splitext(cleaned.rsplit('/', 1)[-1])[1].lower()
    return bool(extension and extension in configured_discard_extensions(config))


def get_aria2_task_discard_name(entry, config=None):
    """返回需要丢弃的单文件名称；BT 种子任务一律保留。"""
    if not isinstance(entry, dict):
        return ''
    if entry.get('bittorrent'):
        return ''
    config = config if config is not None else get_final_config(None)
    files = entry.get('files')
    if not isinstance(files, list) or len(files) != 1:
        return ''
    single = files[0] if isinstance(files[0], dict) else {}
    candidates = [single.get('path') or '']
    for uri_entry in (single.get('uris') or []):
        if isinstance(uri_entry, dict) and uri_entry.get('uri'):
            candidates.append(uri_entry['uri'])
    for name in candidates:
        if is_enabled_discard_name(name, config):
            return os.path.basename(str(name).replace('\\', '/').rstrip('/')) or str(name)
    return ''


def remove_discarded_aria2_files(entry):
    files = entry.get('files') if isinstance(entry, dict) else None
    if not isinstance(files, list):
        return
    config = get_final_config(None)
    scan_path = os.path.abspath(str(config.get('scan_path') or ''))
    if not scan_path:
        return
    for item in files:
        path = str((item or {}).get('path') or '') if isinstance(item, dict) else ''
        if not path or not is_enabled_discard_name(path, config):
            continue
        abs_path = os.path.abspath(path)
        try:
            if os.path.commonpath([abs_path, scan_path]) != scan_path:
                continue
        except ValueError:
            continue
        for target in (abs_path, abs_path + '.aria2'):
            try:
                if os.path.isfile(target):
                    os.remove(target)
            except OSError:
                pass


def discard_unwanted_aria2_downloads():
    """兜底清理：直连 Aria2 RPC 添加的符合后缀规则的下载。"""
    config = get_final_config(None)
    keys = ['gid', 'status', 'files', 'bittorrent']
    entries = []
    entries.extend(call_aria2_rpc('aria2.tellActive', [keys]) or [])
    entries.extend(call_aria2_rpc('aria2.tellWaiting', [0, 1000, keys]) or [])

    removed = 0
    for entry in entries:
        name = get_aria2_task_discard_name(entry, config)
        gid = str((entry or {}).get('gid') or '')
        if not name or not gid:
            continue
        try:
            call_aria2_rpc('aria2.forceRemove', [gid])
        except RuntimeError as e:
            print(f"⚠️ 丢弃下载失败 {name}: {e}")
            continue
        remove_discarded_aria2_files(entry)
        try:
            call_aria2_rpc('aria2.removeDownloadResult', [gid])
        except RuntimeError:
            pass
        removed += 1
        print(f"🚫 已丢弃下载任务（后缀规则）: {name}")
    return removed


def discard_download_worker():
    while True:
        try:
            with app.app_context():
                discard_unwanted_aria2_downloads()
        except RuntimeError:
            pass
        except Exception as e:
            print(f"⚠️ 丢弃下载兜底扫描失败: {e}")
        try:
            with app.app_context():
                capture_subtitle_aria2_downloads()
        except RuntimeError:
            pass
        except Exception as e:
            print(f"⚠️ 字幕下载接管扫描失败: {e}")
        time.sleep(5)


# 隐式字幕队列：单文件非 BT 的字幕下载（ass/srt 等）不进 Aria2 常规队列，由 Scanner 直接下载，
# 同时最多 SUBTITLE_DOWNLOAD_CONCURRENCY 个。网盘给字幕的直链有效期很短，排在大文件后面会过期。
# 经 /api/aria2/jsonrpc 的 addUri 直接接管（返回合成 GID）；经 Nginx 直连 RPC 加入的由兜底扫描
# 从 Aria2 移出后接管。队列只在内存中，不在下载器中显示；完成后按 Aria2 完成回调同样入检测队列。
SUBTITLE_DOWNLOAD_CONCURRENCY = 20
SUBTITLE_DOWNLOAD_QUEUE_MAX = 5000
SUBTITLE_DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024
SUBTITLE_DOWNLOAD_ATTEMPTS = 3
SUBTITLE_DOWNLOAD_RETRY_WAIT = 2
SUBTITLE_ARIA2_STATUSES = ('active', 'waiting', 'paused')
subtitle_download_queue = queue.Queue()
subtitle_download_lock = threading.Lock()
subtitle_download_state: dict = {'pending': 0, 'running': 0, 'targets': set(), 'started': False}
# 直接下载时沿用的 Aria2 全局选项（任务选项优先），与原本交给 Aria2 下载时一致
SUBTITLE_GLOBAL_OPTION_KEYS = ('dir', 'user-agent', 'referer', 'header', 'all-proxy', 'http-proxy',
                               'https-proxy', 'check-certificate')


def subtitle_download_counts():
    with subtitle_download_lock:
        return subtitle_download_state['pending'], subtitle_download_state['running']


def get_subtitle_download_name(method, params):
    """addUri 请求是否为字幕单文件下载；丢弃规则优先。返回显示名或空串。"""
    if method != 'aria2.addUri':
        return ''
    args = strip_aria2_rpc_token(params)
    uris = next((item for item in args if isinstance(item, list)), [])
    options = next((item for item in args if isinstance(item, dict)), {})
    uri_names = [str(uri) for uri in uris if isinstance(uri, str) and uri.strip()]
    if not uri_names:
        return ''
    out_name = str(options.get('out') or '').strip()
    if out_name:
        return out_name if is_subtitle_download_name(out_name) else ''
    return uri_names[0] if all(is_subtitle_download_name(uri) for uri in uri_names) else ''


def subtitle_header_lines(value):
    lines = value if isinstance(value, list) else str(value or '').splitlines()
    headers = {}
    for line in lines:
        name, sep, val = str(line).partition(':')
        if sep and name.strip():
            headers[name.strip()] = val.strip()
    return headers


def subtitle_uri_filename(uri):
    name = unquote(urlsplit(str(uri)).path.rstrip('/').rsplit('/', 1)[-1])
    return name.replace('\\', '_')


def resolve_subtitle_target(job):
    """按 Aria2 规则得到保存路径：dir + out（可含子目录），没有 out 时取 URI 文件名。"""
    options = job.get('options') or {}
    directory = str(options.get('dir') or job.get('default_dir') or '').strip()
    if not directory or not os.path.isabs(directory):
        raise ValueError('无法确定保存目录')
    out = str(options.get('out') or '').strip().replace('\\', '/')
    if not out:
        out = subtitle_uri_filename(job['uris'][0])
    parts = out.split('/')
    if os.path.isabs(out) or any(part in ('', '.', '..') for part in parts) or any('\x00' in p for p in parts):
        raise ValueError(f'文件名无效: {out}')
    return os.path.abspath(os.path.join(directory, *parts))


def unique_subtitle_path(path):
    """目标已存在时与 Aria2 auto-file-renaming 一样改成 name.1.ext。"""
    if not os.path.exists(path) and not os.path.exists(path + '.aria2'):
        return path
    stem, ext = os.path.splitext(path)
    for index in range(1, 10000):
        candidate = f'{stem}.{index}{ext}'
        if not os.path.exists(candidate) and not os.path.exists(candidate + '.aria2'):
            return candidate
    raise ValueError('同名文件过多')


def subtitle_request_kwargs(options):
    headers = subtitle_header_lines(options.get('header'))
    user_agent = str(options.get('user-agent') or '').strip()
    if user_agent:
        headers['User-Agent'] = user_agent
    if options.get('referer') and options.get('referer') != '*':
        headers['Referer'] = str(options['referer'])
    kwargs = {'headers': headers, 'timeout': (10, 60), 'stream': True, 'allow_redirects': True}
    proxy = options.get('all-proxy') or ''
    proxies = {}
    for scheme in ('http', 'https'):
        value = options.get(f'{scheme}-proxy') or proxy
        if value:
            proxies[scheme] = str(value)
    if proxies:
        kwargs['proxies'] = proxies
    if str(options.get('check-certificate', 'true')).lower() == 'false':
        kwargs['verify'] = False
    return kwargs


def fetch_subtitle_file(uris, kwargs, target):
    """依次尝试各镜像；网络错误和 5xx 重试，4xx（如直链过期 403）换下一个镜像。"""
    errors = []
    pending = list(dict.fromkeys(uris))
    for attempt in range(SUBTITLE_DOWNLOAD_ATTEMPTS):
        retry = []
        for uri in pending:
            part = target + '.scanner-part'
            try:
                with requests.get(uri, **kwargs) as response:
                    if response.status_code >= 400:
                        errors.append(f'HTTP {response.status_code}')
                        if response.status_code >= 500 or response.status_code == 429:
                            retry.append(uri)
                        continue
                    size = 0
                    with open(part, 'wb') as handle:
                        for chunk in response.iter_content(65536):
                            size += len(chunk)
                            if size > SUBTITLE_DOWNLOAD_MAX_BYTES:
                                raise ValueError('字幕文件过大')
                            handle.write(chunk)
                os.replace(part, target)
                return size, ''
            except requests.RequestException as e:
                errors.append(type(e).__name__)
                retry.append(uri)
            except ValueError as e:
                errors.append(str(e))
            finally:
                if os.path.exists(part):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
        pending = retry
        if not pending:
            break
        if attempt + 1 < SUBTITLE_DOWNLOAD_ATTEMPTS:
            time.sleep(SUBTITLE_DOWNLOAD_RETRY_WAIT)
    return None, '、'.join(dict.fromkeys(errors)) or '没有可用链接'


def run_subtitle_download(job):
    """下载一个字幕任务，成功后入检测队列；返回保存路径，失败返回空串。"""
    name = job.get('name') or job['uris'][0]
    try:
        target = resolve_subtitle_target(job)
    except ValueError as e:
        print(f"⚠️ 字幕下载跳过 {name}: {e}")
        return ''
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        target = unique_subtitle_path(target)
    except (OSError, ValueError) as e:
        print(f"⚠️ 字幕下载失败 {name}: {e}")
        return ''
    kwargs = subtitle_request_kwargs(job.get('options') or {})
    try:
        size, error = fetch_subtitle_file(job['uris'], kwargs, target)
    except OSError as e:
        size, error = None, str(e)
    if size is None:
        print(f"⚠️ 字幕下载失败 {os.path.basename(target)}: {error}")
        return ''
    print(f"📝 字幕队列已下载 {os.path.basename(target)} ({size} B)")
    try:
        create_trigger_task(target, source='字幕队列下载完成')
    except Exception as e:
        safe_db_rollback('subtitle_trigger')
        print(f"⚠️ 字幕入检测队列失败 {os.path.basename(target)}: {e}")
    return target


def subtitle_job_key(job):
    options = job.get('options') or {}
    return (str(options.get('dir') or job.get('default_dir') or ''),
            str(options.get('out') or '') or subtitle_uri_filename(job['uris'][0]))


def enqueue_subtitle_download(uris, options, name='', default_dir=''):
    uris = [str(u) for u in uris if isinstance(u, str) and u.strip()]
    if not uris:
        return False
    job = {'uris': uris, 'options': dict(options or {}), 'name': name, 'default_dir': default_dir}
    if not default_dir and not job['options'].get('dir'):
        job['default_dir'] = str(get_final_config(None).get('scan_path') or '')
    key = subtitle_job_key(job)
    with subtitle_download_lock:
        if key in subtitle_download_state['targets']:
            return False
        if subtitle_download_state['pending'] >= SUBTITLE_DOWNLOAD_QUEUE_MAX:
            print(f"⚠️ 字幕队列已满，丢弃: {name or uris[0]}")
            return False
        subtitle_download_state['targets'].add(key)
        subtitle_download_state['pending'] += 1
    job['key'] = key
    subtitle_download_queue.put(job)
    return True


def subtitle_download_worker():
    while True:
        job = subtitle_download_queue.get()
        with subtitle_download_lock:
            subtitle_download_state['pending'] -= 1
            subtitle_download_state['running'] += 1
        try:
            with app.app_context():
                try:
                    global_options = call_aria2_rpc('aria2.getGlobalOption', []) or {}
                except RuntimeError:
                    global_options = {}
                options = job.setdefault('options', {})
                for key in SUBTITLE_GLOBAL_OPTION_KEYS:
                    if not options.get(key) and global_options.get(key):
                        options[key] = global_options[key]
                run_subtitle_download(job)
        except Exception as e:
            print(f"⚠️ 字幕下载异常 {job.get('name')}: {e}")
        finally:
            with subtitle_download_lock:
                subtitle_download_state['running'] -= 1
                subtitle_download_state['targets'].discard(job.get('key'))
            subtitle_download_queue.task_done()


def start_subtitle_download_workers():
    with subtitle_download_lock:
        if subtitle_download_state['started']:
            return
        subtitle_download_state['started'] = True
    for _ in range(SUBTITLE_DOWNLOAD_CONCURRENCY):
        threading.Thread(target=subtitle_download_worker, daemon=True).start()


def get_aria2_subtitle_task(entry):
    """Aria2 中未下完的单文件非 BT 字幕任务；返回 (路径, URI 列表)，否则 None。"""
    if not isinstance(entry, dict) or entry.get('bittorrent') or entry.get('status') not in SUBTITLE_ARIA2_STATUSES:
        return None
    files = entry.get('files')
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        return None
    if aria2_entry_finished(entry):
        return None
    path = str(files[0].get('path') or '')
    uris = list(dict.fromkeys(u.get('uri') for u in files[0].get('uris') or [] if isinstance(u, dict) and u.get('uri')))
    if not uris:
        return None
    if path:
        if not is_subtitle_download_name(path):
            return None
    elif not all(is_subtitle_download_name(u) for u in uris):
        return None
    return path, uris


def capture_subtitle_aria2_downloads():
    """兜底：把经直连 RPC 等途径进入 Aria2 的字幕任务移出常规队列，转入字幕队列。"""
    config = get_final_config(None)
    keys = ['gid', 'status', 'files', 'bittorrent', 'totalLength', 'completedLength', 'dir']
    entries = list(call_aria2_rpc('aria2.tellActive', [keys]) or [])
    entries += list_aria2_waiting(keys)
    captured = 0
    for entry in entries:
        found = get_aria2_subtitle_task(entry)
        gid = str(entry.get('gid') or '')
        if not found or not gid or get_aria2_task_discard_name(entry, config):
            continue
        path, uris = found
        try:
            options = dict(call_aria2_rpc('aria2.getOption', [gid]) or {})
        except RuntimeError:
            continue
        directory = str(options.get('dir') or entry.get('dir') or '')
        if path and directory:
            norm_dir = directory.replace('\\', '/').rstrip('/') + '/'
            norm_path = path.replace('\\', '/')
            if norm_path.startswith(norm_dir):
                options['out'] = norm_path[len(norm_dir):]
        try:
            call_aria2_rpc('aria2.forceRemove', [gid])
        except RuntimeError as e:
            print(f"⚠️ 字幕任务移出 Aria2 失败 {gid}: {e}")
            continue
        # 等 Aria2 停下再清理残留，避免 delete.sh/Aria2 之后改动刚下载的文件
        deadline = time.time() + ARIA2_PAUSE_WAIT_SECONDS
        while time.time() < deadline:
            try:
                if (call_aria2_rpc('aria2.tellStatus', [gid, ['status']]) or {}).get('status') not in SUBTITLE_ARIA2_STATUSES:
                    break
            except RuntimeError:
                break
            time.sleep(0.1)
        else:
            print(f"⚠️ 字幕任务移出 Aria2 超时 {gid}")
            continue
        try:
            delete_aria2_residual_files(dict(entry, status='removed'), config.get('scan_path'))
        except OSError:
            pass
        try:
            call_aria2_rpc('aria2.removeDownloadResult', [gid])
        except RuntimeError:
            pass
        with downloader_file_cache_lock:
            downloader_file_cache.pop(gid, None)
        options.pop('gid', None)
        options.pop('pause', None)
        name = os.path.basename(path.replace('\\', '/')) if path else subtitle_uri_filename(uris[0])
        if enqueue_subtitle_download(uris, options, name):
            captured += 1
    if captured:
        print(f"📝 已将 {captured} 个字幕下载移出 Aria2 队列，转入字幕队列")
    return captured


# 下载无进度自动暂停：下载中任务的已下载字节数连续 N 秒没有增加就 forcePause，
# 把下载位让给后面的任务。状态只在进程内保存，重启后重新计时。
DOWNLOAD_STALL_POLL_SECONDS = 5
DOWNLOAD_STALL_DEFAULT_SECONDS = 70
DOWNLOAD_STALL_MIN_SECONDS = 10
DOWNLOAD_STALL_MAX_SECONDS = 3600
DOWNLOAD_STALL_PAUSED_MAX = 5000
download_stall_progress = {}  # gid -> (completedLength, 最近一次进度变化的 monotonic 时间)
download_stall_paused = {}  # gid -> 自动暂停的时间戳，供下载器显示「无进度已暂停」
download_stall_lock = threading.Lock()


def get_download_stall_seconds(config):
    try:
        seconds = int(config.get('download_stall_seconds', DOWNLOAD_STALL_DEFAULT_SECONDS))
    except (TypeError, ValueError):
        seconds = DOWNLOAD_STALL_DEFAULT_SECONDS
    return min(DOWNLOAD_STALL_MAX_SECONDS, max(DOWNLOAD_STALL_MIN_SECONDS, seconds))


def aria2_task_display_name(gid, entry):
    info = ((entry or {}).get('bittorrent') or {}).get('info') or {}
    if info.get('name'):
        return str(info['name'])
    with downloader_file_cache_lock:
        files = (downloader_file_cache.get(gid) or {}).get('files') or []
    if not files:
        try:
            files = call_aria2_rpc('aria2.getFiles', [gid]) or []
        except RuntimeError:
            files = []
    first = files[0] if files and isinstance(files[0], dict) else {}
    if first.get('path'):
        return os.path.basename(str(first['path']).replace('\\', '/'))
    uris = first.get('uris') or []
    if uris and isinstance(uris[0], dict) and uris[0].get('uri'):
        return str(uris[0]['uri']).split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1] or gid
    return gid


def pause_stalled_aria2_downloads(now=None):
    """暂停已下载字节数连续 download_stall_seconds 秒没有变化的下载中任务，返回被暂停的 GID。"""
    now = time.monotonic() if now is None else now
    config = get_final_config(None)
    enabled = bool(config.get('download_stall_pause', True))
    limit = get_download_stall_seconds(config)
    try:
        entries = call_aria2_rpc('aria2.tellActive', [['gid', 'status', 'totalLength', 'completedLength', 'bittorrent']]) or []
    except RuntimeError:
        # Aria2 不可用期间无法观察进度，恢复后重新计时，避免一恢复就把任务全部暂停
        with download_stall_lock:
            download_stall_progress.clear()
        raise
    active = {str(e.get('gid')): e for e in entries
              if isinstance(e, dict) and e.get('gid') and e.get('status', 'active') == 'active'}

    stalled = []
    with download_stall_lock:
        for gid in list(download_stall_progress):
            if gid not in active:
                del download_stall_progress[gid]
        for gid in active:
            download_stall_paused.pop(gid, None)
        if not enabled:
            download_stall_progress.clear()
            return []
        for gid, entry in active.items():
            try:
                completed = int(entry.get('completedLength') or 0)
                total = int(entry.get('totalLength') or 0)
            except (TypeError, ValueError):
                continue
            if total > 0 and completed >= total:
                # 已下完（BT 做种 / 收尾校验）不算卡住
                download_stall_progress.pop(gid, None)
                continue
            last = download_stall_progress.get(gid)
            if last is None or completed != last[0]:
                download_stall_progress[gid] = (completed, now)
            elif now - last[1] >= limit:
                stalled.append(gid)

    paused = []
    for gid in stalled:
        try:
            call_aria2_rpc('aria2.forcePause', [gid])
        except RuntimeError as e:
            print(f"⚠️ 无进度自动暂停失败 {gid}: {e}")
            continue
        with download_stall_lock:
            download_stall_progress.pop(gid, None)
            download_stall_paused[gid] = time.time()
            while len(download_stall_paused) > DOWNLOAD_STALL_PAUSED_MAX:
                download_stall_paused.pop(next(iter(download_stall_paused)))
        paused.append(gid)
        print(f"⏸️ 下载 {limit}s 无进度，已自动暂停: {aria2_task_display_name(gid, active[gid])} ({gid})")
    return paused


def download_stall_worker():
    while True:
        try:
            with app.app_context():
                pause_stalled_aria2_downloads()
        except RuntimeError:
            pass
        except Exception as e:
            print(f"⚠️ 下载无进度检查失败: {e}")
        time.sleep(DOWNLOAD_STALL_POLL_SECONDS)


# 磁盘空间强制保护（始终开启，没有开关）：下载中任务还要写入的体积之和 >= 下载盘剩余空间时，
# 强制暂停全部下载（下载中 + 排队），直到条件不再满足才恢复由它暂停的任务。
# 保护期间被手动开始或新加入的任务会在下一轮再次被暂停。
# 由它暂停的 GID 写入 Config(sys_disk_guard)，Scanner 重启后仍能按原样恢复。
DISK_GUARD_POLL_SECONDS = 5
DISK_GUARD_CONFIG_KEY = 'sys_disk_guard'
DISK_GUARD_FIELDS = ['gid', 'status', 'totalLength', 'completedLength']
DISK_GUARD_BLOCKED_METHODS = ('aria2.unpause', 'aria2.unpauseAll')
disk_guard_lock = threading.Lock()


def new_disk_guard_state() -> dict:
    # paused: 由保护暂停、待恢复的 GID（按恢复顺序）；downloading: 其中暂停时正在下载的 GID
    return {'loaded': False, 'engaged': False, 'paused': [], 'downloading': [],
            'need': 0, 'free': None, 'since': None}


disk_guard_state = new_disk_guard_state()


def aria2_remaining_bytes(entry):
    """任务还需写入磁盘的字节数；大小未知（如未取到元数据的磁力）按 0 计。"""
    try:
        total = int((entry or {}).get('totalLength') or 0)
        completed = int((entry or {}).get('completedLength') or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, total - completed) if total > 0 else 0


def load_disk_guard_state():
    with disk_guard_lock:
        if disk_guard_state['loaded']:
            return
    data = {}
    try:
        row = db.session.get(Config, DISK_GUARD_CONFIG_KEY)
        data = json.loads(row.value) if row and row.value else {}
    except Exception:
        safe_db_rollback('disk_guard_load')
        data = {}
    if not isinstance(data, dict):
        data = {}
    with disk_guard_lock:
        if disk_guard_state['loaded']:
            return  # 并发加载时别人已加载并可能已更新，不用旧值覆盖
        disk_guard_state['engaged'] = bool(data.get('engaged'))
        disk_guard_state['paused'] = [str(g) for g in data.get('paused') or [] if g]
        disk_guard_state['downloading'] = [str(g) for g in data.get('downloading') or [] if g]
        disk_guard_state['since'] = data.get('since')
        disk_guard_state['loaded'] = True


def save_disk_guard_state():
    with disk_guard_lock:
        value = json.dumps({key: disk_guard_state[key] for key in ('engaged', 'paused', 'downloading', 'since')})
    try:
        row = db.session.get(Config, DISK_GUARD_CONFIG_KEY) or Config(key=DISK_GUARD_CONFIG_KEY)
        row.value = value
        db.session.add(row)
    except Exception as e:
        safe_db_rollback('disk_guard_save')
        print(f"⚠️ 保存磁盘保护状态失败: {e}")
        return
    safe_db_commit('disk_guard_save')


def disk_guard_status():
    with disk_guard_lock:
        return {'engaged': disk_guard_state['engaged'], 'need': disk_guard_state['need'],
                'free': disk_guard_state['free'], 'since': disk_guard_state['since'],
                'paused_count': len(disk_guard_state['paused'])}


def disk_guard_paused_gids():
    with disk_guard_lock:
        return set(disk_guard_state['paused']) if disk_guard_state['engaged'] else set()


def list_aria2_waiting(fields):
    entries = []
    offset = 0
    while True:
        batch = call_aria2_rpc('aria2.tellWaiting', [offset, 1000, fields]) or []
        entries.extend(e for e in batch if isinstance(e, dict) and e.get('gid'))
        if len(batch) < 1000:
            return entries
        offset += 1000


def force_pause_aria2(entries):
    """逐个 forcePause，返回成功暂停的 GID（保持传入顺序）。"""
    paused = []
    for entry in entries:
        gid = str(entry.get('gid'))
        try:
            call_aria2_rpc('aria2.forcePause', [gid])
        except RuntimeError as e:
            print(f"⚠️ 磁盘保护暂停失败 {gid}: {e}")
            continue
        paused.append(gid)
    return paused


def enforce_disk_guard():
    """执行一轮磁盘空间保护检查，返回当前状态。

    下载中任务剩余待写入体积之和（需要 > 0）>= 剩余磁盘空间时暂停全部下载；
    保护期间以「暂停时正在下载 + 当前仍在下载」的任务计算，空间够用后恢复它暂停的任务。
    磁盘或 Aria2 读取失败时保持现状，下一轮再判断。
    """
    load_disk_guard_state()
    disk = get_disk_usage_info(str(get_final_config(None).get('scan_path') or ''))
    free = disk.get('free')
    active = [e for e in call_aria2_rpc('aria2.tellActive', [DISK_GUARD_FIELDS]) or []
              if isinstance(e, dict) and e.get('gid') and e.get('status', 'active') == 'active']
    if free is None:
        return disk_guard_status()

    with disk_guard_lock:
        engaged = disk_guard_state['engaged']
        paused = list(disk_guard_state['paused'])
        downloading = list(disk_guard_state['downloading'])

    if not engaged:
        need = sum(aria2_remaining_bytes(e) for e in active)
        with disk_guard_lock:
            disk_guard_state['need'], disk_guard_state['free'] = need, free
        if need <= 0 or need < free:
            return disk_guard_status()
        waiting = [e for e in list_aria2_waiting(DISK_GUARD_FIELDS) if e.get('status') == 'waiting']
        paused_now = force_pause_aria2(active + waiting)
        active_gids = {str(e['gid']) for e in active}
        with disk_guard_lock:
            disk_guard_state['engaged'] = True
            disk_guard_state['paused'] = paused_now
            disk_guard_state['downloading'] = [g for g in paused_now if g in active_gids]
            disk_guard_state['since'] = time.time()
        save_disk_guard_state()
        print(f"🛑 磁盘空间不足：下载中任务还需 {need / 1073741824:.2f}GB，剩余 {free / 1073741824:.2f}GB，"
              f"已强制暂停 {len(paused_now)} 个下载任务")
        return disk_guard_status()

    waiting = list_aria2_waiting(DISK_GUARD_FIELDS)
    by_gid = {str(e['gid']): e for e in waiting + active}
    counted = [g for g in downloading if g in by_gid]
    counted += [str(e['gid']) for e in active if str(e['gid']) not in counted]
    need = sum(aria2_remaining_bytes(by_gid[g]) for g in counted)
    with disk_guard_lock:
        disk_guard_state['need'], disk_guard_state['free'] = need, free

    if need > 0 and need >= free:
        # 仍然不足：把保护期间被开始或新加入的任务也暂停
        escaped = active + [e for e in waiting if e.get('status') == 'waiting']
        if escaped:
            again = force_pause_aria2(escaped)
            active_gids = {str(e['gid']) for e in active}
            changed = False
            with disk_guard_lock:
                for gid in again:
                    if gid not in disk_guard_state['paused']:
                        disk_guard_state['paused'].append(gid)
                        changed = True
                    if gid in active_gids and gid not in disk_guard_state['downloading']:
                        disk_guard_state['downloading'].append(gid)
                        changed = True
            if changed:
                save_disk_guard_state()
        return disk_guard_status()

    resumed = 0
    for gid in paused:
        entry = by_gid.get(gid)
        if not entry or entry.get('status') != 'paused':
            continue
        try:
            call_aria2_rpc('aria2.unpause', [gid])
            resumed += 1
        except RuntimeError as e:
            print(f"⚠️ 磁盘保护恢复失败 {gid}: {e}")
    with disk_guard_lock:
        disk_guard_state.update({'engaged': False, 'paused': [], 'downloading': [], 'since': None})
    save_disk_guard_state()
    print(f"▶️ 磁盘空间已足够（还需 {need / 1073741824:.2f}GB，剩余 {free / 1073741824:.2f}GB），"
          f"已恢复 {resumed} 个下载任务")
    return disk_guard_status()


def disk_guard_blocked_response(command):
    """保护期间拒绝 Dashboard 发出的开始请求，避免任务刚开始就被再次暂停。"""
    if not isinstance(command, dict) or command.get('method') not in DISK_GUARD_BLOCKED_METHODS:
        return None
    status = disk_guard_status()
    if not status['engaged']:
        return None
    return {'jsonrpc': '2.0', 'id': command.get('id'),
            'error': {'code': 1, 'message': '磁盘空间不足，下载已被强制暂停，空间足够后会自动恢复'}}


def disk_guard_worker():
    while True:
        try:
            with app.app_context():
                enforce_disk_guard()
        except RuntimeError:
            pass
        except Exception as e:
            print(f"⚠️ 磁盘空间保护检查失败: {e}")
        time.sleep(DISK_GUARD_POLL_SECONDS)


# 空闲自动开始（download_idle_resume，默认开）：没有下载中、也没有排队任务时，先开始暂停任务，再重试失败的非 BT 任务。
# 优先级低于其他控制：磁盘保护生效期间、修改文件名进行中不动作；经 /api/aria2/jsonrpc 手动暂停
# （pause/forcePause/pauseAll/forcePauseAll）后 10 分钟内的任务不动，记录写入 Config(sys_download_manual_pause)，
# 重启后仍然有效。无进度暂停的任务同样会被开始，再次卡住时由无进度检查重新暂停。
DOWNLOAD_IDLE_RESUME_POLL_SECONDS = 5
DOWNLOAD_MANUAL_PAUSE_COOLDOWN = 600
MANUAL_PAUSE_CONFIG_KEY = 'sys_download_manual_pause'
MANUAL_PAUSE_METHODS = ('aria2.pause', 'aria2.forcePause')
MANUAL_PAUSE_ALL_METHODS = ('aria2.pauseAll', 'aria2.forcePauseAll')
manual_pause_lock = threading.Lock()
manual_pause_save_lock = threading.Lock()  # 代理请求线程和 worker 可能同时首次写入同一行
manual_pause_state: dict = {'loaded': False, 'gids': {}, 'all': 0.0}  # gids: gid -> 手动暂停时间；all: 最近一次全部暂停时间
aria2_control_lock = threading.Lock()
aria2_control_busy = {'count': 0}  # 修改文件名等需要暂停/恢复任务的操作进行中


@contextlib.contextmanager
def aria2_control_hold():
    with aria2_control_lock:
        aria2_control_busy['count'] += 1
    try:
        yield
    finally:
        with aria2_control_lock:
            aria2_control_busy['count'] -= 1


def aria2_control_in_progress():
    with aria2_control_lock:
        return aria2_control_busy['count'] > 0


def load_manual_pause_state():
    with manual_pause_lock:
        if manual_pause_state['loaded']:
            return
    data = {}
    try:
        row = db.session.get(Config, MANUAL_PAUSE_CONFIG_KEY)
        data = json.loads(row.value) if row and row.value else {}
    except Exception:
        safe_db_rollback('manual_pause_load')
        data = {}
    if not isinstance(data, dict):
        data = {}
    gids = {}
    raw_gids = data.get('gids')
    for gid, ts in (raw_gids.items() if isinstance(raw_gids, dict) else []):
        try:
            gids[str(gid)] = float(ts)
        except (TypeError, ValueError):
            continue
    try:
        pause_all = float(data.get('all') or 0)
    except (TypeError, ValueError):
        pause_all = 0.0
    with manual_pause_lock:
        # 并发首次加载时，先完成的线程可能已记录了新暂停，不能用库里的旧值覆盖
        if not manual_pause_state['loaded']:
            manual_pause_state.update({'loaded': True, 'gids': gids, 'all': pause_all})


def save_manual_pause_state():
    with manual_pause_save_lock:
        with manual_pause_lock:
            value = json.dumps({'gids': manual_pause_state['gids'], 'all': manual_pause_state['all']})
        try:
            row = db.session.get(Config, MANUAL_PAUSE_CONFIG_KEY) or Config(key=MANUAL_PAUSE_CONFIG_KEY)
            row.value = value
            db.session.add(row)
        except Exception as e:
            safe_db_rollback('manual_pause_save')
            print(f"⚠️ 保存手动暂停记录失败: {e}")
            return
        safe_db_commit('manual_pause_save')


def prune_manual_pause_state(now):
    """去掉已过冷却时间的记录，返回是否有变化（需持有 manual_pause_lock）。"""
    expired = [gid for gid, ts in manual_pause_state['gids'].items() if now - ts >= DOWNLOAD_MANUAL_PAUSE_COOLDOWN]
    for gid in expired:
        del manual_pause_state['gids'][gid]
    changed = bool(expired)
    if manual_pause_state['all'] and now - manual_pause_state['all'] >= DOWNLOAD_MANUAL_PAUSE_COOLDOWN:
        manual_pause_state['all'] = 0.0
        changed = True
    return changed


def iter_aria2_rpc_calls(commands):
    """展开 RPC 命令（含 system.multicall），逐个给出 (method, params)。"""
    for command in commands:
        if not isinstance(command, dict):
            continue
        if command.get('method') == 'system.multicall':
            args = strip_aria2_rpc_token(command.get('params'))
            for call in (args[0] if args and isinstance(args[0], list) else []):
                if isinstance(call, dict):
                    yield call.get('methodName'), call.get('params')
        else:
            yield command.get('method'), command.get('params')


def record_manual_aria2_controls(commands, now=None):
    """记录面板发出的手动暂停；手动开始则清掉对应记录。"""
    now = time.time() if now is None else now
    load_manual_pause_state()
    changed = False
    with manual_pause_lock:
        gids = manual_pause_state['gids']
        for method, params in iter_aria2_rpc_calls(commands):
            args = strip_aria2_rpc_token(params)
            gid = str(args[0]) if args and isinstance(args[0], str) else ''
            if method in MANUAL_PAUSE_METHODS and gid:
                gids.pop(gid, None)
                gids[gid] = now
                changed = True
            elif method in MANUAL_PAUSE_ALL_METHODS:
                manual_pause_state['all'] = now
                changed = True
            elif method == 'aria2.unpause' and gid in gids:
                del gids[gid]
                changed = True
            elif method == 'aria2.unpauseAll' and (gids or manual_pause_state['all']):
                gids.clear()
                manual_pause_state['all'] = 0.0
                changed = True
        changed = prune_manual_pause_state(now) or changed
    if changed:
        save_manual_pause_state()


def manual_pause_cooling(gid, now):
    """gid 在手动暂停冷却期内（需持有 manual_pause_lock）。"""
    last = max(manual_pause_state['gids'].get(gid, 0.0), manual_pause_state['all'])
    return bool(last) and now - last < DOWNLOAD_MANUAL_PAUSE_COOLDOWN


def aria2_entry_downloading(entry):
    """active 且还没下完（已下完在做种/收尾的 BT 不算下载中）。"""
    if not isinstance(entry, dict) or entry.get('status', 'active') != 'active':
        return False
    try:
        total = int(entry.get('totalLength') or 0)
        completed = int(entry.get('completedLength') or 0)
    except (TypeError, ValueError):
        return True
    return not (total > 0 and completed >= total)


def resume_paused_when_idle(now=None):
    """没有下载中和排队任务时，开始暂停任务并重试失败任务，返回新开始的 GID。"""
    now = time.time() if now is None else now
    config = get_final_config(None)
    if not config.get('download_idle_resume', True):
        return []
    if aria2_control_in_progress():
        return []
    load_disk_guard_state()
    if disk_guard_status()['engaged']:
        return []
    active = call_aria2_rpc('aria2.tellActive', [DISK_GUARD_FIELDS]) or []
    if any(aria2_entry_downloading(e) for e in active):
        return []
    waiting = list_aria2_waiting(['gid', 'status'])
    if any(e.get('status') == 'waiting' for e in waiting):
        return []
    paused = [str(e['gid']) for e in waiting if e.get('status') == 'paused']
    # 先收集完整快照再删失败记录，避免分页偏移漏掉后面的任务；列表不读取 files。
    failed = []
    offset = 0
    while True:
        batch = call_aria2_rpc('aria2.tellStopped', [offset, 1000, ['gid', 'status', 'bittorrent']])
        if not isinstance(batch, list):
            raise RuntimeError('Aria2 停止记录格式异常')
        failed.extend(str(e['gid']) for e in batch if isinstance(e, dict) and e.get('gid')
                      and e.get('status') == 'error' and 'bittorrent' not in e)
        if len(batch) < 1000:
            break
        offset += 1000

    load_manual_pause_state()
    with manual_pause_lock:
        pruned = prune_manual_pause_state(now)
        candidates = [gid for gid in paused if not manual_pause_cooling(gid, now)]
    if pruned:
        save_manual_pause_state()

    resumed = []
    for gid in candidates:
        # 其他控制随时可能接管，逐个检查
        if aria2_control_in_progress() or disk_guard_status()['engaged']:
            break
        try:
            call_aria2_rpc('aria2.unpause', [gid])
        except RuntimeError as e:
            print(f"⚠️ 空闲自动开始失败 {gid}: {e}")
            continue
        resumed.append(gid)
    retried = []
    for gid in failed:
        retry_key = 'sys_download_retry_' + gid
        record = db.session.get(Config, retry_key)
        if record:
            # 创建前已持久化目标 GID；响应丢失时只核对，不盲目再次创建。
            state = json.loads(record.value)
            if not state.get('created'):
                try:
                    call_aria2_rpc('aria2.tellStatus', [state['gid'], ['gid', 'status']])
                except RuntimeError:
                    continue
                state['created'] = True
                record.value = json.dumps(state)
                if not safe_db_commit('idle_retry_reconcile'):
                    continue
            try:
                call_aria2_rpc('aria2.removeDownloadResult', [gid])
            except RuntimeError:
                continue
            db.session.delete(record)
            safe_db_commit('idle_retry_cleanup')
            continue
        if aria2_control_in_progress() or disk_guard_status()['engaged']:
            break
        with manual_pause_lock:
            if manual_pause_cooling(gid, now):
                continue
        try:
            entry = call_aria2_rpc('aria2.tellStatus', [gid, ['status', 'files', 'bittorrent']])
            if entry.get('status') != 'error' or 'bittorrent' in entry:
                continue
            if get_aria2_task_discard_name(entry, config):
                continue
            uris = []
            for file in entry.get('files') or []:
                for item in file.get('uris') or []:
                    uri = item.get('uri')
                    if uri and uri not in uris:
                        uris.append(uri)
            if not uris:
                continue
            # 读取选项失败则保留原记录，不用空选项重建到错误目录。
            options = dict(call_aria2_rpc('aria2.getOption', [gid]))
            files = entry.get('files') or []
            if len(files) == 1 and files[0].get('path') and options.get('dir'):
                path = str(files[0]['path']).replace('\\', '/')
                directory = str(options['dir']).replace('\\', '/').rstrip('/') + '/'
                relative = path[len(directory):] if path.startswith(directory) else ''
                if not relative or any(part in ('', '.', '..') for part in relative.split('/')):
                    continue
                options['out'] = relative
            options['gid'] = secrets.token_hex(8)
            options['pause'] = 'false'
            if aria2_control_in_progress() or disk_guard_status()['engaged']:
                break
            record = Config(key=retry_key, value=json.dumps({'gid': options['gid'], 'created': False}))
            db.session.add(record)
            if not safe_db_commit('idle_retry_prepare'):
                continue
            new_gid = call_aria2_rpc('aria2.addUri', [uris, options])
            record.value = json.dumps({'gid': new_gid, 'created': True})
            if not safe_db_commit('idle_retry_created'):
                continue
        except RuntimeError:
            print(f"⚠️ 空闲自动重试失败 {gid}")
            continue
        retried.append(new_gid)
        try:
            call_aria2_rpc('aria2.removeDownloadResult', [gid])
        except RuntimeError:
            print(f"⚠️ 空闲重试已创建，清理原失败记录失败 {gid}")
        else:
            db.session.delete(record)
            safe_db_commit('idle_retry_cleanup')
    if resumed or retried:
        print(f"▶️ 当前没有下载任务，已自动开始 {len(resumed)} 个暂停任务、重试 {len(retried)} 个失败任务"
              f"（跳过 {len(paused) - len(candidates)} 个手动暂停未满 {DOWNLOAD_MANUAL_PAUSE_COOLDOWN // 60} 分钟的任务）")
    return resumed + retried


def download_idle_resume_worker():
    while True:
        try:
            with app.app_context():
                resume_paused_when_idle()
        except RuntimeError:
            pass
        except Exception as e:
            print(f"⚠️ 空闲自动开始检查失败: {e}")
        time.sleep(DOWNLOAD_IDLE_RESUME_POLL_SECONDS)


def get_next_persistent_id():
    c = Config.query.filter_by(key='sys_task_counter').first()
    if not c:
        current = 0;
        c = Config(key='sys_task_counter', value='0');
        db.session.add(c)
    else:
        try:
            current = int(c.value)
        except:
            current = 0
    next_id = current + 1
    if next_id > 9999: next_id = 1
    existing = Task.query.get(next_id)
    if existing:
        if next_id in running_tasks: running_tasks[next_id].stop(); del running_tasks[next_id]
        db.session.delete(existing);
        db.session.commit()
    c.value = str(next_id);
    db.session.add(c);
    db.session.commit()
    return next_id


def create_trigger_task(path, file_count=1, upload_remote='', aria_gid='', source=''):
    if not path or not os.path.exists(path):
        return None, False

    try:
        file_count = max(1, int(file_count or 1))
    except:
        file_count = 1

    c = get_final_config(None)
    path = os.path.abspath(path)
    is_directory = os.path.isdir(path)
    task_path = path
    task_overrides = {}
    if is_directory or file_count > 1:
        task_path = resolve_directory_task_path(path, file_count, c.get('scan_path', '/root/downloads'))
        if not os.path.exists(task_path):
            task_path = os.path.dirname(path)
        task_overrides = {
            '_dir_task': True,
            '_dir_total_files': file_count,
            '_dir_uploaded_count': 0
        }
    if upload_remote:
        task_overrides['upload_remote'] = upload_remote
    if aria_gid:
        task_overrides['_aria_gid'] = str(aria_gid)
    file_size = get_path_size(task_path)
    if file_size is not None:
        task_overrides['_file_size'] = file_size

    # Aria2 may complete several files in the same second. Reserve the custom
    # task ID and commit the task as one critical section to prevent collisions.
    with trigger_task_lock:
        if aria_gid:
            gid_marker = f'"_aria_gid": "{aria_gid}"'
            existing = Task.query.filter(Task.overrides.like(f'%{gid_marker}%')).first()
            if existing:
                return existing, False

        existing = Task.query.filter(
            Task.filepath == task_path,
            Task.status.in_(['pending', 'processing', 'pending_upload', 'uploading'])
        ).first()
        if existing:
            return existing, False

        task = Task(
            id=get_next_persistent_id(),
            filename=os.path.basename(task_path.rstrip('/\\')),
            filepath=task_path,
            status='pending',
            log=f"=== {source} ===\n" if source else '',
            overrides=json.dumps(task_overrides) if task_overrides else None
        )
        db.session.add(task)
        db.session.commit()
        detect_queue.put(task.id)
        return task, True


def reconcile_orphan_downloads():
    c = get_final_config(None)
    scan_path = os.path.abspath(str(c.get('scan_path') or ''))
    if not scan_path or not os.path.isdir(scan_path):
        return 0

    known_tasks = []
    for task in Task.query.filter(Task.status != 'uploaded').all():
        if task.filepath:
            known_tasks.append((os.path.normcase(os.path.abspath(task.filepath)), is_directory_task(task)))

    queued = 0
    now = time.time()
    for dirpath, _, filenames in os.walk(scan_path):
        for filename in filenames:
            if queued >= 50:
                return queued
            path = os.path.join(dirpath, filename)
            if filename.endswith('.aria2') or os.path.splitext(filename)[1].lower() not in VIDEO_EXTENSIONS:
                continue
            try:
                if os.path.exists(path + '.aria2') or now - os.path.getmtime(path) < 60:
                    continue
            except OSError:
                continue

            normalized_path = os.path.normcase(os.path.abspath(path))
            covered = False
            for task_path, directory_task in known_tasks:
                if normalized_path == task_path:
                    covered = True
                    break
                if directory_task:
                    try:
                        if os.path.commonpath([normalized_path, task_path]) == task_path:
                            covered = True
                            break
                    except ValueError:
                        pass
            if covered:
                continue

            task, created = create_trigger_task(path, source='补偿扫描：发现未入队的已完成文件')
            if created:
                known_tasks.append((normalized_path, False))
                queued += 1
    return queued


def orphan_reconcile_worker():
    while True:
        time.sleep(300)
        try:
            with app.app_context():
                queued = reconcile_orphan_downloads()
                if queued:
                    print(f"🔎 补偿扫描已入队 {queued} 个遗漏下载")
        except Exception as e:
            print(f"⚠️ 补偿扫描失败: {e}")


# ----------------- Worker Functions -----------------
def detection_worker():
    with app.app_context():
        while True:
            task_id = None
            try:
                task_id = detect_queue.get()
                if not claim_task_stage(task_id, 'detect'):
                    detect_queue.task_done()
                    continue
                task = Task.query.get(task_id)
                if not task or task.status != 'pending':
                    release_task_stage(task_id, 'detect')
                    detect_queue.task_done()
                    continue
                task.status = 'processing';
                task.progress = 0;
                if not safe_db_commit(f"detect start {task_id}"):
                    release_task_stage(task_id, 'detect')
                    detect_queue.task_done()
                    time.sleep(1)
                    enqueue_detect_task(task_id, priority=True)
                    print(f"⚠️ 检测启动状态保存失败，已重新入队: {task_id}")
                    continue

                final_settings = get_final_config(task.overrides)

                try:
                    RETRY_LIMIT = max(0, int(final_settings.get('detect_retry_limit', 3)))
                except:
                    RETRY_LIMIT = 3
                user_local_pref = final_settings.get('enable_local_model', False)
                cloud_enabled = final_settings.get('enable_cloud_asr', True)

                final_settings['current_retry'] = task.retry_count + 1
                final_settings['retry_limit'] = RETRY_LIMIT

                if not cloud_enabled:
                    final_settings['enable_local_model'] = user_local_pref
                elif task.retry_count < RETRY_LIMIT:
                    final_settings['enable_local_model'] = False
                else:
                    final_settings['enable_local_model'] = user_local_pref

                scan_path = final_settings.get('scan_path', '/root/downloads')
                rclone_remote = final_settings.get('rclone_remote', 's25')
                current_root_name = os.path.basename(scan_path.rstrip('/'))
                runtime_overrides_json = task.overrides

                def refresh_cloud_config():
                    with app.app_context():
                        return get_runtime_cloud_asr_config(runtime_overrides_json)

                audio_kws = [k.content for k in Keyword.query.filter_by(type='audio', enabled=True).all()]
                sub_kws = [k.content for k in Keyword.query.filter_by(type='subtitle', enabled=True).all()]
                meta_kws = [k.content for k in Keyword.query.filter_by(type='meta', enabled=True).all()]
                keywords_config = {'audio': audio_kws, 'subtitle': sub_kws, 'meta': meta_kws}

                def db_logger(msg):
                    try:
                        t = Task.query.get(task_id)
                        if t:
                            t.log = (t.log or "") + f"{msg}\n"
                            safe_db_commit(f"detect log {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"detect log {task_id}")
                        print(f"⚠️ 写入检测日志失败[{task_id}]: {e}")

                task_overrides = get_task_overrides(task)
                dir_task = is_directory_task(task, task_overrides)
                current_process_path = task.filepath
                passed_segments = []

                if dir_task:
                    remaining_files = list_directory_task_files(task.filepath)
                    if not remaining_files:
                        total_files = max(1, int(task_overrides.get('_dir_total_files', 1) or 1))
                        uploaded_count = int(task_overrides.get('_dir_uploaded_count', 0) or 0)
                        task.status = 'uploaded' if uploaded_count >= total_files else 'error'
                        task.progress = 100 if task.status == 'uploaded' else 0
                        task.upload_eta = "完成" if task.status == 'uploaded' else "-"
                        task.finished_at = datetime.now()
                        db_logger("✅ 目录任务已完成" if task.status == 'uploaded' else "❌ 目录任务中未找到可处理文件")
                        release_task_stage(task_id, 'detect')
                        detect_queue.task_done()
                        continue

                    current_process_path = remaining_files[0]
                    if task_overrides.get('_current_item') != current_process_path or task_overrides.get('_dir_stage') != 'detect':
                        task_overrides = update_task_overrides(
                            task,
                            {'_current_item': current_process_path, '_dir_stage': 'detect'},
                            remove_keys=['_passed', '_passed_file', '_audio_segments', '_audio_segments_file']
                        )
                        safe_db_commit(f"detect dir current {task_id}")
                    if task_overrides.get('_passed_file') == current_process_path:
                        passed_segments = task_overrides.get('_passed', [])
                    if task_overrides.get('_audio_segments_file') == current_process_path:
                        states = task_overrides.get('_audio_segments', {})
                        if isinstance(states, dict):
                            passed_segments = sorted(set(passed_segments) | {name for name, state in states.items() if isinstance(state, dict) and state.get('status') == 'passed'})
                else:
                    passed_segments = task_overrides.get('_passed', [])
                    if task_overrides.get('_audio_segments_file') == current_process_path:
                        states = task_overrides.get('_audio_segments', {})
                        if isinstance(states, dict):
                            passed_segments = sorted(set(passed_segments) | {name for name, state in states.items() if isinstance(state, dict) and state.get('status') == 'passed'})

                def detect_prog(pct, msg, _):
                    try:
                        t = Task.query.get(task_id)
                        if not t:
                            return
                        if dir_task:
                            ov = get_task_overrides(t)
                            total_files = max(1, int(ov.get('_dir_total_files', 1) or 1))
                            uploaded_count = int(ov.get('_dir_uploaded_count', 0) or 0)
                            t.progress = int(min(99, ((uploaded_count + (pct / 100.0) * 0.5) / total_files) * 100))
                        else:
                            t.progress = pct
                        safe_db_commit(f"detect progress {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"detect progress {task_id}")
                        print(f"⚠️ 更新检测进度失败[{task_id}]: {e}")

                def save_checkpoint(seg_name, status='passed', reason=None):
                    try:
                        t = Task.query.get(task_id)
                        if not t:
                            return
                        ov = get_task_overrides(t)
                        current_item = ov.get('_current_item') if dir_task else current_process_path
                        if ov.get('_audio_segments_file') != current_item:
                            ov['_audio_segments'] = {}
                        states = ov.get('_audio_segments', {})
                        if not isinstance(states, dict):
                            states = {}
                        states[seg_name] = {
                            'status': status,
                            'reason': str(reason or ''),
                            'updated_at': datetime.now().strftime('%m-%d %H:%M:%S')
                        }
                        ov['_audio_segments'] = states
                        ov['_audio_segments_file'] = current_item
                        passed = ov.get('_passed', [])
                        if not isinstance(passed, list):
                            passed = []
                        if status == 'passed' and seg_name not in passed:
                            passed.append(seg_name)
                        elif status != 'passed' and seg_name in passed:
                            passed.remove(seg_name)
                        if passed:
                            ov['_passed'] = passed
                            ov['_passed_file'] = current_item
                        else:
                            ov.pop('_passed', None)
                            ov['_passed_file'] = current_item
                        set_task_overrides(t, ov)
                        safe_db_commit(f"detect checkpoint {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"detect checkpoint {task_id}")
                        print(f"⚠️ 保存检测断点失败[{task_id}]: {e}")

                def update_filepath(new_path):
                    try:
                        t = Task.query.get(task_id)
                        if not t or not new_path:
                            return
                        if dir_task:
                            ov = update_task_overrides(t, {'_current_item': new_path})
                            if ov.get('_passed_file') and ov.get('_passed_file') != new_path:
                                ov['_passed_file'] = new_path
                            if ov.get('_audio_segments_file') and ov.get('_audio_segments_file') != new_path:
                                ov['_audio_segments_file'] = new_path
                            set_task_overrides(t, ov)
                            t.log = (t.log or "") + f"🔄 当前文件已更新为: {os.path.basename(new_path)}\n"
                        elif t.filepath != new_path:
                            t.filepath = new_path
                            t.filename = os.path.basename(new_path)
                            ov = get_task_overrides(t)
                            if ov.get('_passed_file') and ov.get('_passed_file') != new_path:
                                ov['_passed_file'] = new_path
                            if ov.get('_audio_segments_file') and ov.get('_audio_segments_file') != new_path:
                                ov['_audio_segments_file'] = new_path
                            set_task_overrides(t, ov)
                            t.log = (t.log or "") + f"🔄 文件已更新为: {t.filename}\n"
                        safe_db_commit(f"detect filepath {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"detect filepath {task_id}")
                        print(f"⚠️ 更新检测文件路径失败[{task_id}]: {e}")

                core = ScannerCore(logger_callback=db_logger, task_id=task_id, root_dir_name=current_root_name,
                                   rclone_remote=rclone_remote, config_refresh_callback=refresh_cloud_config)
                core.prog_cb = detect_prog
                with task_state_lock:
                    running_tasks[task_id] = core

                resubmitted = None
                try:
                    res = core.process_file(
                        current_process_path, final_settings, keywords_config,
                        passed_segments=passed_segments,
                        checkpoint_cb=save_checkpoint,
                        rename_cb=update_filepath,
                        audio_plan_cb=lambda plan: prepare_audio_scan_plan(Task.query.get(task_id), plan)
                    )

                    if res['status'] == 'cancelled' or core._stopped:
                        resubmitted = stage_resubmitted_after_stop(task)
                        if resubmitted:
                            db_logger("⏹ 检测已停止，按停止后提交的操作重新入队")
                        else:
                            task.status = 'cancelled'
                            task.finished_at = datetime.now()
                            db_logger("⏹ 任务已手动停止")
                    elif res['status'] == 'dirty':
                        task.status = 'dirty';
                        task.finished_at = datetime.now()
                        if dir_task:
                            update_task_overrides(task, remove_keys=['_passed', '_passed_file', '_audio_segments', '_audio_segments_file'])
                            db_logger(f"🚫 命中文件: {os.path.basename(current_process_path)}")
                        elif os.path.exists(task.filepath):
                            os.remove(task.filepath)
                        if final_settings.get('notify_errors', True): send_task_tg_msg(
                            core, final_settings, task, f"🚫 拦截: {task.filename}\n原因: {res['msg']}"
                        )
                    elif res['status'] == 'ready_to_upload':
                        if dir_task:
                            current_upload_path = res.get('new_filepath') or get_task_overrides(task).get('_current_item') or current_process_path
                            update_task_overrides(task, {'_current_item': current_upload_path, '_dir_stage': 'upload'}, remove_keys=['_passed', '_passed_file', '_audio_segments', '_audio_segments_file'])
                        elif res.get('new_filepath'):
                            task.filepath = res['new_filepath'];
                            task.filename = os.path.basename(res['new_filepath'])
                        task.status = 'pending_upload';
                        apply_upload_remote_hijack(task, '检测通过入队')
                        if dir_task:
                            ov = get_task_overrides(task)
                            total_files = max(1, int(ov.get('_dir_total_files', 1) or 1))
                            uploaded_count = int(ov.get('_dir_uploaded_count', 0) or 0)
                            task.progress = int(min(99, ((uploaded_count + 0.5) / total_files) * 100))
                            db_logger(f"✅ 文件检测通过，加入上传队列: {os.path.basename(current_upload_path)}")
                        else:
                            task.progress = 0
                            db_logger("✅ 检测通过，加入上传队列")
                        if safe_db_commit(f"detect ready upload {task_id}"):
                            upload_queue.put(task_id)
                    else:
                        err_msg = str(res.get('msg', ''))
                        if (task.retry_count < RETRY_LIMIT and res.get('retryable', True)
                                and '云端 API 已停用且本地模型未启用' not in err_msg):
                            task.retry_count += 1
                            task.status = 'pending'
                            db_logger(f"⚠️ 云端异常/超时 -> 重新排队 (尝试 {task.retry_count}/{RETRY_LIMIT})")
                            if safe_db_commit(f"detect retry {task_id}"):
                                enqueue_detect_task(task_id, priority=True)
                        else:
                            task.status = 'error';
                            task.finished_at = datetime.now();
                            db_logger(f"❌ 最终失败: {err_msg or '未知错误'}")
                            if final_settings.get('notify_errors', True): send_task_tg_msg(
                                core, final_settings, task, f"❌ 任务出错: {task.filename}\n原因: {res.get('msg')}"
                            )

                except Exception as e:
                    safe_db_rollback(f"detect exception {task_id}")
                    task = Task.query.get(task_id)
                    if not task:
                        continue
                    if task.retry_count < RETRY_LIMIT:
                        task.retry_count += 1
                        task.status = 'pending'
                        db_logger(f"⚠️ 异常 -> 重新排队 (尝试 {task.retry_count}/{RETRY_LIMIT})\nErr: {str(e)}")
                        if safe_db_commit(f"detect exception retry {task_id}"):
                            enqueue_detect_task(task_id, priority=True)
                    else:
                        task.status = 'error';
                        task.finished_at = datetime.now();
                        db_logger(f"❌ 最终异常: {e}")
                        if final_settings.get('notify_errors', True): send_task_tg_msg(
                            core, final_settings, task, f"❌ 系统异常: {task.filename}"
                        )
                finally:
                    clear_running_task(task_id, core)
                    release_task_stage(task_id, 'detect')
                    safe_db_commit(f"detect finally {task_id}");
                    if not finish_pending_delete(task_id):
                        requeue_resubmitted_task(task_id, resubmitted)
                    detect_queue.task_done()
            except Exception as e:
                safe_db_rollback("detect worker")
                if task_id is not None:
                    release_task_stage(task_id, 'detect')
                    try:
                        detect_queue.task_done()
                    except Exception:
                        pass
                print(e)


def upload_worker():
    with app.app_context():
        while True:
            task_id = None
            try:
                task_id = upload_queue.get()
                if not claim_task_stage(task_id, 'upload'):
                    upload_queue.task_done()
                    continue
                task = Task.query.get(task_id)
                if not task or task.status != 'pending_upload':
                    release_task_stage(task_id, 'upload')
                    upload_queue.task_done()
                    continue
                task.status = 'uploading';
                if not is_directory_task(task):
                    # 记录清洗后的最终大小，上传完成后本地文件已移走仍可展示。
                    upload_size = get_path_size(task.filepath)
                    if upload_size is not None:
                        update_task_overrides(task, {'_file_size': upload_size})
                if not safe_db_commit(f"upload start {task_id}"):
                    release_task_stage(task_id, 'upload')
                    upload_queue.task_done()
                    time.sleep(1)
                    upload_queue.put(task_id)
                    print(f"⚠️ 上传启动状态保存失败，已重新入队: {task_id}")
                    continue

                final_settings = get_final_config(task.overrides)
                scan_path = final_settings.get('scan_path', '/root/downloads')
                rclone_remote = final_settings.get('rclone_remote', 's25')
                current_root_name = os.path.basename(scan_path.rstrip('/'))
                task_overrides = get_task_overrides(task)
                dir_task = is_directory_task(task, task_overrides)
                current_upload_path = task_overrides.get('_current_item') if dir_task else task.filepath

                if dir_task and (not current_upload_path or not os.path.exists(current_upload_path)):
                    remaining_files = list_directory_task_files(task.filepath)
                    if remaining_files:
                        current_upload_path = remaining_files[0]
                        update_task_overrides(task, {'_current_item': current_upload_path, '_dir_stage': 'upload'}, remove_keys=['_passed', '_passed_file', '_audio_segments', '_audio_segments_file'])
                        safe_db_commit(f"upload dir current {task_id}")

                if dir_task and not current_upload_path:
                    task.status = 'error'
                    task.finished_at = datetime.now()
                    task.log = (task.log or "") + "❌ 上传失败：目录任务未找到待上传文件\n"
                    safe_db_commit(f"upload missing file {task_id}")
                    release_task_stage(task_id, 'upload')
                    upload_queue.task_done()
                    continue

                if dir_task:
                    upload_remote = str(task_overrides.get('upload_remote') or '').strip()
                    dest_remote, remote_path = build_directory_remote_path(task.filepath, current_upload_path, scan_path,
                                                                            rclone_remote, remote_override=upload_remote)
                else:
                    upload_remote = str(task_overrides.get('upload_remote') or '').strip()
                    dest_remote = upload_remote or resolve_path_remote(task.filepath, scan_path, rclone_remote)
                    remote_path = f"{dest_remote}:{os.path.basename(current_upload_path)}"

                def db_logger(msg):
                    try:
                        t = Task.query.get(task_id)
                        if t:
                            t.log = (t.log or "") + f"{msg}\n"
                            safe_db_commit(f"upload log {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"upload log {task_id}")
                        print(f"⚠️ 写入上传日志失败[{task_id}]: {e}")

                def upload_prog(pct, speed, eta):
                    try:
                        t = Task.query.get(task_id)
                        if not t:
                            return
                        if dir_task:
                            ov = get_task_overrides(t)
                            total_files = max(1, int(ov.get('_dir_total_files', 1) or 1))
                            uploaded_count = int(ov.get('_dir_uploaded_count', 0) or 0)
                            t.progress = int(min(99, ((uploaded_count + 0.5 + (pct / 100.0) * 0.5) / total_files) * 100))
                        else:
                            t.progress = pct
                        t.upload_speed = speed; t.upload_eta = eta; safe_db_commit(f"upload progress {task_id}")
                    except Exception as e:
                        safe_db_rollback(f"upload progress {task_id}")
                        print(f"⚠️ 更新上传进度失败[{task_id}]: {e}")

                core = ScannerCore(logger_callback=db_logger, task_id=task_id, root_dir_name=current_root_name,
                                   rclone_remote=rclone_remote)
                core.prog_cb = upload_prog
                core.upload_slow_restart_enabled = bool(final_settings.get('upload_slow_restart', True))
                with task_state_lock:
                    running_tasks[task_id] = core
                resubmitted = None
                try:
                    if core.upload_with_progress(current_upload_path, remote_path=remote_path):
                        if dir_task:
                            core.cleanup_empty_dirs(current_upload_path)
                            ov = update_task_overrides(
                                task,
                                {
                                    '_dir_uploaded_count': int(get_task_overrides(task).get('_dir_uploaded_count', 0) or 0) + 1,
                                    '_dir_stage': 'detect'
                                },
                                remove_keys=['_current_item', '_passed', '_passed_file', '_audio_segments', '_audio_segments_file']
                            )
                            total_files = max(1, int(ov.get('_dir_total_files', 1) or 1))
                            uploaded_count = int(ov.get('_dir_uploaded_count', 0) or 0)
                            remaining_files = list_directory_task_files(task.filepath)
                            task.upload_speed = ""
                            if not remaining_files:
                                task.status = 'uploaded';
                                task.progress = 100;
                                task.upload_eta = "完成";
                                task.finished_at = datetime.now();
                                db_logger("✅ 目录任务上传完成")
                                if os.path.isdir(task.filepath):
                                    shutil.rmtree(task.filepath, ignore_errors=True)
                                if final_settings.get('notify_upload_success', False): send_task_tg_msg(
                                    core, final_settings, task, f"🎉 上传成功: {task.filename}\n☁️ 节点: {dest_remote}"
                                )
                            else:
                                task.status = 'pending'
                                task.progress = int(min(99, (uploaded_count / total_files) * 100))
                                task.upload_eta = "-"
                                task.finished_at = None
                                db_logger(f"✅ 文件上传成功 ({uploaded_count}/{total_files})，继续处理下一文件")
                                if safe_db_commit(f"upload continue dir {task_id}"):
                                    detect_queue.put(task_id)
                        else:
                            task.status = 'uploaded';
                            task.progress = 100;
                            task.upload_eta = "完成";
                            task.finished_at = datetime.now();
                            db_logger("✅ 上传成功");
                            core.cleanup_empty_dirs(task.filepath)
                            if final_settings.get('notify_upload_success', False): send_task_tg_msg(
                                core, final_settings, task, f"🎉 上传成功: {task.filename}\n☁️ 节点: {dest_remote}"
                            )
                    else:
                        # 低速看门狗主动结束当前 rclone 进程后，重新入队建立一条新连接。
                        if core.upload_restart_requested and not core._stopped and task.status != 'cancelled':
                            if core.can_retry_slow_upload(task.retry_count or 0):
                                task.retry_count = (task.retry_count or 0) + 1
                                task.status = 'pending_upload'
                                task.progress = 0
                                task.upload_speed = ''
                                task.upload_eta = '自动重试中'
                                task.finished_at = None
                                db_logger(
                                    f"🔄 上传低速自动重试 ({task.retry_count}/{core.UPLOAD_WATCHDOG_MAX_RETRIES})："
                                    "已重新加入上传队列"
                                )
                                if safe_db_commit(f"upload slow retry {task_id}"):
                                    upload_queue.put(task_id)
                            else:
                                task.status = 'error'
                                task.finished_at = datetime.now()
                                db_logger("❌ 上传持续低速，自动重试次数已用尽")
                                if final_settings.get('notify_errors', True): send_task_tg_msg(
                                    core, final_settings, task, f"❌ 上传持续低速: {task.filename}"
                                )
                        elif (core.upload_limit_hit and not core._stopped and task.status != 'cancelled'
                              and (next_remote := switch_upload_remote_on_limit(task, dest_remote))):
                            task.status = 'pending_upload'
                            task.progress = 0
                            task.upload_speed = ''
                            task.upload_eta = '自动切换中'
                            task.finished_at = None
                            db_logger(f"🔀 {dest_remote}: 账号超限，自动切换到 {next_remote}: 并重新上传")
                            if safe_db_commit(f"upload limit switch {task_id}"):
                                upload_queue.put(task_id)
                        # 🔥🔥🔥 修复逻辑：检查是“失败”还是“手动停止”
                        elif core._stopped:
                            # 仅仅记录停止日志，不要报错，不要发通知
                            resubmitted = stage_resubmitted_after_stop(task)
                            db_logger("⏹ 上传已停止，按停止后提交的操作重新入队" if resubmitted else "⏹ 上传已停止/删除")
                        elif task.status != 'cancelled':
                            task.status = 'error';
                            task.finished_at = datetime.now();
                            db_logger(f"❌ 上传失败{': ' + os.path.basename(current_upload_path) if dir_task and current_upload_path else ''}"
                                      f"{'（账号超限，无可切换的候选 remote）' if core.upload_limit_hit else ''}")
                            if final_settings.get('notify_errors', True): send_task_tg_msg(
                                core, final_settings, task, f"❌ 上传失败: {task.filename}"
                            )
                except Exception as e:
                    safe_db_rollback(f"upload exception {task_id}")
                    task = Task.query.get(task_id)
                    if not task:
                        continue
                    if core._stopped:
                        resubmitted = stage_resubmitted_after_stop(task)
                        db_logger(f"⏹ 上传中断: {e}")
                    else:
                        task.status = 'error';
                        db_logger(f"上传异常: {e}")
                        if final_settings.get('notify_errors', True): send_task_tg_msg(
                            core, final_settings, task, f"❌ 上传异常: {task.filename}"
                        )
                finally:
                    clear_running_task(task_id, core)
                    release_task_stage(task_id, 'upload')
                    safe_db_commit(f"upload finally {task_id}")
                    if not finish_pending_delete(task_id):
                        requeue_resubmitted_task(task_id, resubmitted)
                    upload_queue.task_done()
            except Exception as e:
                safe_db_rollback("upload worker")
                if task_id is not None:
                    release_task_stage(task_id, 'upload')
                    try:
                        upload_queue.task_done()
                    except Exception:
                        pass
                print(e)


# ----------------- Model & System Routes -----------------
def check_local_models_exist():
    return sensevoice_gguf_ready(os.getcwd())


@app.route('/api/model/download', methods=['POST'])
@login_required
def download_model():
    global download_proc, download_logs
    with download_lock:
        if download_proc and download_proc.poll() is None: return jsonify({"code": 409, "msg": "下载任务正在进行"})
        download_logs = ["=== 🚀 初始化 GGUF 本地模型资源下载 ==="]
        env = os.environ.copy()
        script = """
import json, os, platform, shutil, stat, subprocess, sys, tarfile, tempfile, time, urllib.request, zipfile

ROOT = os.path.join(os.getcwd(), 'models', 'sensevoice-gguf')
GGUF_DIR = os.path.join(ROOT, 'gguf')
RUNTIME_VERSION = 'runtime-llamacpp-v0.1.2'
os.makedirs(GGUF_DIR, exist_ok=True)

def log(msg):
    print(msg, flush=True)

def download(url, dest, min_size=1):
    if os.path.exists(dest) and os.path.getsize(dest) >= min_size:
        log(f"✅ 已存在，跳过: {os.path.basename(dest)}")
        return
    tmp = dest + '.part'
    for attempt in range(1, 6):
        try:
            log(f"⬇️ 下载: {os.path.basename(dest)} (尝试 {attempt}/5)")
            req = urllib.request.Request(url, headers={'User-Agent': 'scanner-web/gguf-downloader'})
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, 'wb') as f:
                shutil.copyfileobj(r, f)
            if os.path.getsize(tmp) < min_size:
                raise RuntimeError('下载文件过小')
            os.replace(tmp, dest)
            log(f"✅ 完成: {os.path.basename(dest)} ({os.path.getsize(dest) / 1048576:.1f}MB)")
            return
        except Exception as e:
            try:
                if os.path.exists(tmp): os.remove(tmp)
            except: pass
            log(f"⚠️ 下载失败: {str(e).splitlines()[0]}")
            time.sleep(5)
    raise RuntimeError(f"下载失败: {url}")

def normalized_machine():
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        return 'x64'
    if machine in ('aarch64', 'arm64'):
        return 'arm64'
    raise RuntimeError(f'暂不支持的平台架构: {platform.system().lower()}/{machine}')

def runtime_asset_name():
    system = platform.system().lower()
    machine = normalized_machine()
    if system == 'linux':
        return 'funasr-llamacpp-linux-arm64.tar.gz' if machine == 'arm64' else 'funasr-llamacpp-linux-x64.tar.gz'
    if system == 'darwin' and machine == 'arm64':
        return 'funasr-llamacpp-macos-arm64.tar.gz'
    if system == 'windows' and machine == 'x64':
        return 'funasr-llamacpp-windows-x64.zip'
    raise RuntimeError(f'暂不支持的平台: {system}/{platform.machine().lower()}')

def is_linux():
    return platform.system().lower() == 'linux'

def runtime_build_id():
    return f'{RUNTIME_VERSION} GGML_NATIVE=OFF linux/{normalized_machine()}'

def runtime_marker_path():
    return os.path.join(ROOT, f'runtime-source-build-linux-{normalized_machine()}.txt')

def stream_cmd(cmd, cwd=None, timeout=None):
    log('$ ' + ' '.join(cmd))
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for line in proc.stdout:
            line = line.strip()
            if line:
                log(line)
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError('命令超时: ' + ' '.join(cmd))
    if rc != 0:
        raise RuntimeError(f'命令失败({rc}): ' + ' '.join(cmd))

def build_runtime_from_source():
    build_id = runtime_build_id()
    marker_path = runtime_marker_path()
    binary_name = 'llama-funasr-sensevoice'
    binary_path = os.path.join(ROOT, binary_name)
    if os.path.exists(marker_path) and os.path.exists(binary_path) and os.path.getsize(binary_path) > 1024 * 1024:
        with open(marker_path, 'r', encoding='utf-8') as f:
            marker = f.read().strip()
        if marker == build_id:
            log(f'✅ Linux 本机编译 runtime 已存在，跳过编译 ({normalized_machine()})')
            return
        log(f'⚠️ runtime 架构标记不匹配，将重新编译: {marker or "empty"}')

    if os.path.exists(binary_path) and not os.path.exists(marker_path):
        log('⚠️ 发现旧 runtime 但缺少本机编译标记，将重新编译以适配当前 CPU/GLIBC')

    missing = [tool for tool in ('git', 'cmake', 'c++') if not shutil.which(tool)]
    if missing:
        raise RuntimeError('Linux 服务器需要本机编译 runtime，缺少工具: ' + ', '.join(missing))

    log(f'🛠️ Linux {normalized_machine()} 开始本机编译 GGML_NATIVE=OFF')
    with tempfile.TemporaryDirectory(prefix='sensevoice_runtime_build_') as tmpdir:
        repo = os.path.join(tmpdir, 'SenseVoice')
        stream_cmd(['git', 'clone', '--depth', '1', '--branch', RUNTIME_VERSION,
                    'https://github.com/FunAudioLLM/SenseVoice.git', repo], timeout=300)
        runtime_dir = os.path.join(repo, 'runtime', 'llama.cpp')
        stream_cmd(['cmake', '-B', 'build', '-DCMAKE_BUILD_TYPE=Release', '-DGGML_NATIVE=OFF', '-DLLAMA_CURL=OFF'],
                   cwd=runtime_dir, timeout=300)
        stream_cmd(['cmake', '--build', 'build', '-j', '2', '--target', 'llama-funasr-sensevoice'],
                   cwd=runtime_dir, timeout=1200)
        built = os.path.join(runtime_dir, 'build', 'bin', binary_name)
        if not os.path.exists(built):
            raise RuntimeError('编译完成但未找到 llama-funasr-sensevoice')
        shutil.copy2(built, binary_path)
        os.chmod(binary_path, os.stat(binary_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        with open(marker_path, 'w', encoding='utf-8') as f:
            f.write(build_id + '\\n')
        log(f'✅ Linux 本机编译 runtime 编译完成 ({normalized_machine()})')

def latest_runtime_url(asset_name):
    try:
        req = urllib.request.Request('https://api.github.com/repos/FunAudioLLM/SenseVoice/releases/latest', headers={'User-Agent': 'scanner-web/gguf-downloader'})
        with urllib.request.urlopen(req, timeout=30) as r:
            release = json.load(r)
        for asset in release.get('assets', []):
            if asset.get('name') == asset_name:
                return asset.get('browser_download_url')
    except Exception as e:
        log(f"⚠️ 获取最新 release 失败，使用固定版本: {str(e).splitlines()[0]}")
    return f'https://github.com/FunAudioLLM/SenseVoice/releases/download/{RUNTIME_VERSION}/{asset_name}'

def extract_runtime(archive_path):
    log('📦 解压 llama.cpp runtime...')
    with tempfile.TemporaryDirectory(prefix='sensevoice_runtime_') as tmpdir:
        if archive_path.endswith('.zip'):
            with zipfile.ZipFile(archive_path) as z:
                z.extractall(tmpdir)
        else:
            with tarfile.open(archive_path, 'r:gz') as t:
                t.extractall(tmpdir)

        binary_name = 'llama-funasr-sensevoice.exe' if platform.system().lower() == 'windows' else 'llama-funasr-sensevoice'
        script_name = 'download-funasr-model.sh'
        found_binary = None
        found_script = None
        for dirpath, _, filenames in os.walk(tmpdir):
            for filename in filenames:
                full = os.path.join(dirpath, filename)
                if filename == binary_name:
                    found_binary = full
                elif filename == script_name:
                    found_script = full
        if not found_binary:
            raise RuntimeError('runtime 包中未找到 llama-funasr-sensevoice')
        shutil.copy2(found_binary, os.path.join(ROOT, binary_name))
        if found_script:
            shutil.copy2(found_script, os.path.join(ROOT, script_name))
        if platform.system().lower() != 'windows':
            for name in (binary_name, script_name):
                path = os.path.join(ROOT, name)
                if os.path.exists(path):
                    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        log('✅ runtime 已就绪')

if is_linux():
    build_runtime_from_source()
else:
    asset = runtime_asset_name()
    archive = os.path.join(ROOT, asset)
    download(latest_runtime_url(asset), archive, 1024 * 1024)
    extract_runtime(archive)
download('https://huggingface.co/FunAudioLLM/SenseVoiceSmall-GGUF/resolve/main/sensevoice-small-q8.gguf', os.path.join(GGUF_DIR, 'sensevoice-small-q8.gguf'), 100 * 1024 * 1024)
download('https://huggingface.co/FunAudioLLM/fsmn-vad-GGUF/resolve/main/fsmn-vad.gguf', os.path.join(GGUF_DIR, 'fsmn-vad.gguf'), 100 * 1024)
log('🎉 GGUF 本地模型资源下载完成')
"""

        def run():
            global download_proc;
            download_proc = subprocess.Popen([sys.executable, '-u', '-c', script], stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, text=True, env=env)
            for l in download_proc.stdout: download_logs.append(l.strip()); (
                download_logs.pop(0) if len(download_logs) > 500 else None)
            download_proc.wait();
            download_logs.append("=== ✅ 成功 ===" if download_proc.returncode == 0 else "=== ❌ 失败 ===")

        threading.Thread(target=run, daemon=True).start()
        return jsonify({"code": 200})


@app.route('/api/model/log', methods=['GET'])
@login_required
def get_download_log(): return jsonify(
    {"code": 200, "running": (download_proc and download_proc.poll() is None), "logs": "\n".join(download_logs)})


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated: return redirect(monitor_login_return() or url_for('index'))
    if request.method == 'POST':
        u = request.form.get('username');
        p = request.form.get('password');
        ip = request.remote_addr
        is_b, w = check_ip_ban(ip)
        if is_b: return render_template('login.html', error=f"⚠️ IP封禁中，剩余 {w} 分钟")
        user = User.query.get(u)
        if user and check_password_hash(user.password_hash, p): reset_login_fail(ip); login_user(user,
                                                                                                 remember=True); return redirect(
            monitor_login_return() or url_for('index'))
        record_login_fail(ip);
        time.sleep(1);
        return render_template('login.html', error="❌ 用户名或密码错误")
    return render_template('login.html')


@app.route('/logout')
@login_required
def logout(): logout_user(); return redirect(url_for('login'))


def remove_legacy_config():
    """Delete settings rows for features that were removed (run once at startup)."""
    try:
        removed = Config.query.filter(Config.key.in_(LEGACY_CONFIG_KEYS)).delete(synchronize_session=False)
        db.session.commit()
        return removed
    except Exception:
        db.session.rollback()
        return 0


def downloader_template_context():
    config = get_final_config(None)
    return {
        # New downloads default to Scanner's own download root so they get scanned.
        'downloader_default_dir': str(config.get('scan_path') or '').strip(),
        'downloader_asset_version': int(max(
            os.path.getmtime(os.path.join(APP_ROOT, 'static', name))
            for name in ('downloader.js', 'downloader.css')
        )),
        'project_url': PROJECT_URL,
    }


@app.route('/')
@login_required
def index():
    return render_template('index.html', server_ip=get_masked_server_ip(), **downloader_template_context())


@app.route('/downloader')
@login_required
def downloader_page():
    """内置下载器单独成页（下载器底部「单独打开」）。"""
    return render_template('downloader.html', **downloader_template_context())


@app.route('/aria2/')
@login_required
def legacy_aria2_page():
    # 旧版 AriaNg 入口已移除，书签跳到独立下载器页面
    return redirect(url_for('downloader_page'))


def get_scanner_api_token():
    token = get_final_config(None).get('api_token', '8pUoqOTHhEAhRnacl3c19')
    token_path = os.path.join(APP_ROOT, '.token_secret')
    if os.path.exists(token_path):
        try:
            with open(token_path) as token_file:
                token = token_file.read().strip()
        except OSError:
            pass
    return str(token or '')


def strip_aria2_rpc_token(params):
    if not isinstance(params, list):
        return []
    if params and isinstance(params[0], str) and params[0].startswith('token:'):
        return params[1:]
    return params


def get_discarded_download_name(method, params):
    # 只拦截单文件 URI 下载请求；BT/Metalink 种子任务保持原样。
    if method != 'aria2.addUri':
        return ''
    args = strip_aria2_rpc_token(params)
    config = get_final_config(None)
    uris = next((item for item in args if isinstance(item, list)), [])
    options = next((item for item in args if isinstance(item, dict)), {})
    out_name = str(options.get('out') or '').strip()
    if out_name:
        return out_name if is_enabled_discard_name(out_name, config) else ''
    uri_names = [str(uri) for uri in uris if isinstance(uri, str) and uri.strip()]
    if not uri_names or not all(is_enabled_discard_name(uri, config) for uri in uri_names):
        return ''
    return uri_names[0]


def make_fake_gid():
    return secrets.token_hex(8)


def plan_aria2_rpc_command(command):
    """决定单条 RPC 命令是转发、丢弃，还是部分丢弃（system.multicall）。"""
    plan = {'forward': command, 'gid': '', 'multicall': None}
    if not isinstance(command, dict):
        return plan

    blocked = disk_guard_blocked_response(command)
    if blocked:
        plan['forward'] = None
        plan['response'] = blocked
        return plan

    method = command.get('method')
    if method == 'system.multicall':
        args = strip_aria2_rpc_token(command.get('params'))
        inner_calls = args[0] if args and isinstance(args[0], list) else None
        if not inner_calls:
            return plan
        kept = []
        placeholders = {}
        for index, call in enumerate(inner_calls):
            if not isinstance(call, dict):
                kept.append((index, call))
                continue
            name = get_discarded_download_name(call.get('methodName'), call.get('params'))
            if name:
                placeholders[index] = make_fake_gid()
                print(f"🚫 已丢弃下载请求（后缀规则）: {name}")
            elif take_subtitle_download(call.get('methodName'), call.get('params')):
                placeholders[index] = make_fake_gid()
            else:
                kept.append((index, call))
        if not placeholders:
            return plan
        plan['multicall'] = {
            'total': len(inner_calls),
            'kept_indices': [index for index, _ in kept],
            'placeholders': placeholders
        }
        if not kept:
            plan['forward'] = None
        else:
            reduced = dict(command)
            reduced['params'] = [[call for _, call in kept]]
            plan['forward'] = reduced
        return plan

    name = get_discarded_download_name(method, command.get('params'))
    if name:
        print(f"🚫 已丢弃下载请求（后缀规则）: {name}")
        plan['forward'] = None
        plan['gid'] = make_fake_gid()
    elif take_subtitle_download(method, command.get('params')):
        plan['forward'] = None
        plan['gid'] = make_fake_gid()
    return plan


def take_subtitle_download(method, params):
    """字幕 addUri 不转发给 Aria2，直接放进隐式字幕队列；返回是否已接管。"""
    name = get_subtitle_download_name(method, params)
    if not name:
        return False
    args = strip_aria2_rpc_token(params)
    uris = next((item for item in args if isinstance(item, list)), [])
    options = next((item for item in args if isinstance(item, dict)), {})
    options = {k: v for k, v in options.items() if k not in ('gid', 'pause')}
    display = subtitle_uri_filename(name) if '://' in name else os.path.basename(name.replace('\\', '/'))
    if enqueue_subtitle_download(uris, options, display or name):
        print(f"📝 字幕下载已转入字幕队列: {display or name}")
    return True


def build_local_rpc_response(command, plan):
    if plan.get('response'):
        return plan['response']
    command_id = command.get('id') if isinstance(command, dict) else None
    multicall = plan.get('multicall')
    if multicall and plan.get('forward') is None:
        result = [[multicall['placeholders'][index]] for index in range(multicall['total'])]
    else:
        result = plan.get('gid') or make_fake_gid()
    return {'jsonrpc': '2.0', 'id': command_id, 'result': result}


def merge_multicall_result(plan, response_item):
    multicall = plan.get('multicall')
    if not multicall or not isinstance(response_item, dict) or 'result' not in response_item:
        return response_item
    upstream = response_item.get('result')
    if not isinstance(upstream, list):
        return response_item
    merged = []
    upstream_iter = iter(upstream)
    for index in range(multicall['total']):
        if index in multicall['placeholders']:
            merged.append([multicall['placeholders'][index]])
        else:
            merged.append(next(upstream_iter, [None]))
    response_item = dict(response_item)
    response_item['result'] = merged
    return response_item


@app.route('/api/aria2/jsonrpc', methods=['POST'])
@login_required
def aria2_jsonrpc_proxy():
    payload = request.get_json(silent=True)
    if not isinstance(payload, (dict, list)):
        return jsonify({'code': 400, 'msg': 'Aria2 RPC 请求格式无效'}), 400

    port, secret = get_aria2_rpc_config()
    is_batch = isinstance(payload, list)
    commands = payload if is_batch else [payload]

    plans = [plan_aria2_rpc_command(command) for command in commands]
    record_manual_aria2_controls([command for command, plan in zip(commands, plans) if not plan.get('response')])
    filtered = any(plan['forward'] is not commands[index] for index, plan in enumerate(plans))
    forward_commands = [plan['forward'] for plan in plans if plan['forward'] is not None]

    if not forward_commands:
        responses = [build_local_rpc_response(command, plan) for command, plan in zip(commands, plans)]
        return jsonify(responses if is_batch else responses[0])

    for command in forward_commands:
        add_aria2_rpc_token(command, secret)
    forward_payload = forward_commands if is_batch else forward_commands[0]

    try:
        response = requests.post(
            f'http://127.0.0.1:{port}/jsonrpc', json=forward_payload, timeout=(3, 30)
        )
    except requests.RequestException:
        return jsonify({'code': 502, 'msg': '无法连接本机 Aria2 RPC'}), 502

    if not filtered:
        return response.content, response.status_code, {
            'Content-Type': response.headers.get('Content-Type', 'application/json')
        }

    try:
        upstream = response.json()
    except ValueError:
        return response.content, response.status_code, {
            'Content-Type': response.headers.get('Content-Type', 'application/json')
        }

    upstream_items = upstream if isinstance(upstream, list) else [upstream]
    by_id = {}
    for item in upstream_items:
        if isinstance(item, dict) and item.get('id') is not None:
            by_id[str(item['id'])] = item

    merged = []
    position = 0
    for command, plan in zip(commands, plans):
        if plan['forward'] is None:
            merged.append(build_local_rpc_response(command, plan))
            continue
        command_id = plan['forward'].get('id') if isinstance(plan['forward'], dict) else None
        item = by_id.get(str(command_id)) if command_id is not None else None
        if item is None:
            item = upstream_items[position] if position < len(upstream_items) else {}
        position += 1
        merged.append(merge_multicall_result(plan, item))

    return jsonify(merged if is_batch else merged[0]), response.status_code


@app.route('/settings_page')
@login_required
def settings_page(): return render_template('settings.html', app_version=APP_VERSION)


DOWNLOADER_TASK_FIELDS = [
    'gid', 'status', 'totalLength', 'completedLength', 'downloadSpeed', 'uploadSpeed',
    'connections', 'numSeeders', 'errorCode', 'errorMessage', 'dir', 'bittorrent',
    'infoHash', 'followedBy', 'belongsTo',
]
# Rows shown per waiting/stopped list. Aria2 only keeps `max-download-result`
# stopped records (default 1000), so the bundled aria2.conf raises it to match.
DOWNLOADER_LIST_LIMIT = 5000
DOWNLOADER_LIST_CALLS = {
    'active': lambda: ('aria2.tellActive', [DOWNLOADER_TASK_FIELDS]),
    'waiting': lambda: ('aria2.tellWaiting', [0, DOWNLOADER_LIST_LIMIT, DOWNLOADER_TASK_FIELDS]),
    'stopped': lambda: ('aria2.tellStopped', [0, DOWNLOADER_LIST_LIMIT, DOWNLOADER_TASK_FIELDS]),
}
# Reading `files` costs Aria2 ~2ms per task (hundreds of mirror URIs), so list rows
# reuse a per-GID summary of the first file; it is only fetched for unseen GIDs.
DOWNLOADER_FILE_CACHE_MAX = 20000
downloader_file_cache = {}
downloader_file_cache_lock = threading.Lock()


def aria2_multicall(calls):
    """Run several Aria2 RPC calls in one request; returns each call's result in order."""
    port, secret = get_aria2_rpc_config()
    command = {'jsonrpc': '2.0', 'id': 'scanner-downloader', 'method': 'system.multicall',
               'params': [[{'methodName': method, 'params': list(params)} for method, params in calls]]}
    add_aria2_rpc_token(command, secret)
    response = requests.post(f'http://127.0.0.1:{port}/jsonrpc', json=command, timeout=(3, 30))
    response.raise_for_status()
    payload = response.json()
    if payload.get('error'):
        raise RuntimeError(payload['error'].get('message') or 'Aria2 RPC 返回错误')
    return [item[0] if isinstance(item, list) and item else item for item in payload.get('result') or []]


def summarize_aria2_files(files):
    files = files or []
    summary = {'fileCount': len(files), 'files': []}
    if files:
        first = dict(files[0])
        first['uris'] = (first.get('uris') or [])[:1]
        summary['files'] = [first]
    return summary


def attach_aria2_file_summaries(tasks):
    """Add the first-file summary to each task, calling aria2.getFiles only for unseen GIDs.

    The summary is used for the row name and retry/detail fetch the full task, so the
    cached per-file progress may be stale without affecting the list.
    """
    with downloader_file_cache_lock:
        summaries = {t['gid']: downloader_file_cache[t['gid']] for t in tasks if t.get('gid') in downloader_file_cache}
    missing = [t['gid'] for t in tasks if t.get('gid') and t['gid'] not in summaries]
    for start in range(0, len(missing), 200):
        batch = missing[start:start + 200]
        for gid, files in zip(batch, aria2_multicall([('aria2.getFiles', [gid]) for gid in batch])):
            if isinstance(files, list):
                summaries[gid] = summarize_aria2_files(files)
    with downloader_file_cache_lock:
        for gid in missing:
            summary = summaries.get(gid)
            # Names are unresolved until Aria2 learns them (e.g. magnets); re-read those later.
            if summary and summary['files'] and summary['files'][0].get('path'):
                downloader_file_cache[gid] = summary
        while len(downloader_file_cache) > DOWNLOADER_FILE_CACHE_MAX:
            downloader_file_cache.pop(next(iter(downloader_file_cache)))
    for task in tasks:
        task.update(summaries.get(task.get('gid')) or {'fileCount': 0, 'files': []})
    return tasks


def slim_aria2_task(task):
    slim = dict(task)
    bittorrent = task.get('bittorrent')
    if isinstance(bittorrent, dict):
        slim['bittorrent'] = {'info': bittorrent.get('info') or {}, 'mode': bittorrent.get('mode')}
    return slim


# Global Aria2 options the built-in downloader may change. They are applied with
# aria2.changeGlobalOption and also written to aria2.conf so they survive restarts.
ARIA2_PERSISTED_OPTIONS = {
    'max-concurrent-downloads': re.compile(r'^[1-9]\d{0,2}$'),
    'max-overall-download-limit': re.compile(r'^\d{1,10}[KM]?$'),
    'max-overall-upload-limit': re.compile(r'^\d{1,10}[KM]?$'),
    'user-agent': re.compile(r'^[^\r\n\x00]{1,512}$'),
}


def write_aria2_config_options(path, options):
    """Replace or append `key=value` lines in aria2.conf, keeping comments and order."""
    with open(path, encoding='utf-8') as config_file:
        lines = config_file.read().splitlines()
    pending = dict(options)
    for index, raw_line in enumerate(lines):
        key = raw_line.split('=', 1)[0].strip()
        if '=' in raw_line and not raw_line.lstrip().startswith('#') and key in pending:
            lines[index] = f'{key}={pending.pop(key)}'
    if pending:
        lines.append('')
        lines.append('# Scanner 下载器设置')
        lines.extend(f'{key}={value}' for key, value in pending.items())
    tmp_path = path + '.scanner-tmp'
    with open(tmp_path, 'w', encoding='utf-8') as config_file:
        config_file.write('\n'.join(lines) + '\n')
    shutil.copymode(path, tmp_path)
    os.replace(tmp_path, path)


@app.route('/api/aria2/global_options', methods=['POST'])
@login_required
def aria2_save_global_options():
    data = request.get_json(silent=True) or {}
    options = {}
    for key, value in data.items():
        pattern = ARIA2_PERSISTED_OPTIONS.get(key)
        value = str(value).strip()
        if not pattern or not pattern.match(value):
            return jsonify({'code': 400, 'msg': f'无效的 Aria2 设置: {key}'}), 400
        options[key] = value
    if not options:
        return jsonify({'code': 400, 'msg': '没有需要保存的设置'}), 400
    try:
        aria2_multicall([('aria2.changeGlobalOption', [options])])
    except (requests.RequestException, ValueError, RuntimeError) as e:
        return jsonify({'code': 502, 'msg': f'Aria2 应用设置失败: {e}'}), 502
    try:
        write_aria2_config_options(ARIA2_CONFIG_PATH, options)
    except OSError as e:
        return jsonify({'code': 500, 'msg': f'已即时生效，但写入配置文件失败: {e}', 'applied': True}), 500
    return jsonify({'code': 200, 'msg': '设置已生效并写入配置文件'})


RENAMABLE_ARIA2_STATUSES = ('active', 'waiting', 'paused')
ARIA2_PAUSE_WAIT_SECONDS = 10


def validate_download_filename(name):
    """Return an error message for an unusable single-file download name, or ''."""
    if not name:
        return '文件名不能为空'
    if name in ('.', '..') or any(ch in name for ch in '/\\\x00\r\n'):
        return '文件名不能包含路径分隔符或控制字符'
    if len(name.encode('utf-8')) > 255:
        return '文件名过长（最多 255 字节）'
    if name.lower().endswith('.aria2'):
        return '文件名不能以 .aria2 结尾'
    return ''


def wait_aria2_paused(gid):
    deadline = time.time() + ARIA2_PAUSE_WAIT_SECONDS
    while time.time() < deadline:
        if call_aria2_rpc('aria2.tellStatus', [gid, ['status']]).get('status') != 'active':
            return True
        time.sleep(0.1)
    return False


def rename_aria2_download(gid, name):
    """Rename an unfinished single-file download without losing progress.

    Changing `out` on a running task makes Aria2 restart from zero into a new file,
    so the task is paused first, the partial file and its .aria2 control file are
    renamed, `out` is updated and the task is resumed. Returns (http_code, message).
    空闲自动开始在改名期间暂停动作，避免把临时暂停的任务提前开始。
    """
    with aria2_control_hold():
        return _rename_aria2_download(gid, name)


def _rename_aria2_download(gid, name):
    status = call_aria2_rpc('aria2.tellStatus', [gid, ['gid', 'status', 'dir', 'files', 'bittorrent']])
    if status.get('status') not in RENAMABLE_ARIA2_STATUSES:
        return 400, '只能修改下载中或等待中任务的文件名'
    files = status.get('files') or []
    if status.get('bittorrent') or len(files) != 1:
        return 400, 'BT 任务和多文件任务不支持修改文件名'
    old_path = str(files[0].get('path') or '')
    base_dir = str(status.get('dir') or '')
    directory = os.path.dirname(old_path) if old_path else base_dir
    if not directory:
        return 400, '无法确定任务的保存目录'
    new_path = os.path.join(directory, name)
    # `out` is relative to `dir`; keep any sub-folder the original name had.
    sub_dir = os.path.relpath(directory, base_dir) if base_dir else '.'
    new_out = name if sub_dir in ('.', '') or sub_dir.startswith('..') else sub_dir.replace('\\', '/') + '/' + name
    if old_path and os.path.abspath(old_path) == os.path.abspath(new_path):
        return 200, '文件名未变化'
    if os.path.exists(new_path) or os.path.exists(new_path + '.aria2'):
        return 409, '目标文件已存在，请换一个文件名'

    was_running = status['status'] in ('active', 'waiting')
    resume_at_front = status['status'] == 'active'
    active_before = set()
    if resume_at_front:
        active_before = {item.get('gid') for item in call_aria2_rpc('aria2.tellActive', [['gid']]) or []}
    if was_running:
        call_aria2_rpc('aria2.forcePause', [gid])
        if not wait_aria2_paused(gid):
            call_aria2_rpc('aria2.unpause', [gid])
            return 504, 'Aria2 暂停任务超时，未修改文件名'
    moved = []
    try:
        for suffix in ('', '.aria2'):
            if old_path and os.path.exists(old_path + suffix):
                os.rename(old_path + suffix, new_path + suffix)
                moved.append(suffix)
        try:
            call_aria2_rpc('aria2.changeOption', [gid, {'out': new_out}])
        except RuntimeError:
            for suffix in reversed(moved):
                os.rename(new_path + suffix, old_path + suffix)
            raise
    finally:
        if was_running:
            call_aria2_rpc('aria2.unpause', [gid])
            if resume_at_front:
                try:
                    reclaim_aria2_slot(gid, active_before)
                except RuntimeError:
                    pass
        with downloader_file_cache_lock:
            downloader_file_cache.pop(gid, None)
    return 200, '文件名已修改'


def reclaim_aria2_slot(gid, active_before):
    """Give the slot freed by the rename pause back to `gid`.

    While the task was paused, Aria2 may have started the next waiting task. Put
    `gid` first in line, pause the newcomers so it starts, then queue them right
    behind it again, so the queue looks as if the rename never happened.
    """
    call_aria2_rpc('aria2.changePosition', [gid, 0, 'POS_SET'])
    stolen = [item.get('gid') for item in call_aria2_rpc('aria2.tellActive', [['gid']]) or []
              if item.get('gid') not in active_before and item.get('gid') != gid]
    for other in stolen:
        call_aria2_rpc('aria2.forcePause', [other])
    for other in stolen:
        wait_aria2_paused(other)
    deadline = time.time() + ARIA2_PAUSE_WAIT_SECONDS
    while stolen and time.time() < deadline:
        if call_aria2_rpc('aria2.tellStatus', [gid, ['status']]).get('status') == 'active':
            break
        time.sleep(0.1)
    for position, other in enumerate(stolen):
        call_aria2_rpc('aria2.unpause', [other])
        call_aria2_rpc('aria2.changePosition', [other, position, 'POS_SET'])


@app.route('/api/aria2/rename', methods=['POST'])
@login_required
def aria2_rename_download():
    data = request.get_json(silent=True) or {}
    gid = str(data.get('gid') or '').strip()
    name = str(data.get('name') or '').strip()
    if not re.fullmatch(r'[0-9a-fA-F]{1,16}', gid):
        return jsonify({'code': 400, 'msg': '无效的任务 GID'}), 400
    error = validate_download_filename(name)
    if not error and is_enabled_discard_name(name, get_final_config(None)):
        error = '该后缀会被下载丢弃规则删除，请换一个文件名'
    if error:
        return jsonify({'code': 400, 'msg': error}), 400
    try:
        code, msg = rename_aria2_download(gid, name)
    except RuntimeError as e:
        return jsonify({'code': 502, 'msg': str(e)}), 502
    except OSError as e:
        return jsonify({'code': 500, 'msg': f'重命名文件失败: {e}'}), 500
    return jsonify({'code': code, 'msg': msg}), code


# 下载器删除：下载中/等待中/暂停、出错和已移除的任务连同未完成的残留文件一起删除；
# 已完成（含已下完在做种的 BT）只删记录，文件留给检测上传流程。Aria2 对暂停任务的
# forceRemove 不触发 on-download-stop，所以残留文件由这里删除，而不是依赖 delete.sh。
ARIA2_REMOVE_RUNNING_STATUSES = ('active', 'waiting', 'paused')
ARIA2_REMOVE_FILE_STATUSES = ARIA2_REMOVE_RUNNING_STATUSES + ('error', 'removed')
# 11/12：同一文件或种子正由其他任务下载；13：目标文件已存在。这些路径不属于本任务，不能删。
ARIA2_FOREIGN_FILE_ERROR_CODES = ('11', '12', '13')
ARIA2_REMOVE_STATUS_KEYS = ['gid', 'status', 'dir', 'files', 'bittorrent',
                            'totalLength', 'completedLength', 'errorCode']
ARIA2_REMOVE_MAX_GIDS = 5000


def path_strictly_inside(path, root):
    try:
        return path != root and os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def aria2_entry_finished(entry):
    try:
        total = int(entry.get('totalLength') or 0)
        done = int(entry.get('completedLength') or 0)
    except (TypeError, ValueError):
        return False
    return total > 0 and done >= total


def aria2_residual_targets(entry, scan_path):
    """未完成下载在 scan_path 内的残留：返回 (文件列表, [(删空后要清理的目录, 不越过的上级)])。

    只认有 .aria2 控制文件的下载（与 delete.sh 相同的判据），已下完、
    路径属于其他任务或在 scan_path 外的一律不动。
    """
    if not isinstance(entry, dict) or entry.get('status') not in ARIA2_REMOVE_FILE_STATUSES:
        return [], []
    if str(entry.get('errorCode') or '0') in ARIA2_FOREIGN_FILE_ERROR_CODES or aria2_entry_finished(entry):
        return [], []
    scan_root = os.path.realpath(str(scan_path or '').strip() or os.sep)
    if not scan_path or scan_root == os.path.realpath(os.sep):
        return [], []
    task_dir = os.path.realpath(str(entry.get('dir') or '')) if entry.get('dir') else ''
    paths = []
    for item in entry.get('files') or []:
        path = str((item or {}).get('path') or '') if isinstance(item, dict) else ''
        if path and os.path.isabs(path) and not os.path.basename(path).startswith('[METADATA]'):
            paths.append(os.path.realpath(path))
    paths = [p for p in dict.fromkeys(paths) if path_strictly_inside(p, scan_root)]

    targets, dirs = [], []
    bittorrent = entry.get('bittorrent')
    if isinstance(bittorrent, dict):
        name = str((bittorrent.get('info') or {}).get('name') or '')
        if not name or not task_dir or os.sep in name or (os.altsep and os.altsep in name) or name in ('.', '..'):
            return [], []
        root = os.path.join(task_dir, name)
        control = root + '.aria2'
        if not path_strictly_inside(root, scan_root) or not os.path.isfile(control):
            return [], []
        targets = [p for p in paths if p == root or path_strictly_inside(p, root)] + [control]
        if os.path.isdir(root):
            dirs.append((root, task_dir))
    else:
        for path in paths:
            control = path + '.aria2'
            if os.path.isfile(control):
                targets.extend([path, control])
                parent = os.path.dirname(path)
                if task_dir and path_strictly_inside(parent, task_dir) and path_strictly_inside(parent, scan_root):
                    dirs.append((parent, task_dir))
    return targets, dirs


def remove_empty_dirs(root, stop):
    """自底向上删掉 root 内（含 root）的空目录，不越过 stop。"""
    if not os.path.isdir(root) or not path_strictly_inside(root, stop):
        return
    for current, _, _ in sorted(os.walk(root), key=lambda item: -len(item[0])):
        try:
            os.rmdir(current)
        except OSError:
            pass
    parent = os.path.dirname(root)
    while path_strictly_inside(parent, stop):
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


def delete_aria2_residual_files(entry, scan_path, busy_paths=()):
    targets, dirs = aria2_residual_targets(entry, scan_path)
    if any(target in busy_paths for target in targets):
        return 0
    deleted = 0
    for target in targets:
        try:
            if os.path.isfile(target) or os.path.islink(target):
                os.remove(target)
                deleted += 1
        except FileNotFoundError:
            pass  # on-download-stop 的 delete.sh 可能已经删掉
    for directory, stop in dirs:
        remove_empty_dirs(directory, stop)
    return deleted


def remove_aria2_downloads(gids):
    """删除下载任务；返回 {'removed', 'files', 'failed': [{'gid', 'msg'}]}。"""
    scan_path = str(get_final_config(None).get('scan_path') or '').strip()
    removed, files = 0, 0
    failed: list = []
    entries = {}
    for gid in gids:
        try:
            entries[gid] = call_aria2_rpc('aria2.tellStatus', [gid, ARIA2_REMOVE_STATUS_KEYS]) or {}
        except RuntimeError as e:
            failed.append({'gid': gid, 'msg': str(e)})

    running = [gid for gid, entry in entries.items() if entry.get('status') in ARIA2_REMOVE_RUNNING_STATUSES]
    for gid in running:
        try:
            call_aria2_rpc('aria2.forceRemove', [gid])
        except RuntimeError as e:
            failed.append({'gid': gid, 'msg': str(e)})
            entries.pop(gid, None)
    # 等 Aria2 真正停下、释放文件后再删，避免文件被重新写回
    pending = {gid for gid in running if gid in entries}
    deadline = time.time() + ARIA2_PAUSE_WAIT_SECONDS
    while pending and time.time() < deadline:
        for gid in list(pending):
            try:
                status = (call_aria2_rpc('aria2.tellStatus', [gid, ['status']]) or {}).get('status')
            except RuntimeError:
                status = 'removed'
            if status not in ARIA2_REMOVE_RUNNING_STATUSES:
                pending.discard(gid)
        if pending:
            time.sleep(0.1)
    for gid in pending:
        failed.append({'gid': gid, 'msg': 'Aria2 停止任务超时，未删除文件'})
        entries.pop(gid, None)

    # 已结束记录的路径可能已被重试出的新任务接着用，那些路径不能删
    busy = set()
    live, live_error = [], ''
    if any(entry.get('status') not in ARIA2_REMOVE_RUNNING_STATUSES for entry in entries.values()):
        try:
            live = list(call_aria2_rpc('aria2.tellActive', [['gid', 'files']]) or [])
            live += list_aria2_waiting(['gid', 'files'])
        except RuntimeError as e:
            live = None
            live_error = str(e)
        for item in live or []:
            if item.get('gid') in entries:
                continue
            for f in item.get('files') or []:
                if isinstance(f, dict) and f.get('path'):
                    busy.add(os.path.realpath(str(f['path'])))

    for gid, entry in entries.items():
        stopped = entry.get('status') not in ARIA2_REMOVE_RUNNING_STATUSES
        if stopped and live is None:
            failed.append({'gid': gid, 'msg': f'无法确认文件是否被其他任务占用: {live_error}'})
            continue
        try:
            files += delete_aria2_residual_files(entry, scan_path, busy if stopped else ())
        except OSError as e:
            failed.append({'gid': gid, 'msg': f'删除残留文件失败: {e}'})
            continue
        try:
            call_aria2_rpc('aria2.removeDownloadResult', [gid])
        except RuntimeError as e:
            failed.append({'gid': gid, 'msg': str(e)})
            continue
        removed += 1
        with downloader_file_cache_lock:
            downloader_file_cache.pop(gid, None)
    if files:
        print(f"🗑️ 下载器删除 {removed} 个任务，清理残留文件 {files} 个")
    return {'removed': removed, 'files': files, 'failed': failed}


@app.route('/api/aria2/remove', methods=['POST'])
@login_required
def aria2_remove_downloads():
    gids = (request.get_json(silent=True) or {}).get('gids')
    if (not isinstance(gids, list) or not gids or len(gids) > ARIA2_REMOVE_MAX_GIDS
            or not all(isinstance(g, str) and re.fullmatch(r'[0-9A-Za-z]{1,16}', g) for g in gids)):
        return jsonify({'code': 400, 'msg': '无效的任务 GID'}), 400
    result = remove_aria2_downloads(list(dict.fromkeys(gids)))
    return jsonify(dict(result, code=200))


@app.route('/api/aria2/task_list', methods=['POST'])
@login_required
def aria2_task_list():
    list_id = str((request.get_json(silent=True) or {}).get('list') or 'active')
    if list_id not in DOWNLOADER_LIST_CALLS:
        return jsonify({'code': 400, 'msg': '未知的下载列表'}), 400
    try:
        stat, tasks = aria2_multicall([('aria2.getGlobalStat', []), DOWNLOADER_LIST_CALLS[list_id]()])
        if not isinstance(tasks, list):
            return jsonify({'code': 502, 'msg': (tasks or {}).get('message') or 'Aria2 返回异常'}), 502
        if list_id == 'waiting':
            tasks = [task for task in tasks if task.get('status') != 'active']
        tasks = attach_aria2_file_summaries([slim_aria2_task(task) for task in tasks])
        if list_id == 'waiting':
            guard_gids = disk_guard_paused_gids()
            with download_stall_lock:
                for task in tasks:
                    if task.get('status') == 'paused' and task.get('gid') in download_stall_paused:
                        task['stallPaused'] = True
                    if task.get('status') == 'paused' and task.get('gid') in guard_gids:
                        task['diskGuardPaused'] = True
    except (requests.RequestException, ValueError, RuntimeError) as e:
        return jsonify({'code': 502, 'msg': f'无法读取 Aria2 任务: {e}'}), 502
    return jsonify({'code': 200, 'stat': stat, 'tasks': tasks, 'disk_guard': disk_guard_status()})


@app.route('/api/trigger', methods=['POST'])
def trigger():
    if request.headers.get('X-API-Token') != get_scanner_api_token(): return jsonify({"code": 403}), 403
    req = request.json or {}
    path = req.get('path')
    aria_gid = str(req.get('gid') or '').strip()
    upload_remote = str(req.get('upload_remote') or '').strip().rstrip(':')
    if upload_remote and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', upload_remote):
        return jsonify({"code": 400, "msg": "远端名只能包含字母、数字、下划线和连字符"}), 400
    task, created = create_trigger_task(
        path, req.get('file_count', 1), upload_remote, aria_gid, 'Aria2 完成回调'
    )
    if not task:
        return jsonify({"code": 400}), 400
    return jsonify({"code": 200, "task_id": task.id, "duplicate": not created})


@app.route('/api/status', methods=['GET'])
def scanner_status():
    # Read-only busy/idle probe for external orchestration (multi-server
    # automation, media organizers, dashboards). Auth matches /api/trigger:
    # shared X-API-Token, no login session. Never mutates state.
    if request.headers.get('X-API-Token') != get_scanner_api_token():
        return jsonify({"code": 403}), 403

    detect_states = ('pending', 'processing')
    upload_states = ('pending_upload', 'uploading')
    detect_pending = 0
    upload_pending = 0
    db_ok = True
    try:
        detect_pending = Task.query.filter(Task.status.in_(detect_states)).count()
        upload_pending = Task.query.filter(Task.status.in_(upload_states)).count()
    except Exception:
        db_ok = False
        safe_db_rollback('scanner_status')

    try:
        in_memory_active = len(get_active_task_ids())
    except Exception:
        in_memory_active = 0

    aria2_ok = False
    aria2_active = None
    aria2_waiting = None
    aria2_paused = None
    aria2_waiting_runnable = None
    try:
        stat = call_aria2_rpc('aria2.getGlobalStat', [])
        aria2_active = int(stat['numActive'])
        aria2_waiting = int(stat['numWaiting'])
        if aria2_active < 0 or aria2_waiting < 0:
            raise ValueError('Aria2 returned negative counters')
        aria2_paused = 0
        aria2_waiting_runnable = 0
        for offset in range(0, aria2_waiting, 100):
            length = min(100, aria2_waiting - offset)
            items = call_aria2_rpc('aria2.tellWaiting', [offset, length, ['status']])
            if not isinstance(items, list) or len(items) != length:
                raise ValueError('Aria2 waiting list changed during status probe')
            for item in items:
                if item.get('status') == 'paused':
                    aria2_paused += 1
                elif item.get('status') == 'waiting':
                    aria2_waiting_runnable += 1
                else:
                    raise ValueError('Aria2 returned unknown waiting status')
        aria2_ok = True
    except Exception:
        aria2_ok = False

    scanner_busy = (detect_pending + upload_pending + in_memory_active) > 0
    subtitle_pending, subtitle_running = subtitle_download_counts()
    # Fail-safe: if aria2 or the DB cannot be read we cannot PROVE idleness, so
    # report busy. A caller must never act on an unknown state.
    aria2_busy = (not aria2_ok) or (aria2_active or 0) > 0 or (aria2_waiting_runnable or 0) > 0
    busy = bool(scanner_busy or aria2_busy or (not db_ok) or subtitle_pending or subtitle_running)

    return jsonify({
        "code": 200,
        "busy": busy,
        "idle": (not busy),
        "db_ok": db_ok,
        "detect_pending": detect_pending,
        "upload_pending": upload_pending,
        "in_memory_active": in_memory_active,
        "queue_depth": detect_pending + upload_pending,
        "aria2_ok": aria2_ok,
        "aria2_active": aria2_active,
        "aria2_waiting": aria2_waiting,
        "aria2_paused": aria2_paused,
        "aria2_waiting_runnable": aria2_waiting_runnable,
        "subtitle_pending": subtitle_pending,
        "subtitle_running": subtitle_running,
    })


@app.route('/api/tasks')
@login_required
def get_tasks():
    # UI 需要同时展示“检测队列/上传队列”，并且两边都最多展示 N 条。
    # 这里用与 batch 操作、前端同样的规则来判断任务属于上传还是检测。
    LIMIT_EACH = 9999
    SCAN_LIMIT = LIMIT_EACH * 2

    scan = Task.query.order_by(Task.id.desc()).limit(SCAN_LIMIT).all()
    detect_sel = []
    upload_sel = []

    for t in scan:
        if is_upload_task(t):
            if len(upload_sel) < LIMIT_EACH:
                upload_sel.append(t)
        else:
            if len(detect_sel) < LIMIT_EACH:
                detect_sel.append(t)
        if len(detect_sel) >= LIMIT_EACH and len(upload_sel) >= LIMIT_EACH:
            break

    res = []
    for t in (detect_sel + upload_sel):
        final_config = get_final_config(t.overrides)
        res.append({"id": t.id, "filename": t.filename, "status": t.status, "log": t.log,
                    "file_size": get_task_file_size(t),
                    "created_at": t.created_at.strftime("%m-%d %H:%M"),
                    "finished_at": t.finished_at.strftime("%H:%M:%S") if t.finished_at else "-", "progress": t.progress,
                    "upload_speed": t.upload_speed, "upload_eta": t.upload_eta,
                    "upload_target": get_task_upload_target(t, final_config), "config": final_config})
    return jsonify(res)


@app.route('/api/server_info')
@login_required
def server_info():
    disk = get_disk_usage_info(str(get_final_config(None).get('scan_path') or ''))
    return jsonify({"ip": get_masked_server_ip(), "disk": disk, "disk_guard": disk_guard_status()})


@app.route('/api/tasks/batch', methods=['POST'])
@login_required
def batch_tasks():
    d = request.json or {}
    action = d.get('action');
    target = d.get('type');
    count = 0
    if not action or not target: return jsonify({"code": 400})
    if action == 'direct_upload' and not (isinstance(d.get('ids'), list) and d.get('ids')):
        return jsonify({"code": 400, "msg": "请先选择要直传的任务"}), 400

    detect_ids = [];
    upload_ids = []
    skipped = 0

    for t in get_batch_task_list(d):
        ov = get_task_overrides(t)
        is_up = is_upload_task(t, ov)

        if target == 'detect':
            if action == 'retry' and t.status in ['error', 'cancelled', 'dirty'] and not is_up:
                t.status = 'pending';
                t.retry_count = 0;
                t.log += "\n=== 批量重试 (检测) ===\n";
                detect_ids.append(t.id);
                count += 1

            elif action == 'stop' and t.status in ['pending', 'processing']:
                if t.id in running_tasks: running_tasks[t.id].stop()
                t.status = 'cancelled';
                t.finished_at = datetime.now();
                count += 1

            elif action == 'direct_upload':
                # 与单任务直传一致：跳过检测直接进入上传；检测中的任务需先停止
                if t.status not in ['pending', 'dirty', 'error', 'cancelled'] or is_up:
                    skipped += 1
                    continue
                update_task_overrides(t, {'direct_upload': True})
                t.log = (t.log or '') + "\n=== 批量直传 ===\n"
                t.finished_at = None
                t.retry_count = 0
                if t.status == 'pending' and detect_queue.move_to_front(t.id):
                    pass
                else:
                    t.status = 'pending'
                    detect_ids.append(t.id)
                count += 1

        elif target == 'upload':
            if action == 'retry' and t.status in ['error', 'cancelled'] and is_up:
                t.status = 'pending_upload';
                t.retry_count = 0;
                t.log += "\n=== 批量重传 ===\n";
                apply_upload_remote_hijack(t, '批量上传重试')
                upload_ids.append(t.id);
                count += 1
            elif action == 'stop' and t.status in ['pending_upload', 'uploading']:
                if t.id in running_tasks: running_tasks[t.id].stop()
                t.log = (t.log or '') + "\n⏹ 上传已停止\n"
                t.status = 'cancelled';
                t.finished_at = datetime.now();
                count += 1

    db.session.commit()
    for i in reversed(detect_ids): enqueue_detect_task(i, priority=True)
    for i in upload_ids: upload_queue.put(i)

    msg = f"操作了 {count} 个任务"
    if skipped:
        msg += f"，跳过 {skipped} 个检测中或已进入上传的任务"
    return jsonify({"code": 200, "msg": msg})


@app.route('/api/tasks/prioritize', methods=['POST'])
@login_required
def prioritize_tasks():
    """插队：只把待处理(pending)的检测任务提到检测队列最前面，不改状态、不重试。"""
    data = request.json or {}
    requested_ids = data.get('ids') if isinstance(data.get('ids'), list) else None
    if not requested_ids:
        return jsonify({"code": 400, "msg": "请先选择要插队的任务"}), 400

    tasks = get_batch_task_list(data)
    task_map = {t.id: t for t in tasks}

    ordered_ids = []
    skipped = 0
    for raw_id in requested_ids:
        try:
            task_id = int(raw_id)
        except:
            continue
        task = task_map.get(task_id)
        if not task:
            continue
        if task.status != 'pending' or is_upload_task(task):
            skipped += 1
            continue
        if task_id not in ordered_ids:
            ordered_ids.append(task_id)

    if not ordered_ids:
        return jsonify({"code": 400, "msg": "没有可插队的任务（仅“等待中”的检测任务可插队）"}), 400

    # 倒序处理，使第一个被选中的任务最终排在队首。
    moved = []
    for task_id in reversed(ordered_ids):
        if detect_queue.move_to_front(task_id):
            moved.append(task_id)
        else:
            # 任务是 pending 但已不在内存队列里（例如重启恢复漏排），补一次队首入队。
            enqueue_detect_task(task_id, priority=True)
            moved.append(task_id)
        task = task_map.get(task_id)
        if task:
            task.log = (task.log or '') + "\n=== 插队: 已提到检测队列最前 ===\n"

    db.session.commit()
    msg = f"已将 {len(moved)} 个任务插队到检测队列最前"
    if skipped:
        msg += f"；{skipped} 个不是等待中的检测任务已跳过"
    return jsonify({"code": 200, "msg": msg, "count": len(moved)})


@app.route('/api/upload_remote_hijack', methods=['GET', 'POST'])
@login_required
def upload_remote_hijack():
    if request.method == 'GET':
        config = get_final_config(None)
        remote = str(config.get('upload_remote_hijack_remote') or '')
        candidates = str(config.get('upload_remote_hijack_candidates') or '').split('\n')
        return jsonify({
            'enabled': bool(config.get('upload_remote_hijack_enabled')),
            'remote': remote,
            'candidates': normalize_remote_candidates(candidates + [remote])
        })

    data = request.get_json(silent=True) or {}
    enabled = data.get('enabled') is True or str(data.get('enabled')).lower() == 'true'
    remote = str(data.get('remote') or '').strip().rstrip(':')
    if enabled and not REMOTE_NAME_RE.fullmatch(remote):
        return jsonify({'code': 400, 'msg': '开启远端劫持时必须选择有效 remote 名'}), 400
    if remote and not REMOTE_NAME_RE.fullmatch(remote):
        return jsonify({'code': 400, 'msg': '远端名只能包含字母、数字、下划线和连字符'}), 400
    candidates = normalize_remote_candidates(list(data.get('candidates') or []) + [remote])

    for key, value in {
        'upload_remote_hijack_enabled': 'true' if enabled else 'false',
        'upload_remote_hijack_remote': remote,
        'upload_remote_hijack_candidates': '\n'.join(candidates)
    }.items():
        config = Config.query.get(key) or Config(key=key)
        config.value = value
        db.session.add(config)
    db.session.commit()
    state = f'已开启，目标 {remote}:' if enabled else (f'已关闭，目标 {remote}:' if remote else '已关闭')
    return jsonify({'code': 200, 'msg': f'远端劫持{state}', 'candidates': candidates})


@app.route('/api/retry/<int:tid>', methods=['POST'])
@login_required
def retry(tid):
    t = Task.query.get(tid);
    if not t: return jsonify({"code": 404})
    payload = request.get_json(silent=True) or {}
    target = payload.get('type')

    ov = get_task_overrides(t)
    if target == 'detect':
        is_up = False
        ov.pop('direct_upload', None)
        set_task_overrides(t, ov)
        t.upload_speed = ''
        t.upload_eta = '-'
    elif target == 'upload':
        is_up = True
    else:
        is_up = is_upload_task(t, ov)
    t.log += "\n=== 人工重试 ===\n";
    t.finished_at = None;
    t.retry_count = 0
    if is_up:
        t.status = 'pending_upload';
        t.progress = 0
        t.upload_speed = ''
        t.upload_eta = '-'
        apply_upload_remote_hijack(t, '人工上传重试')
        db.session.commit();
        upload_queue.put(t.id)
        return jsonify({"code": 200, "msg": "已重新加入上传队列", "status": "pending_upload"})
    else:
        t.status = 'pending';
        db.session.commit();
        enqueue_detect_task(t.id, priority=True)
        return jsonify({"code": 200, "msg": "已重新加入检测队列", "status": "pending"})


@app.route('/api/task/<int:tid>/direct_upload', methods=['POST'])
@login_required
def direct_upload(tid):
    t = Task.query.get(tid);
    if t:
        update_task_overrides(t, {'direct_upload': True})
        t.status = 'pending'; t.log += "\n=== 直传 ===\n"; t.finished_at = None; t.retry_count = 0; db.session.commit(); detect_queue.put(
            t.id)
    return jsonify({"code": 200})


@app.route('/api/task/<int:tid>/double_sample', methods=['POST'])
@login_required
def double_sample_task(tid):
    t = Task.query.get(tid)
    if not t:
        return jsonify({"code": 404}), 404
    if t.status in ['processing', 'uploading']:
        return jsonify({"code": 409, "msg": "任务运行中，无法切换抽样"}), 409

    update_task_overrides(
        t,
        {'check_audio': True, 'audio_double_sample': True},
        remove_keys=['_passed', '_passed_file', '_audio_segments', '_audio_segments_file']
    )
    t.status = 'pending'
    t.log += "\n=== 单任务动态抽样 ===\n"
    t.finished_at = None
    t.retry_count = 0
    db.session.commit()
    enqueue_detect_task(t.id, priority=True)
    return jsonify({"code": 200})


@app.route('/api/task/<int:tid>/save_and_retry', methods=['POST'])
@login_required
def save_and_retry(tid):
    t = Task.query.get(tid);
    if t:
        replace_public_task_overrides(t, request.json or {})
        t.status = 'pending'; t.log += "\n=== 调整重试 ===\n"; t.finished_at = None; t.retry_count = 0; db.session.commit(); enqueue_detect_task(
            t.id, priority=True)
    return jsonify({"code": 200})


def remove_task_files(task):
    files_to_remove = set()
    if task.filepath:
        files_to_remove.add(task.filepath)
        try:
            dirname = os.path.dirname(task.filepath)
            basename = os.path.basename(task.filepath)
            name, ext = os.path.splitext(basename)
            files_to_remove.add(os.path.join(dirname, f"{name}_clean{ext}"))
            files_to_remove.add(os.path.join(dirname, f"{name}_clean_meta{ext}"))
            if "_clean" in name:
                orig = name.replace("_clean_meta", "").replace("_clean", "")
                files_to_remove.add(os.path.join(dirname, f"{orig}{ext}"))
        except:
            pass

    deleted = []
    if is_directory_task(task):
        if task.filepath and os.path.isdir(task.filepath):
            try:
                shutil.rmtree(task.filepath)
                deleted.append(os.path.basename(task.filepath.rstrip('/\\')))
            except:
                pass
    else:
        for fp in files_to_remove:
            if fp and os.path.exists(fp):
                try:
                    os.remove(fp);
                    deleted.append(os.path.basename(fp))
                except:
                    pass
    return deleted


@app.route('/api/task/<int:tid>/delete', methods=['POST'])
@login_required
def delete_task_file(tid):
    t = Task.query.get(tid);
    if not t: return jsonify({"code": 404})
    if tid in get_active_task_ids():
        deleted_count, _, stopping = stop_and_delete_tasks([t])
        msg = "任务已停止并删除" if deleted_count else "任务已停止，结束后自动删除"
        return jsonify({"code": 200, "msg": msg})

    deleted = remove_task_files(t)
    db.session.delete(t);
    db.session.commit()
    msg = f"任务及文件已删除 ({', '.join(deleted)})" if deleted else "任务记录已删除 (未找到文件)"
    return jsonify({"code": 200, "msg": msg})


@app.route('/api/tasks/batch_delete', methods=['POST'])
@login_required
def batch_delete_tasks():
    data = request.json or {}
    task_ids = data.get('ids')
    if not isinstance(task_ids, list) or not task_ids:
        return jsonify({"code": 400, "msg": "请先选择要删除的任务"}), 400

    deleted_count, deleted_files, stopping_count = stop_and_delete_tasks(get_batch_task_list(data))
    msg = f"已删除 {deleted_count} 个任务"
    if deleted_files:
        msg += f"及 {deleted_files} 个本地文件"
    if stopping_count:
        msg += f"；{stopping_count} 个运行中任务已停止，结束后自动删除"
    return jsonify({"code": 200, "msg": msg})


@app.route('/api/cancel/<int:tid>', methods=['POST'])
@login_required
def cancel(tid):
    if tid in running_tasks: running_tasks[tid].stop()
    t = Task.query.get(tid);
    if t: t.status = 'cancelled'; t.finished_at = datetime.now(); db.session.commit()
    return jsonify({"code": 200})


@app.route('/api/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if request.method == 'POST':
        data = {k: v for k, v in dict(request.json or {}).items() if not str(k).startswith('sys_')}  # 系统内部状态不能经设置接口修改
        normalize_cloud_api_key_config(data)
        for k, v in data.items():
            if k in ["check_audio", "check_subtitles", "sanitize_metadata", "enable_cloud_asr", "cloud_asr_proxy_enabled", "enable_local_model", "detailed_mode", "asr_use_flac", "audio_double_sample",
                      "notify_upload_success", "notify_errors", "cleanup_scanner_history", "cleanup_scanner_uploaded", "cleanup_scanner_dirty", "cleanup_scanner_error", "cleanup_scanner_cancelled",
                      "cleanup_detect_dirty", "cleanup_detect_error", "cleanup_detect_cancelled", "cleanup_upload_uploaded", "cleanup_upload_error", "cleanup_upload_cancelled", "cleanup_aria2_completed",
                   "discard_images", "discard_nfo", "upload_remote_auto_switch", "upload_slow_restart", "download_stall_pause", "download_idle_resume"]:
                val = "true" if (v is True or str(v).lower() == 'true') else "false"
            elif k == 'download_stall_seconds':
                try:
                    seconds = int(v)
                except (TypeError, ValueError):
                    seconds = 0
                if not DOWNLOAD_STALL_MIN_SECONDS <= seconds <= DOWNLOAD_STALL_MAX_SECONDS:
                    return jsonify({'code': 400, 'msg': f'无进度暂停时长需在 {DOWNLOAD_STALL_MIN_SECONDS}-{DOWNLOAD_STALL_MAX_SECONDS} 秒之间'}), 400
                val = str(seconds)
            elif k == 'discard_extra_extensions':
                extensions = configured_discard_extensions({'discard_extra_extensions': v})
                if not valid_discard_extensions(v):
                    return jsonify({'code': 400, 'msg': '自定义后缀无效或包含 MP4/MKV 视频'}), 400
                val = ', '.join(sorted(extensions))
            else:
                val = str(v)
            c = Config.query.get(k) or Config(key=k);
            c.value = val;
            db.session.add(c)
        db.session.commit()
        if 'api_token' in data:
            tk = str(data['api_token']).strip()
            if re.match(r'^[a-zA-Z0-9_\-]+$', tk):
                try:
                    open(os.path.join(os.path.dirname(__file__), '.token_secret'), 'w').write(tk)
                except:
                    pass
        return jsonify({"code": 200})
    c = get_final_config(None);
    c['model_exists'] = check_local_models_exist();
    c['username'] = current_user.id
    c['app_version'] = APP_VERSION
    return jsonify(c)


@app.route('/api/settings/backup', methods=['GET'])
@login_required
def export_settings_backup():
    configs = {
        k: v
        for k, v in get_final_config(None).items()
        if not str(k).startswith('sys_')
    }
    keywords = [
        {'type': k.type, 'content': k.content, 'enabled': bool(k.enabled)}
        for k in Keyword.query.order_by(Keyword.type.asc(), Keyword.id.asc()).all()
    ]
    return jsonify({
        'schema_version': 1,
        'app_version': APP_VERSION,
        'exported_at': datetime.now().isoformat(timespec='seconds'),
        'server_ip': get_server_ip(),
        'config': configs,
        'keywords': keywords
    })


@app.route('/api/settings/restore', methods=['POST'])
@login_required
def restore_settings_backup():
    data = request.json or {}
    configs = data.get('config') or data.get('configs') or {}
    keywords = data.get('keywords')

    if not isinstance(configs, dict):
        return jsonify({'code': 400, 'msg': '配置备份格式无效'}), 400

    configs = normalize_cloud_api_key_config(dict(configs))

    for k, v in configs.items():
        key = str(k).strip()
        if not key or key.startswith('sys_'):
            continue
        c = Config.query.get(key) or Config(key=key)
        c.value = str(v)
        db.session.add(c)

    if isinstance(keywords, list):
        Keyword.query.delete()
        seen_keywords = set()
        for item in keywords:
            if not isinstance(item, dict):
                continue
            kw_type = str(item.get('type', '')).strip()
            content = str(item.get('content', '')).strip()
            identity = normalize_keyword_identity(content)
            if kw_type not in ['audio', 'subtitle', 'meta'] or not identity:
                continue
            if kw_type == 'audio' and identity in AUDIO_KEYWORDS_TO_REMOVE:
                continue
            key = (kw_type, identity)
            if key in seen_keywords:
                continue
            seen_keywords.add(key)
            enabled = item.get('enabled', True)
            db.session.add(Keyword(type=kw_type, content=content, enabled=(enabled is True or str(enabled).lower() == 'true')))

    db.session.commit()
    token = configs.get('api_token') if isinstance(configs, dict) else None
    if token:
        tk = str(token).strip()
        if re.match(r'^[a-zA-Z0-9_\-]+$', tk):
            try:
                open(os.path.join(os.path.dirname(__file__), '.token_secret'), 'w').write(tk)
            except:
                pass

    return jsonify({'code': 200})


@app.route('/api/account/update', methods=['POST'])
@login_required
def update_account():
    d = request.json;
    op = d.get('old_password');
    np = d.get('new_password');
    nu = d.get('new_username')
    if not op: return jsonify({"code": 400, "msg": "需旧密码"})
    if not check_password_hash(current_user.password_hash, op): return jsonify({"code": 403, "msg": "密码错误"})
    if np: current_user.password_hash = generate_password_hash(np)
    if nu and nu != current_user.id:
        if User.query.get(nu): return jsonify({"code": 409, "msg": "用户名已存在"})
        db.session.execute(db.update(User).where(User.id == current_user.id).values(id=nu))
    db.session.commit();
    return jsonify({"code": 200})


SYSTEM_LOG_PREFIX_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:[\.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+\S+\s+\S+(?:\[\d+\])?:\s+(.*)$'
)
SYSTEM_LOG_MAX_LINES = 9999

SYSTEM_LOG_HIDE_MARKERS = (
    '🎚️ 动态抽样开启',
    '🚦 同任务音频并发',
    '✂️ 提取音频',
    '↩️ 音频片尾为空',
    '☁️ ASR 音频源',
    '⏳ 等待前序音频任务释放云端槽',
    '⏳ 等待云端模型并发槽',
    '♻️ 复用 FLAC 音频',
)


def format_system_log_line(line):
    line = (line or '').rstrip('\n')
    match = SYSTEM_LOG_PREFIX_RE.match(line)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    return line


def should_hide_system_log_line(line):
    return any(marker in line for marker in SYSTEM_LOG_HIDE_MARKERS)


def format_system_logs(raw_text):
    lines = []
    for raw_line in (raw_text or '').splitlines():
        line = format_system_log_line(raw_line)
        if not line.strip() or should_hide_system_log_line(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def requested_system_log_lines():
    try:
        lines = int(request.args.get('lines', SYSTEM_LOG_MAX_LINES))
    except (TypeError, ValueError):
        lines = SYSTEM_LOG_MAX_LINES
    return max(1, min(lines, SYSTEM_LOG_MAX_LINES))


@app.route('/api/system_logs', methods=['GET'])
@login_required
def get_system_logs():
    try:
        lines = requested_system_log_lines()
        raw = str(request.args.get('raw', '')).lower() in ['1', 'true', 'yes']
        if system_log_backend() == 'file':
            text_out = "\n".join(read_system_log_tail(lines))
        else:
            r = subprocess.run(
                ['journalctl', '-t', 'arup', '-n', str(lines), '--no-pager', '--output', 'short-iso'],
                capture_output=True, text=True)
            text_out = r.stdout
        return jsonify({"code": 200, "data": text_out if raw else format_system_logs(text_out),
                        "backend": system_log_backend()})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


@app.route('/api/system_logs/clear', methods=['POST'])
@login_required
def clear_system_logs():
    try:
        if system_log_backend() == 'file':
            clear_system_log_file()
            return jsonify({"code": 200, "msg": "已清理"})
        subprocess.run(['journalctl', '--rotate'], check=True);
        subprocess.run(['journalctl', '--vacuum-time=1s'], check=True)
        return jsonify({"code": 200, "msg": "已清理"})
    except Exception as e:
        return jsonify({"code": 500, "msg": str(e)})


@app.route('/api/keywords', methods=['GET', 'POST'])
@login_required
def manage_keywords():
    if request.method == 'GET': return jsonify(
        [{'id': k.id, 'type': k.type, 'content': k.content, 'enabled': k.enabled} for k in Keyword.query.all()])
    d = request.json or {}
    keyword_type = str(d.get('type', 'audio')).strip()
    if keyword_type not in ['audio', 'subtitle', 'meta']:
        return jsonify({'code': 400, 'msg': '无效的关键词类型'}), 400

    values, input_duplicates = deduplicate_keyword_values(str(d.get('content', '')).split('|'))
    existing = {
        normalize_keyword_identity(row.content)
        for row in Keyword.query.filter_by(type=keyword_type).all()
    }
    added = 0
    duplicates = list(input_duplicates)
    for value in values:
        identity = normalize_keyword_identity(value)
        if identity in existing:
            duplicates.append(value)
            continue
        db.session.add(Keyword(type=keyword_type, content=value, enabled=True))
        existing.add(identity)
        added += 1
    db.session.commit()
    return jsonify({
        'code': 200,
        'added': added,
        'skipped': len(duplicates),
        'msg': f'已添加 {added} 个关键词' + (f'，跳过 {len(duplicates)} 个重复关键词' if duplicates else '')
    })


@app.route('/api/keyword/<int:kid>', methods=['DELETE', 'PUT'])
@login_required
def update_keyword(kid):
    k = Keyword.query.get(kid)
    if k:
        if request.method == 'DELETE':
            db.session.delete(k)
        else:
            k.enabled = request.json.get('enabled', k.enabled)
        db.session.commit()
    return jsonify({"code": 200})


@app.route('/api/tasks/clear', methods=['POST'])
@login_required
def clear_tasks():
    cleanup_config = get_final_config(None)
    scanner_cleanup_rules = {
        ('detect', 'dirty'): cleanup_config.get('cleanup_detect_dirty', False),
        ('detect', 'error'): cleanup_config.get('cleanup_detect_error', False),
        ('detect', 'cancelled'): cleanup_config.get('cleanup_detect_cancelled', False),
        ('upload', 'uploaded'): cleanup_config.get('cleanup_upload_uploaded', True),
        ('upload', 'error'): cleanup_config.get('cleanup_upload_error', False),
        ('upload', 'cancelled'): cleanup_config.get('cleanup_upload_cancelled', False),
    }
    clean_aria2 = cleanup_config.get('cleanup_aria2_completed', True)
    if not any(scanner_cleanup_rules.values()) and not clean_aria2:
        return jsonify({"code": 200, "msg": "未启用清理项目，请在设置 > 清理中开启后重试"})

    deleted = 0
    skipped = 0
    if any(scanner_cleanup_rules.values()):
        protected_ids = get_active_task_ids()
        terminal_statuses = {status for _, status in scanner_cleanup_rules}
        for task in Task.query.filter(Task.status.in_(terminal_statuses)).all():
            queue = 'upload' if is_upload_task(task) else 'detect'
            if not scanner_cleanup_rules.get((queue, task.status), False):
                continue
            if task.id in protected_ids:
                skipped += 1
                continue
            db.session.delete(task)
            deleted += 1
        db.session.commit()

    aria2_result = {'cleaned': 0, 'failed': 0, 'error': ''}
    if clean_aria2:
        aria2_result = clear_aria2_completed_results()

    parts = []
    if any(scanner_cleanup_rules.values()):
        parts.append(f"Scanner {deleted} 条记录")
    if clean_aria2:
        parts.append(f"Aria2 已完成记录 {aria2_result['cleaned']} 条")
    msg = "已清理 " + "，".join(parts)
    if skipped:
        msg += f"，已跳过 {skipped} 个运行中任务"
    if aria2_result['failed']:
        msg += f"，Aria2 {aria2_result['failed']} 条未清理"
    if aria2_result['error']:
        msg += "，Aria2 清理未完成"
    return jsonify({"code": 200, "msg": msg, "aria2": aria2_result})


@app.route('/api/update_task_config/<int:tid>', methods=['POST'])
@login_required
def update_task_config(tid):
    t = Task.query.get(tid);
    if t:
        replace_public_task_overrides(t, request.json or {})
        db.session.commit()
    return jsonify({"code": 200})


@app.route('/api/restart', methods=['POST'])
@login_required
def restart_service():
    def _restart(): time.sleep(1); os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_restart).start();
    return jsonify({"code": 200, "msg": "重启中..."})


def build_monitor_snapshot():
    """Explicit allowlist: never export settings, paths, logs, speech, cookies or URIs."""
    config = get_final_config(None)
    queues: dict[str, dict] = {
        name: {'counts': {}, 'tasks': [], 'total': 0, 'speed': 0}
        for name in ('detect', 'upload')
    }
    tasks = Task.query.order_by(Task.id.desc()).all()
    rank = {'processing': 0, 'uploading': 0, 'pending': 1, 'pending_upload': 1}
    for task in sorted(tasks, key=lambda t: (rank.get(t.status, 2), -t.id)):
        name = 'upload' if is_upload_task(task) else 'detect'
        queue_info = queues[name]
        if task.status == 'uploading':
            match = re.search(r'([\d.]+)\s*([KMGT]?)i?B/s', task.upload_speed or '', re.I)
            if match:
                unit = match.group(2).upper()
                queue_info['speed'] += float(match.group(1)) * (1024 ** ('', 'K', 'M', 'G', 'T').index(unit))
        queue_info['total'] += 1
        counts = queue_info['counts']
        counts[task.status] = counts.get(task.status, 0) + 1
        if len(queue_info['tasks']) >= 12:
            continue
        overrides = get_task_overrides(task)
        segments = overrides.get('_audio_segments') or {}
        if not isinstance(segments, dict):
            segments = {}
        queue_info['tasks'].append({
            'id': task.id, 'filename': task.filename, 'status': task.status,
            'progress': task.progress or 0, 'size': get_task_file_size(task),
            'speed': task.upload_speed or '', 'eta': task.upload_eta or '',
            'remote': (overrides.get('upload_remote') or config.get('rclone_remote') or '') if name == 'upload' else '',
            'segments': [{'name': str(key), 'status': str(value.get('status', 'pending'))}
                         for key, value in segments.items() if isinstance(value, dict)],
        })
    downloads: dict = {'ok': False, 'active': None, 'waiting': None, 'stopped': None,
                       'errors': None, 'speed': None, 'peer_upload_speed': None, 'tasks': []}
    try:
        stat, active = aria2_multicall([
            ('aria2.getGlobalStat', []), ('aria2.tellActive', [DOWNLOADER_TASK_FIELDS])])
        if not isinstance(stat, dict) or not isinstance(active, list):
            raise ValueError('Aria2 monitor response is invalid')
        stopped_count = int(stat['numStopped'])
        error_count = 0
        for offset in range(0, stopped_count, 1000):
            page_size = min(1000, stopped_count - offset)
            stopped, = aria2_multicall([('aria2.tellStopped', [offset, page_size, ['status']])])
            if (not isinstance(stopped, list) or len(stopped) != page_size
                    or any(not isinstance(task, dict) or task.get('status') not in
                           ('complete', 'error', 'removed') for task in stopped)):
                raise ValueError('Aria2 stopped results are incomplete or invalid')
            error_count += sum(task['status'] == 'error' for task in stopped)
        active = active[:12]
        attach_aria2_file_summaries(active)
        downloads.update(ok=True, active=int(stat['numActive']), waiting=int(stat['numWaiting']),
                         stopped=stopped_count, errors=error_count, speed=int(stat['downloadSpeed']),
                         peer_upload_speed=int(stat['uploadSpeed']))
        for task in active:
            total = int(task.get('totalLength') or 0)
            done = int(task.get('completedLength') or 0)
            files = task.get('files') or []
            bt = (task.get('bittorrent') or {}).get('info') or {}
            filename = bt.get('name') or (os.path.basename(files[0].get('path', '')) if files else '')
            downloads['tasks'].append({
                'gid': task.get('gid'), 'filename': filename or '名称解析中', 'status': task.get('status'),
                'size': total, 'completed': done, 'progress': min(100, round(done * 100 / total, 1)) if total else None,
                'speed': int(task.get('downloadSpeed') or 0),
            })
    except Exception:
        downloads['ok'] = False
    disk = get_disk_usage_info(str(config.get('scan_path') or ''))
    return {'code': 200, 'version': APP_VERSION, 'timestamp': int(time.time()), 'queues': queues,
            'downloads': downloads, 'disk': {key: disk.get(key) for key in ('total', 'used', 'free')},
            'disk_guard': disk_guard_status()}


register_monitor(app, lambda uid: db.session.get(User, uid), lambda: build_monitor_snapshot())


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        if not User.query.first():
            initial_username = os.environ.get("SCANNER_ADMIN_USERNAME") or f"admin_{secrets.token_hex(4)}"
            initial_password = os.environ.get("SCANNER_ADMIN_PASSWORD") or secrets.token_urlsafe(18)
            db.session.add(User(id=initial_username, password_hash=generate_password_hash(initial_password)))
            db.session.commit()
            try:
                credentials_path = os.path.join(APP_ROOT, '.initial_admin_credentials')
                descriptor = os.open(credentials_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, 'w', encoding='utf-8') as credentials_file:
                    credentials_file.write(f"username={initial_username}\npassword={initial_password}\n")
                os.chmod(credentials_path, 0o600)
            except OSError:
                pass

        seed_default_keywords()

        # 旧版「下载器界面」切换已移除，清掉遗留的设置记录
        remove_legacy_config()

        # 🔥 开启 WAL 模式 (大幅优化 I/O)
        try:
            db.session.execute(text("PRAGMA journal_mode=WAL"));
            db.session.commit();
            print("🚀 SQLite WAL Enabled")
        except:
            pass

        # 🔥 Startup Recovery
        print("🔎 正在恢复中断的任务队列...")
        recover_d = 0;
        recover_u = 0
        for t in Task.query.filter(Task.status.in_(['processing', 'pending'])).all():
            t.status = 'pending';
            detect_queue.put(t.id);
            recover_d += 1
            if t.status == 'processing': t.log += "\n=== 系统重启：恢复检测 ===\n"
        for t in Task.query.filter(Task.status.in_(['uploading', 'pending_upload'])).all():
            t.status = 'pending_upload';
            upload_queue.put(t.id);
            recover_u += 1
            if t.status == 'uploading': t.log += "\n=== 系统重启：恢复上传 ===\n"
        db.session.commit()
        print(f"🔄 已重新排队: {recover_d} 检测, {recover_u} 上传")

        orphan_count = reconcile_orphan_downloads()
        if orphan_count:
            print(f"🔎 启动补偿扫描已入队 {orphan_count} 个遗漏下载")

        c = get_final_config(None);
        n_d = max(1, c.get('concurrency_detect', 2));
        n_u = max(1, c.get('concurrency_upload', 9))
        print(f"🚀 启动检测: {n_d} | 上传: {n_u}")

    for _ in range(n_d): threading.Thread(target=detection_worker, daemon=True).start()
    for _ in range(n_u): threading.Thread(target=upload_worker, daemon=True).start()
    threading.Thread(target=orphan_reconcile_worker, daemon=True).start()
    threading.Thread(target=discard_download_worker, daemon=True).start()
    start_subtitle_download_workers()
    threading.Thread(target=download_stall_worker, daemon=True).start()
    threading.Thread(target=disk_guard_worker, daemon=True).start()
    threading.Thread(target=download_idle_resume_worker, daemon=True).start()
    app.run(host=os.environ.get('SCANNER_HOST', '127.0.0.1'), port=int(os.environ.get('SCANNER_PORT', '5000')))
