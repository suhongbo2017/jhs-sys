"""PDF 翻译任务服务：把 pdftranslate 的流水线包装成可轮询的后台任务。

- 复用 vendored 的 pdftranslate 包（视觉大模型转写+翻译）
- 任务状态存内存 dict，输出落在 uploads/pdf_translate/<job_id>/out
- 前端轮询 /pdf_translate/status/<job_id> 取进度与产物
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pdftranslate import models as registry
from pdftranslate.config import Config
from pdftranslate.pipeline import Options, run_job

BASE_DIR = Path(__file__).resolve().parent
WORK_ROOT = BASE_DIR / 'uploads' / 'pdf_translate'
WORK_ROOT.mkdir(parents=True, exist_ok=True)

ALLOWED_SUFFIXES = {'.pdf', '.png', '.jpg', '.jpeg', '.webp', '.tif', '.tiff', '.bmp'}
MAX_FILE_BYTES = 80 * 1024 * 1024  # 80MB / 文件
UPLOAD_CHUNK = 1024 * 1024        # 流式落盘的分块大小

_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
MAX_JOBS_KEPT = 40   # 内存里保留的任务条数上限（含排队/运行）
MAX_JOBS_TOTAL = 40  # 任务总数硬上限；达到且没有可淘汰的已完成任务时拒绝新任务

# 并发上限：以前每次上传起一个线程，几个人同时传就能同时跑十几个模型任务
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix='pdfxlate')

# 自己建的 job 目录名形如 20261128-120102-1a2b3c；磁盘回收只认这个形状
JOB_DIR_PATTERN = re.compile(r'^\d{8}-\d{6}-[0-9a-f]{6}$')
JOB_KEEP_DAYS = 7

PAGES_PATTERN = re.compile(r'^\d+(\s*-\s*\d+)?(\s*,\s*\d+(\s*-\s*\d+)?)*$')


class UploadTooLarge(Exception):
    """单个上传文件超过 MAX_FILE_BYTES（路由按 413 处理）。"""


class JobLimitReached(Exception):
    """任务总数达到上限且没有可淘汰的已完成任务（路由按 503 处理）。"""


# ---------------- 模型列表 ----------------
def available_models() -> list[dict[str, str]]:
    """返回可用模型（含是否已配置 Key）。"""
    out: list[dict[str, str]] = []
    try:
        entries = registry.entries()
    except Exception:
        entries = []
    for m in entries:
        out.append({
            'id': m.id,
            'label': m.label,
            'note': getattr(m, 'note', '') or '',
            'has_key': bool(getattr(m, 'api_key', '')),
            'proxy': bool(getattr(m, 'proxy', False)),
        })
    return out


def default_model() -> str:
    try:
        return registry.default_id()
    except Exception:
        return 'qwen'


# ---------------- 任务管理 ----------------
def _public(job: dict[str, Any]) -> dict[str, Any]:
    """给前端的状态快照（不含内部路径）。"""
    return {
        'id': job['id'],
        'status': job['status'],          # queued | running | done | failed
        'progress': job['progress'],      # 0-100
        'done_pages': job['done_pages'],
        'total_pages': job['total_pages'],
        'logs': job['logs'][-120:],
        'files': job['files'],            # [{name, pages, failed}] 
        'outputs': job['outputs'],        # [{label, name, size}]
        'error': job['error'],
        'elapsed': round(time.time() - job['started'], 1) if job['started'] else 0,
        'created': job['created_label'],
        'model': job['model'],
        'mock': job['mock'],
    }


def get_job(job_id: str) -> dict[str, Any] | None:
    with _lock:
        job = _jobs.get(job_id)
        return _public(job) if job else None


def list_jobs() -> list[dict[str, Any]]:
    with _lock:
        jobs = sorted(_jobs.values(), key=lambda j: j['created_ts'], reverse=True)
    return [_public(j) for j in jobs]


def job_dir(job_id: str) -> Path | None:
    with _lock:
        job = _jobs.get(job_id)
        return Path(job['workdir']) if job else None


def _prune(reserve: int = 0) -> list[str]:
    """淘汰最旧的已完成/失败任务，返回待删除的目录列表。调用方需持 _lock。

    reserve 是即将新增的任务数（创建任务时传 1），保证插入后不超过上限。
    queued/running 永不淘汰：worker 还在读写这些目录，删掉会丢失已消耗的模型调用。
    目录删除由调用方在释放 _lock 之后执行（见 _remove_dirs），避免 rmtree 阻塞轮询。
    """
    overflow = len(_jobs) + reserve - MAX_JOBS_KEPT
    if overflow <= 0:
        return []
    finished = [j for j in _jobs.values() if j['status'] in ('done', 'failed')]
    stale = sorted(finished, key=lambda j: j['created_ts'])[:overflow]
    for job in stale:
        _jobs.pop(job['id'], None)
    return [job['workdir'] for job in stale]


def _remove_dirs(paths: list[str]) -> None:
    """删除已淘汰任务的目录；必须在释放 _lock 后调用。"""
    for path in paths:
        shutil.rmtree(path, ignore_errors=True)


def _reserve_slot() -> tuple[list[str], bool]:
    """持锁调用：为 1 个新任务腾位并返回 (待删目录, 是否还有名额)。"""
    stale = _prune(reserve=1)
    return stale, len(_jobs) < MAX_JOBS_TOTAL


def _sweep_disk(max_age_days: int = JOB_KEEP_DAYS) -> int:
    """启动时清理 uploads/pdf_translate 下超过 max_age_days 的 job 目录。

    只动自己建的目录（名字匹配 JOB_DIR_PATTERN）且不在 _jobs 里的，其它文件/目录不碰。
    """
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    try:
        entries = list(WORK_ROOT.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir() or not JOB_DIR_PATTERN.match(entry.name):
                continue
            with _lock:
                if entry.name in _jobs:
                    continue
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


_sweep_disk()


def _scan_outputs(out_dir: Path) -> list[dict[str, Any]]:
    """列出产物（pdf / html / md / zip）。"""
    if not out_dir.is_dir():
        return []
    label_map = {'.pdf': '双语 PDF', '.html': '覆盖式 HTML', '.md': '译文 Markdown', '.zip': '打包下载'}
    outs: list[dict[str, Any]] = []
    for f in sorted(out_dir.rglob('*')):
        if not f.is_file() or f.name.startswith('.'):
            continue
        if f.suffix.lower() not in label_map:
            continue
        outs.append({
            'label': label_map[f.suffix.lower()],
            'name': str(f.relative_to(out_dir)).replace('\\', '/'),
            'size': f.stat().st_size,
        })
    return outs


def _validate_pages(spec: str) -> str | None:
    """页码输入校验：返回中文错误信息，None 表示合法（空串表示全部页）。"""
    spec = (spec or '').strip()
    if not spec:
        return None
    if not PAGES_PATTERN.match(spec):
        return f'页码格式不对：{spec}（示例：1-3,5）'
    for part in spec.split(','):
        part = part.replace(' ', '')
        if '-' in part:
            a, b = (int(x) for x in part.split('-'))
            if a < 1 or b < a:
                return f'页码范围不对：{part}（起始 ≥1，且结束 ≥ 起始）'
        elif int(part) < 1:
            return f'页码不对：{part}（从 1 开始）'
    return None


def _save_upload(src: Any, dest: Path) -> int:
    """把上传内容分块写到 dest，边写边累计字节，超上限立刻中止。

    src 可以是 Werkzeug FileStorage（取其 .stream）、普通文件对象或 bytes；
    全程不整包读进内存。
    """
    written = 0
    with open(dest, 'wb') as out:
        if isinstance(src, (bytes, bytearray, memoryview)):
            data = bytes(src)
            for start in range(0, len(data), UPLOAD_CHUNK):
                chunk = data[start:start + UPLOAD_CHUNK]
                written += len(chunk)
                if written > MAX_FILE_BYTES:
                    raise UploadTooLarge(f'文件过大：{dest.name}（单文件上限 80MB，单次合计上限 100MB）')
                out.write(chunk)
            return written

        stream = getattr(src, 'stream', src)
        while True:
            chunk = stream.read(UPLOAD_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_FILE_BYTES:
                raise UploadTooLarge(f'文件过大：{dest.name}（单文件上限 80MB，单次合计上限 100MB）')
            out.write(chunk)
    return written


# Windows 设备名：即使带扩展名（CON.pdf）也无法创建
_RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL'} | {
    f'{prefix}{i}' for prefix in ('COM', 'LPT') for i in range(1, 10)
}
MAX_FILENAME_CHARS = 120  # 留足 workdir 前缀，避免超过 Windows 260 字符路径上限


def _safe_filename(name: str) -> str:
    """只保留文件名并处理 Windows 限制：保留名加前缀、超长截断（保留扩展名）。"""
    safe = str(name).replace('\\', '/').split('/')[-1].strip()
    if not safe or safe in ('.', '..'):
        safe = 'upload'
    stem, suffix = os.path.splitext(safe)
    if not stem:
        stem, suffix = safe, ''
    if stem.upper() in _RESERVED_NAMES:
        stem = '_' + stem
    keep = MAX_FILENAME_CHARS - len(suffix)
    if keep < 1:
        return safe[:MAX_FILENAME_CHARS]
    if len(stem) > keep:
        stem = stem[:keep]
    return stem + suffix


def _unique_dest(src_dir: Path, safe_name: str) -> Path:
    """同名文件不覆盖：a.pdf / a-1.pdf / a-2.pdf …"""
    dest = src_dir / safe_name
    if not dest.exists():
        return dest
    stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
    i = 1
    while (src_dir / f'{stem}-{i}{suffix}').exists():
        i += 1
    return src_dir / f'{stem}-{i}{suffix}'


def create_job(
    *,
    files: list[tuple[str, Any]],
    model_id: str,
    pages: str = '',
    dpi: int = 250,
    want_pdf: bool = True,
    want_html: bool = True,
    want_md: bool = True,
    text_layer: str = 'auto',
    target_lang: str = '简体中文',
    mock: bool = False,
) -> tuple[str | None, str | None]:
    """保存上传文件并排队后台翻译任务。返回 (job_id, error)。

    files 的第二项可以是 bytes，也可以是带 .stream 的上传对象（流式落盘）；
    单文件超过 MAX_FILE_BYTES 抛 UploadTooLarge，由路由转 413。
    任务数达到上限且没有可淘汰的已完成任务时抛 JobLimitReached，由路由转 503。
    输入不合法（类型/页码）在创建目录之前就拒绝，不留垃圾目录；
    磁盘写入或模型配置失败也会清理半成品目录。
    """
    if not files:
        return None, '请先选择要翻译的 PDF 或图片文件'

    for name, _src in files:
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            return None, f'不支持的文件类型：{name}（仅支持 PDF / PNG / JPG / TIFF / BMP）'
    page_err = _validate_pages(pages)
    if page_err:
        return None, page_err

    # 先占位检查：满了就别浪费磁盘写上传文件
    with _lock:
        stale_dirs, has_slot = _reserve_slot()
    _remove_dirs(stale_dirs)
    if not has_slot:
        raise JobLimitReached(
            f'翻译任务过多（上限 {MAX_JOBS_TOTAL} 个），请等待已有任务完成后再试'
        )

    job_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
    workdir = WORK_ROOT / job_id
    src_dir = workdir / 'in'
    out_dir = workdir / 'out'

    saved: list[Path] = []
    try:
        src_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name, src in files:
            # 路径净化 + Windows 保留名/超长处理，防止 ../、绝对路径或 CON.pdf
            p = _unique_dest(src_dir, _safe_filename(name))
            _save_upload(src, p)
            saved.append(p)

        try:
            dpi_value = max(72, min(int(dpi), 400))
        except (TypeError, ValueError):
            dpi_value = 250
        cfg = Config.from_env(model_id, dpi=dpi_value, mock=mock)
    except UploadTooLarge:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except SystemExit as e:            # registry 抛的是 SystemExit
        shutil.rmtree(workdir, ignore_errors=True)
        return None, str(e) or '模型配置错误'
    except (OSError, ValueError) as e:
        # 磁盘满/权限不足/非法文件名：清掉半成品，转成可读错误而不是 500
        shutil.rmtree(workdir, ignore_errors=True)
        return None, f'文件保存失败：{e}'

    opts = Options(pages=(pages or '').strip(), pdf=want_pdf, html=want_html, md=want_md,
                   text_layer=text_layer if text_layer in {'auto', 'always', 'never'} else 'auto')

    job: dict[str, Any] = {
        'id': job_id,
        'workdir': str(workdir),
        'status': 'queued',
        'progress': 0,
        'done_pages': 0,
        'total_pages': 0,
        'logs': [f'已接收 {len(saved)} 个文件，模型：{cfg.label or cfg.provider}'],
        'files': [{'name': p.name, 'pages': 0, 'failed': []} for p in saved],
        'outputs': [],
        'error': '',
        'started': 0.0,
        'created_ts': time.time(),
        'created_label': time.strftime('%m-%d %H:%M'),
        'model': cfg.label or cfg.provider,
        'mock': mock,
    }

    with _lock:
        stale_dirs, has_slot = _reserve_slot()
        if has_slot:
            _jobs[job_id] = job
    _remove_dirs(stale_dirs)
    if not has_slot:
        # 上传期间名额被其他请求占满：不静默淘汰，清理本次目录后让路由回 503
        shutil.rmtree(workdir, ignore_errors=True)
        raise JobLimitReached(
            f'翻译任务过多（上限 {MAX_JOBS_TOTAL} 个），请等待已有任务完成后再试'
        )

    def emit(line: str) -> None:
        with _lock:
            job['logs'].append(line.rstrip())

    def progress(done: int, total: int) -> None:
        with _lock:
            job['status'] = 'running'
            job['done_pages'] = done
            job['total_pages'] = total
            if total > 0:
                job['progress'] = min(99, int(done * 100 / total))

    def worker() -> None:
        with _lock:
            # 排队/运行中任务不会被 _prune 淘汰；这里只防测试清空内存表后仍执行
            if _jobs.get(job_id) is None:
                return
            job['started'] = time.time()
            job['status'] = 'running'
        try:
            stats = run_job(saved, cfg, opts, out_dir, emit, progress=progress)
            files_info = []
            for st in stats:
                files_info.append({
                    'name': st.path.name,
                    'pages': st.pages,
                    'ok': st.ok,
                    'failed': st.failed,
                })
            outputs = _scan_outputs(out_dir)
            with _lock:
                job['files'] = files_info
                job['outputs'] = outputs
                job['progress'] = 100
                job['status'] = 'done' if outputs else 'failed'
                if not outputs:
                    job['error'] = '未生成任何产物，请查看日志'
                job['logs'].append(f'完成，用时 {round(time.time() - job["started"], 1)}s，产物 {len(outputs)} 个')
        except Exception as e:  # noqa: BLE001  —— 后台任务需兜底
            with _lock:
                job['status'] = 'failed'
                job['error'] = f'{type(e).__name__}: {e}'
                job['logs'].append('失败：' + job['error'])

    _EXECUTOR.submit(worker)

    return job_id, None
