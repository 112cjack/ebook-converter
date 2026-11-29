# -*- coding: utf-8 -*-
"""OCR 通道（V1.6）：PaddleOCR 扫描版 PDF → 逐页文本 → 章节重排 → EPUB。

模块分两部分：
- 纯文本处理（章节识别、段落合并、EPUB 生成）：不依赖 paddle，可独立单测；
- PaddleOCR 识别与版面预检：paddle/pymupdf/numpy 全部惰性导入，
  未安装 paddle 时应用照常运行，OCR 以「不可用」状态呈现（/api/status ocr.available）。

关键约束（docs/改进方案-V1.6-OCR.md §2.2 与试点结论）：
- PaddleOCR 必须以 enable_mkldnn=False 构造，且在导入前
  paddle.set_flags({"FLAGS_use_mkldnn": False})，否则 onednn 触发 NotImplementedError；
- 300dpi 逐页渲染在内存中进行，不落盘；进度按页汇报，支持即时取消；
- 除正式 EPUB 外始终产出 <名>_ocr.txt 中间文本，供用户校对（§6）。
"""

import html
import re
import threading
import uuid
from pathlib import Path

# ── 纯文本处理（不依赖 paddle）──

# 句末标点：行尾命中视为段落结束（逗号/顿号/冒号表示语意未完，继续合并）
_PARA_END_CHARS = set("。！？；…”」』）】】.!?;:")
# 章节号：独立成行的中文数字或阿拉伯数字（页码行已在上游修剪）
_CHAPTER_NUM_RE = re.compile(r"^[一二三四五六七八九十百零〇0-9]{1,7}$")
# 章节标题：第X章/节/卷/篇/部，后可跟标题文字
_CHAPTER_LABEL_RE = re.compile(r"^第[一二三四五六七八九十百零〇0-9]{1,7}[章节卷篇部](?:[：:.、\s].*)?$")
# 章节号带顿号标题：十、总结 / 4、导言（顿号后为标题文字，排除"四、五、六"式列举）
_CHAPTER_ENUM_RE = re.compile(r"^[一二三四五六七八九十百零〇0-9]{1,4}、(?![一二三四五六七八九十百零〇0-9]{1,4}、)\S{1,12}$")
# 段首缩进特征：全角空格、Tab、两个及以上半角空格
_INDENT_PREFIXES = ("　", "\t", "  ")
# 章节标题长度上限（方案 §2.2：居中短行 ≤15 字）
_CHAPTER_TITLE_MAX_LEN = 15


def is_chapter_title(line):
    """判断一行文本是否为章节标题（短行、无句末标点、匹配章节模式）。"""
    text = (line or "").strip()
    if not text or len(text) > _CHAPTER_TITLE_MAX_LEN:
        return False
    if text[-1] in _PARA_END_CHARS:
        return False
    return bool(_CHAPTER_NUM_RE.match(text) or _CHAPTER_LABEL_RE.match(text)
                or _CHAPTER_ENUM_RE.match(text))



def _join_lines(left, right):
    """拼接两行：中文（非 ASCII 字母数字）直接连，西文单词之间补空格。

    西文断词（"wor" + "ld"）按 OCR 惯例在行内通常已含空格边界；此函数只对
    双侧均为 ASCII 字母数字的情况补一个空格，不尝试无空格拼词。
    """
    if left and right and left[-1].isascii() and left[-1].isalnum() \
            and right[0].isascii() and right[0].isalnum():
        return left + " " + right
    return left + right


def _starts_indented(line):
    return line.startswith(_INDENT_PREFIXES)


def merge_paragraphs(lines):
    """把 OCR 文本行合并为段落。

    规则（方案 §2.2，实现语义见 docs/方案补记.md §22）：
    - 上一行行尾无句末标点（硬换行断句）→ 与下一行合并，中文不加空格；
    - 标题行（上一行或下一行是章节标题）不参与合并；
    - 下一行行首缩进（新段落起始）→ 不合并；
    - 行尾为逗号/顿号/冒号等未完标点 → 仍视为同句延续。
    """
    paragraphs = []
    current = ""
    for raw in lines:
        line = (raw or "").rstrip()
        if not line.strip():
            continue
        if not current:
            current = line.strip()
            continue
        unfinished = current[-1] not in _PARA_END_CHARS
        if unfinished and not is_chapter_title(current) \
                and not _starts_indented(line) and not is_chapter_title(line):
            current = _join_lines(current, line.strip())
        else:
            paragraphs.append(current)
            current = line.strip()
    if current:
        paragraphs.append(current)
    return paragraphs


def _clean_page_lines(lines):
    """单页行清理：去空白行，修剪首末纯数字页码（避免被误判为章节号）。"""
    cleaned = [line.strip() for line in lines]
    cleaned = [line for line in cleaned if line]
    if cleaned and cleaned[0].isdigit() and len(cleaned[0]) <= 4:
        cleaned = cleaned[1:]
    if cleaned and cleaned[-1].isdigit() and len(cleaned[-1]) <= 4:
        cleaned = cleaned[:-1]
    return cleaned


def build_chapters(page_texts):
    """把逐页文本组装为章节：[{"title": str, "paragraphs": [str]}]。

    首个章节标题出现前的内容归入默认章节「开篇」；段落合并跨页进行
    （页尾断句接页首）；页码行在单页清理阶段修剪。
    """
    chapters = []
    current_title = None
    current_lines = []

    def flush():
        if current_title is None and not current_lines:
            return
        chapters.append({
            "title": current_title or "开篇",
            "paragraphs": merge_paragraphs(current_lines),
        })
        current_lines.clear()

    for page in page_texts:
        for line in _clean_page_lines((page or "").split("\n")):
            if is_chapter_title(line):
                flush()
                current_title = line
            else:
                current_lines.append(line)
    flush()
    if not chapters:
        chapters.append({"title": "开篇", "paragraphs": []})
    return chapters


# ── EPUB 生成（ebooklib）──


def _chapter_xhtml(title, paragraphs):
    body = "\n".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">\n'
        f"<head><title>{html.escape(title)}</title></head>\n"
        f"<body><h2>{html.escape(title)}</h2>\n{body}\n</body>\n</html>"
    )


def pages_to_epub(page_texts, dst_epub, title):
    """逐页文本 → EPUB；同时产出 <名>_ocr.txt 中间文本（供校对，方案 §6）。

    dst_epub 形如 <名>_ocr.epub；中间文本为同名 .txt（页与页之间空行分隔）。
    """
    from ebooklib import epub

    dst = Path(dst_epub)
    dst.parent.mkdir(parents=True, exist_ok=True)
    chapters = build_chapters(page_texts)

    book = epub.EpubBook()
    book.set_identifier("shudu-ocr-" + uuid.uuid4().hex[:12])
    book.set_title(title or "未命名")
    book.set_language("zh-CN")

    spine = ["nav"]
    toc = []
    for index, chapter in enumerate(chapters, 1):
        item = epub.EpubHtml(title=chapter["title"],
                             file_name=f"ocr_ch_{index:02d}.xhtml", lang="zh-CN")
        item.set_content(_chapter_xhtml(chapter["title"], chapter["paragraphs"]))
        book.add_item(item)
        toc.append(item)
        spine.append(item)
    book.toc = tuple(toc)
    book.add_item(epub.EpubNav())
    book.add_item(epub.EpubNcx())
    book.spine = spine
    epub.write_epub(str(dst), book)

    txt_path = dst.with_suffix(".txt")
    txt_path.write_text(
        "\n\n".join(page.strip() for page in page_texts if page and page.strip()),
        encoding="utf-8",
    )
    return dst


# ── 依赖惰性导入 ──


class OcrCancelled(Exception):
    """用户请求取消 OCR 识别。"""


class OcrDependencyError(Exception):
    """OCR 依赖组件缺失（pymupdf/numpy/paddle 等）。"""


class OcrLayoutError(Exception):
    """版面预检不通过（双栏/空白/过糊），OCR 前置拦截。"""


def _import_pymupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError as exc:
        raise OcrDependencyError("缺少 PyMuPDF 组件，无法读取 PDF") from exc


def _import_numpy():
    try:
        import numpy
        return numpy
    except ImportError as exc:
        raise OcrDependencyError("缺少 numpy 组件，无法执行版面预检") from exc


# ── 版面预检（PyMuPDF，无需 paddle）──

_PREFLIGHT_DPI = 100
_PREFLIGHT_SAMPLE_PAGES = 3
_BLANK_INK_RATIO = 0.001     # 墨迹占比低于此值视为空白页（印刷体正文约 0.4%~3%）
_BLURRY_LAPVARIANCE = 15.0   # 拉普拉斯方差低于此值视为过度模糊
_GUTTER_MIN_RATIO = 0.04     # 中带低墨沟槽 ≥ 4% 页宽才可能是分栏
_SIDE_INK_RATIO = 0.20       # 沟槽两侧墨量各 ≥ 20% 才判定双栏


def _sample_indices(page_count, limit=_PREFLIGHT_SAMPLE_PAGES):
    """采样页码：少页全采，多页取 1/4、1/2、3/4 处（避开封面/版权页）。"""
    if page_count <= limit:
        return list(range(page_count))
    return sorted({page_count // 4, page_count // 2, (3 * page_count) // 4})


def _page_layout_verdict(page):
    """单页版面结论：single / two_column / blank / blurry。"""
    numpy = _import_numpy()
    pix = page.get_pixmap(dpi=_PREFLIGHT_DPI, colorspace=pymupdf_csGRAY(page), alpha=False)
    gray = numpy.frombuffer(pix.samples, dtype=numpy.uint8).reshape(pix.height, pix.width)
    ink = gray < 160
    if float(ink.mean()) < _BLANK_INK_RATIO:
        return "blank"

    # 过糊检测：拉普拉斯方差（numpy 近似，无需 opencv）
    arr = gray.astype(numpy.float32)
    lap = (4 * arr[1:-1, 1:-1] - arr[:-2, 1:-1] - arr[2:, 1:-1]
           - arr[1:-1, :-2] - arr[1:-1, 2:])
    if float(lap.var()) < _BLURRY_LAPVARIANCE:
        return "blurry"

    # 双栏检测：列墨迹投影在页面中带（30%~70%）出现足够宽的低墨沟槽，
    # 且沟槽两侧各有足量墨迹
    profile = ink.sum(axis=0).astype(numpy.float32)
    width = len(profile)
    threshold = float(profile.max()) * 0.06
    lo, hi = int(width * 0.30), int(width * 0.70)
    best_start = best_len = 0
    run_start = None
    for x in range(lo, hi):
        if profile[x] < threshold:
            if run_start is None:
                run_start = x
        else:
            if run_start is not None:
                run_len = x - run_start
                if run_len > best_len:
                    best_start, best_len = run_start, run_len
                run_start = None
    if run_start is not None and hi - run_start > best_len:
        best_start, best_len = run_start, hi - run_start
    if best_len >= width * _GUTTER_MIN_RATIO:
        gutter_end = best_start + best_len
        total_ink = float(ink.sum())
        left_ink = float(ink[:, :best_start].sum())
        right_ink = float(ink[:, gutter_end:].sum())
        if left_ink >= total_ink * _SIDE_INK_RATIO and right_ink >= total_ink * _SIDE_INK_RATIO:
            return "two_column"
    return "single"


def pymupdf_csGRAY(_page):
    """惰性取 pymupdf.csGRAY（避免模块级导入 pymupdf）。"""
    pymupdf = _import_pymupdf()
    return pymupdf.csGRAY


def preflight_scan_pdf(src_pdf, sample_pages=_PREFLIGHT_SAMPLE_PAGES):
    """OCR 前版面预检：采样若干页判断双栏/空白/过糊（方案 §6）。

    返回 {"ok": bool, "reason": str}；reason ∈ "" | "two_column" | "blank" | "blurry"。
    任一采样页双栏即拒绝；全部采样页空白/过糊才拒绝（书籍常有空白反面页）。
    """
    pymupdf = _import_pymupdf()
    doc = pymupdf.open(src_pdf)
    try:
        count = doc.page_count
        if count == 0:
            return {"ok": False, "reason": "blank"}
        verdicts = [_page_layout_verdict(doc[i])
                    for i in _sample_indices(count, sample_pages)]
        if "two_column" in verdicts:
            return {"ok": False, "reason": "two_column"}
        if all(v in ("blank", "blurry") for v in verdicts):
            return {"ok": False, "reason": "blank" if "blank" in verdicts else "blurry"}
        return {"ok": True, "reason": ""}
    finally:
        doc.close()


# ── PaddleOCR 识别（惰性导入，实例进程级缓存）──

_ocr_instance = None
_ocr_init_lock = threading.Lock()
_ocr_available_cache = None


def ocr_available():
    """paddle/paddleocr 可导入即视为可用；结果进程级缓存。"""
    global _ocr_available_cache
    if _ocr_available_cache is None:
        try:
            import paddleocr  # noqa: F401  内部会连带导入 paddle
            _ocr_available_cache = True
        except Exception:
            _ocr_available_cache = False
    return _ocr_available_cache


def _load_paddle_stack():
    """按试点顺序加载：先 paddle 并关闭 mkldnn，再导入 paddleocr。"""
    import paddle
    try:
        paddle.set_flags({"FLAGS_use_mkldnn": False})
    except Exception:
        pass  # 个别版本无此开关时忽略
    import paddleocr
    return paddleocr


def _build_ocr_instance():
    paddleocr = _load_paddle_stack()
    return paddleocr.PaddleOCR(
        enable_mkldnn=False,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        lang="ch",
    )


def _get_ocr_instance():
    """进程级缓存 PaddleOCR 实例（模型加载约 10-20s，只做一次）。"""
    global _ocr_instance
    if _ocr_instance is None:
        with _ocr_init_lock:
            if _ocr_instance is None:
                _ocr_instance = _build_ocr_instance()
    return _ocr_instance


def _page_to_bgr(page, dpi):
    """页面渲染为 BGR numpy 数组（内存中，不落盘）。"""
    numpy = _import_numpy()
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    img = numpy.frombuffer(pix.samples, dtype=numpy.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4:
        img = img[:, :, :3]
    return img[:, :, ::-1]  # RGB → BGR（PaddleOCR ndarray 输入约定）


def _lines_from_result(result_item):
    """单页识别结果 → 按 y 坐标排序的文本行列表。"""
    texts = list(result_item.get("rec_texts") or [])
    polys = result_item.get("dt_polys")
    if polys is not None:
        try:
            if len(polys) == len(texts):
                numpy = _import_numpy()
                order = sorted(range(len(texts)),
                               key=lambda i: float(numpy.asarray(polys[i])[:, 1].min()))
                texts = [texts[i] for i in order]
        except (TypeError, ValueError):
            pass  # 坐标异常时保持原始顺序
    return [t.strip() for t in texts if t and t.strip()]


def _recognize(instance, img):
    """单页识别（拆出便于测试注入假模型）。"""
    results = instance.predict(img)
    lines = []
    for item in results:
        lines.extend(_lines_from_result(item))
    return lines


def ocr_pdf_to_pages(src_pdf, on_progress=None, cancel_check=None, dpi=300):
    """扫描版 PDF → 逐页文本（每页一个 "\\n" 连接的字符串）。

    - PyMuPDF 按 dpi（默认 300）逐页渲染到内存，不落盘；
    - PaddleOCR 逐页识别；on_progress(当前页, 总页数) 每页汇报一次；
    - cancel_check() 返回 True 时立即抛出 OcrCancelled（方案 §6：取消即时生效）。
    """
    pymupdf = _import_pymupdf()
    instance = _get_ocr_instance()
    doc = pymupdf.open(src_pdf)
    try:
        total = doc.page_count
        pages = []
        for index in range(total):
            if cancel_check is not None and cancel_check():
                raise OcrCancelled()
            img = _page_to_bgr(doc[index], dpi)
            lines = _recognize(instance, img)
            pages.append("\n".join(lines))
            if on_progress is not None:
                on_progress(index + 1, total)
        return pages
    finally:
        doc.close()
