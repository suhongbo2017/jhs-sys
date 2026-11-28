"""流水线：CLI 与本地 Web UI 共用。"""

from __future__ import annotations

import contextlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pymupdf

from .build import build_bilingual_pdf, write_markdown
from .build_html import build_html, write_page_map
from .config import Config
from . import textlayer
from .render import IMAGE_SUFFIXES, count_pages, is_image, load_page
from .translate_text import translate_texts
from .vision import Block, PageResult
from .snap import page_lines, snap_blocks
from .vision import PageResult, transcribe_page

SUFFIXES = {'.pdf', *IMAGE_SUFFIXES}

Emit = Callable[[str], None]


@contextlib.contextmanager
def _open_doc(path: Path):
    """PDF：打开一次供本页复用；图片文件不打开，yield None。

    PyMuPDF 的 Document 不是线程安全的，所以 doc 只在单个线程的单次调用内复用，
    不跨线程共享。
    """
    if is_image(path):
        yield None
        return
    doc = pymupdf.open(path)
    try:
        yield doc
    finally:
        doc.close()


def _page_pngs(src: Path, indices: list[int], dpi: int, max_side: int):
    """逐页渲染成 PNG 的生成器：产出 (页码, png) 后立刻释放上一页。

    build_html 边收边写，进程里同时只有一个页图（以前是把整本 PDF 的页图都留在列表里）。
    """
    with _open_doc(src) as doc:
        for i in indices:
            yield i, load_page(src, i, dpi=dpi, max_side=max_side, doc=doc).png


@dataclass
class Options:
    pages: str = ''
    html: bool = False
    pdf: bool = True
    md: bool = True
    force: bool = False
    skip_done: bool = False
    no_original: bool = False
    # auto: 只有原生电子版走文本路由；always: 有文本层就用；never: 一律视觉模型
    text_layer: str = 'auto'


@dataclass
class FileStat:
    path: Path
    pages: int = 0
    ok: int = 0
    failed: list[int] = field(default_factory=list)
    seconds: float = 0.0
    pdf: Path | None = None
    md: Path | None = None
    html: Path | None = None
    skipped: bool = False

    @property
    def done(self) -> bool:
        return self.pages > 0 and not self.failed


def collect_inputs(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if not target.exists():
        return []
    return sorted(p for p in target.rglob('*') if p.is_file() and p.suffix.lower() in SUFFIXES)


def dedupe_names(paths: list[Path]) -> dict[Path, str]:
    counts: dict[str, int] = {}
    for p in paths:
        counts[p.stem] = counts.get(p.stem, 0) + 1
    return {p: (f'{p.parent.name}_{p.stem}' if counts[p.stem] > 1 else p.stem) for p in paths}


def parse_pages(spec: str, total: int) -> set[int]:
    if not spec or not spec.strip():
        return set(range(1, total + 1))
    wanted: set[int] = set()
    for part in spec.split(','):
        part = part.strip()
        if '-' in part:
            a, b = part.split('-', 1)
            wanted.update(range(int(a), int(b) + 1))
        elif part:
            wanted.add(int(part))
    return {p for p in wanted if 1 <= p <= total}


def estimate(inputs: list[Path], pages_spec: str = '') -> tuple[int, list[tuple[Path, int, int]]]:
    rows: list[tuple[Path, int, int]] = []
    total = 0
    for src in inputs:
        try:
            n = count_pages(src)
        except Exception:  # noqa: BLE001
            rows.append((src, 0, 0))
            continue
        todo = len(parse_pages(pages_spec, n))
        total += todo
        rows.append((src, todo, n))
    return total, rows


def process_file(
    src: Path,
    cfg: Config,
    opts: Options,
    out_dir: Path,
    name: str,
    emit: Emit,
    progress: Callable[[int, int], None] | None = None,
) -> FileStat:
    stat = FileStat(path=src)
    pdf_path = out_dir / f'{name}_双语.pdf'
    md_path = out_dir / f'{name}_译文.md'
    html_dir = out_dir / f'{name}_html'

    if opts.skip_done and pdf_path.exists() and md_path.exists() and not opts.html:
        emit(f'{src.name} —— 已有输出，跳过')
        stat.skipped = True
        return stat
    if opts.skip_done and pdf_path.exists() and md_path.exists() and opts.html and (html_dir / 'index.html').exists():
        emit(f'{src.name} —— 已有输出（含 HTML），跳过')
        stat.skipped = True
        return stat

    started = time.time()
    try:
        total_pages = count_pages(src)
    except Exception as exc:  # noqa: BLE001
        stat.failed = [0]
        emit(f'读取失败：{exc}')
        return stat

    indices = sorted(parse_pages(opts.pages, total_pages))
    stat.pages = len(indices)
    if not indices:
        emit('没有匹配的页')
        return stat

    cache_dir = out_dir / '.cache' / name
    cache_dir.mkdir(parents=True, exist_ok=True)
    done_count = 0

    def run_text_layer(index: int, doc) -> PageResult | None:
        """文本层路由：直接抽文字 + 纯文本翻译，完全不调视觉模型。doc 由调用方打开。"""
        if is_image(src):
            return None

        page = doc[index - 1]
        verdict = textlayer.inspect(page, prefer=opts.text_layer)
        if not verdict.usable:
            emit(f'第 {index}/{total_pages} 页 · 走视觉模型（{verdict.reason}）')
            return None
        blocks = textlayer.extract_blocks(page)
        if not blocks:
            emit(f'第 {index}/{total_pages} 页 · 文本层没有可用块，回退视觉模型')
            return None

        texts = [b['text'] for b in blocks]
        # 源文本已经是目标语言（比如中文手册翻中文）就不用译。
        # 按整页判断，避免"H3C Mini S1500FX 系列交换机"这类中英混排块被误判成英文。
        joined = ' '.join(texts)
        # 目标语言写法可能是 "简体中文" 或 "zh-CN"，两种都要认
        target_is_zh = bool(re.search(r'zh|中文|Chinese', cfg.target_lang, re.I))
        already_target = target_is_zh and (
            len(textlayer._CJK.findall(joined)) > 2 * len(textlayer._LATIN_WORD.findall(joined))
        )
        if already_target:
            translated = texts
            note = '源文已是中文，跳过翻译'
        else:
            translated = translate_texts(texts, cfg)
            note = '已翻译'

        out_blocks = [
            Block(
                kind=textlayer.classify(b, 1.0),
                original=b['text'],
                translation=(translated[i] or b['text']),
                bbox=b['bbox'],
                bbox_source='text',
            )
            for i, b in enumerate(blocks)
        ]
        ok = sum(1 for t in translated if t)
        emit(f'第 {index}/{total_pages} 页 · 文本层直译 {len(out_blocks)} 块（{note}，{ok} 块有译文）')
        return PageResult(page=index, blocks=out_blocks, model='text-layer')

    def run(index: int) -> PageResult:
        nonlocal done_count
        cache_file = cache_dir / f'page-{index}.json'
        if cache_file.exists() and not opts.force and not cfg.mock:
            result = PageResult.from_dict(json.loads(cache_file.read_text(encoding='utf-8')))
        elif cfg.mock:
            page = load_page(src, index, dpi=cfg.dpi, max_side=cfg.max_side)
            result = transcribe_page(
                page.data_uri, index, cfg, image_size=(page.width, page.height)
            )
        else:
            # 一页只开一次文档：文本层抽取与渲染共用同一个 doc 句柄
            with _open_doc(src) as doc:
                text_result = run_text_layer(index, doc) if doc is not None else None
                if text_result is not None:
                    result = text_result
                    cache_file.write_text(
                        json.dumps(result.to_dict(), ensure_ascii=False, indent=1),
                        encoding='utf-8',
                    )
                else:
                    page = load_page(src, index, dpi=cfg.dpi, max_side=cfg.max_side, doc=doc)
                    result = transcribe_page(
                        page.data_uri, index, cfg, image_size=(page.width, page.height)
                    )
                    if result.ok:
                        cache_file.write_text(
                            json.dumps(result.to_dict(), ensure_ascii=False, indent=1),
                            encoding='utf-8',
                        )
        done_count += 1
        if progress:
            progress(done_count, len(indices))
        detail = f'{len(result.blocks)} 块' if result.ok else f'FAIL {result.error[:120]}'
        emit(f'第 {index}/{total_pages} 页 · {detail}')
        return result

    if cfg.concurrency > 1:
        with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
            results = list(pool.map(run, indices))
    else:
        results = [run(i) for i in indices]

    results.sort(key=lambda r: r.page)

    # 有文本层的 PDF：用文本层的精确行坐标校正模型给的 bbox
    if not is_image(src):
        snapped_total = 0
        # 校准是顺序的，整段复用同一个文档句柄（以前每页重新 open 一次）
        with _open_doc(src) as snap_doc:
            for res in results:
                lines = page_lines(src, res.page, doc=snap_doc)
                if not lines:
                    continue
                matched, total = snap_blocks(res.blocks, lines)
                snapped_total += matched
                # 只有校准结果足够可信（数量+比例）才敢丢掉模型坐标，
                # 否则文本层可能是扫描件的垃圾 OCR 层，反而会把好坐标搞坏
                if matched >= 3 and matched / max(1, total) >= 0.4:
                    # 校准可信：未匹配上的块不再用模型的框，改为页下顺排
                    dropped = 0
                    for b in res.blocks:
                        if b.bbox_source != 'text' and b.bbox and len(b.original or '') >= 8:
                            b.bbox = None
                            dropped += 1
                    emit(f'第 {res.page} 页 · 文本层校准 {matched}/{total} 块，改顺排 {dropped} 块')
        if snapped_total:
            emit(f'坐标校准完成：共 {snapped_total} 块采用文本层坐标')

    stat.ok = sum(1 for r in results if r.ok)
    stat.failed = [r.page for r in results if not r.ok]
    stat.seconds = time.time() - started

    if opts.md:
        write_markdown(results, src.name, md_path)
        stat.md = md_path
    if opts.pdf:
        image_page = load_page(src, 1, dpi=cfg.dpi, max_side=cfg.max_side) if is_image(src) else None
        build_bilingual_pdf(
            indices,
            results,
            src.name,
            pdf_path,
            show_original=not opts.no_original,
            source_pdf=None if is_image(src) else src,
            image_page=image_page,
        )
        stat.pdf = pdf_path
    if opts.html:
        # 生成器：一页渲染、写成 base64、丢掉，不再把整本页图留在列表里
        stat.html = build_html(_page_pngs(src, indices, cfg.dpi, cfg.max_side),
                              results, src.name, html_dir)
        write_page_map(html_dir, results)

    emit(f'完成 {stat.ok}/{len(results)} 页，用时 {stat.seconds:.1f}s')
    return stat


def run_job(
    inputs: list[Path],
    cfg: Config,
    opts: Options,
    out_dir: Path,
    emit: Emit,
    progress: Callable[[int, int], None] | None = None,
    names: dict[Path, str] | None = None,
) -> list[FileStat]:
    out_dir.mkdir(parents=True, exist_ok=True)
    # 命名要和界面列表保持一致（否则同名文件的输出对不上徽章）
    names = names or dedupe_names(inputs)
    stats: list[FileStat] = []
    for idx, src in enumerate(inputs, start=1):
        emit(f'[{idx}/{len(inputs)}] {src.name}')
        stats.append(
            process_file(src, cfg, opts, out_dir, names[src], emit, progress=progress)
        )
    return stats
