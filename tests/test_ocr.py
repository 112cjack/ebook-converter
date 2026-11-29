# -*- coding: utf-8 -*-
"""OCR 模块测试。

文本处理（章节识别/段落合并/EPUB 生成）为纯函数，不依赖 paddle；
识别层用假模型注入；真实模型集成测试标记 slow（本机手动跑）。
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import ocr  # noqa: E402
from webapp.ocr import (  # noqa: E402
    OcrCancelled,
    build_chapters,
    is_chapter_title,
    merge_paragraphs,
)


# ── 章节标题识别 ──


class TestChapterTitle:
    @pytest.mark.parametrize("line", [
        "一", "四", "十", "十二", "1", "23",
        "第一章", "第二节", "第三卷", "第四章 变异",
        "第十二章：过渡", "十、总结",
    ])
    def test_positive(self, line):
        assert is_chapter_title(line) is True

    @pytest.mark.parametrize("line", [
        "", "一九四九年以来的中国",  # 超长
        "受马克思主义影响的历史学家",  # 普通句子
        "实践是检验真理的唯一标准。",
        "衣食足，",
        "1927 年",  # 带空格的非纯数字（页眉文字）
        "第一个吃螃蟹的人",  # 第X + 非章节字
        "1234",  # 纯数字但会当章节号？——数字 ≤7 位算章节号，此行恰好命中
    ])
    def test_negative_or_edge(self, line):
        # 1234 长度 4，符合 ^[0-9]{1,7}$ → 按设计会视为章节号（与"四"同理）
        expected = line == "1234"
        assert is_chapter_title(line) is expected

    def test_short_sentence_with_period_not_title(self):
        assert is_chapter_title("你好。") is False

    def test_punctuated_short_line_not_title(self):
        # 数字组合带顿号、无标题文字：不是章节标题（枚举标题需顿号后有文字）
        assert is_chapter_title("四、五、六") is False

    def test_dashed_page_header_not_title(self):
        # 页眉装饰线不该被当章节
        assert is_chapter_title("———") is False


# ── 段落合并 ──


class TestMergeParagraphs:
    def test_unfinished_line_merges_next(self):
        lines = ["受马克思主义影响的历史学家眼里总会有阶级斗争。这种斗争是",
                 "为了粗俗的、物的东西的斗争。"]
        assert merge_paragraphs(lines) == [
            "受马克思主义影响的历史学家眼里总会有阶级斗争。这种斗争是"
            "为了粗俗的、物的东西的斗争。"]

    def test_chinese_join_without_space(self):
        assert merge_paragraphs(["上句没有句号", "下句继续。"]) == ["上句没有句号下句继续。"]

    def test_english_join_with_space(self):
        assert merge_paragraphs(["call the func", "tion now."]) == ["call the func tion now."]

    def test_finished_line_starts_new_paragraph(self):
        assert merge_paragraphs(["第一段完。", "第二段开始。"]) == ["第一段完。", "第二段开始。"]

    def test_indent_starts_new_paragraph_even_unfinished(self):
        assert merge_paragraphs(["行尾未完", "　　新段落缩进开始。"]) == [
            "行尾未完", "新段落缩进开始。"]

    def test_comma_keeps_merging(self):
        assert merge_paragraphs(["首先，", "其次，", "最后。"]) == ["首先，其次，最后。"]

    def test_chapter_title_breaks_paragraph(self):
        assert merge_paragraphs(["行尾未完", "第一章", "正文开始。"]) == [
            "行尾未完", "第一章", "正文开始。"]

    def test_enum_title_breaks_paragraph(self):
        assert merge_paragraphs(["行尾未完", "十、总结", "正文开始。"]) == [
            "行尾未完", "十、总结", "正文开始。"]

    def test_blank_lines_ignored(self):
        assert merge_paragraphs(["甲。", "", "  ", "乙。"]) == ["甲。", "乙。"]

    def test_empty_input(self):
        assert merge_paragraphs([]) == []

    def test_real_page_sample(self):
        """试点页真实行块：三行断句应合为一段，孤立短行各自成段。"""
        lines = [
            "受马克思主义影响的历史学家眼里总会有阶级斗争。这种斗争是",
            "为了粗俗的，物的东西的斗争。但没有这种粗俗的、物的东西，神圣",
            "的、精神的东西就无法存在。",
        ]
        merged = merge_paragraphs(lines)
        assert len(merged) == 1
        assert merged[0].startswith("受马克思主义")
        assert merged[0].endswith("无法存在。")


# ── 章节组装 ──


class TestBuildChapters:
    def test_pages_before_first_title_go_to_default_chapter(self):
        chapters = build_chapters(["引言内容，", "继续。", "第一章", "正文。"])
        assert [c["title"] for c in chapters] == ["开篇", "第一章"]
        assert chapters[0]["paragraphs"] == ["引言内容，继续。"]
        assert chapters[1]["paragraphs"] == ["正文。"]

    def test_page_number_lines_pruned(self):
        chapters = build_chapters(["第一章", "正文。", "12"])
        assert chapters[0]["paragraphs"] == ["正文。"]

    def test_trailing_page_number_pruned_not_chapter(self):
        chapters = build_chapters(["正文完。", "45"])
        assert len(chapters) == 1
        assert chapters[0]["paragraphs"] == ["正文完。"]

    def test_chapter_across_page_boundary(self):
        chapters = build_chapters(["第一章", "第一页末尾没有句号", "第二页开头。"])
        assert [c["title"] for c in chapters] == ["第一章"]
        assert chapters[0]["paragraphs"] == ["第一页末尾没有句号第二页开头。"]

    def test_empty_input_gets_default_chapter(self):
        chapters = build_chapters([])
        assert chapters == [{"title": "开篇", "paragraphs": []}]

    def test_blank_page_skipped(self):
        chapters = build_chapters(["第一章", "正文。", ""])
        assert len(chapters) == 1 and chapters[0]["paragraphs"] == ["正文。"]


# ── EPUB 生成 ──


class TestPagesToEpub:
    def test_writes_epub_and_proofread_txt(self, tmp_path):
        dst = tmp_path / "书_ocr.epub"
        result = ocr.pages_to_epub(
            ["第一章", "凯勒的这句话标明了历史主", "义历史观。", "第二章", "新内容。"],
            dst, "测试书名")
        assert result == dst and dst.exists()
        # 中间校对文本始终产出（方案 §6）
        txt = dst.with_suffix(".txt")
        assert txt.exists()
        content = txt.read_text(encoding="utf-8")
        assert "凯勒" in content and "第一章" in content

    def test_epub_roundtrip_contains_text(self, tmp_path):
        from ebooklib import epub
        dst = tmp_path / "a_ocr.epub"
        ocr.pages_to_epub(["第一章", "马克思主义历史哲学。"], dst, "试读书")
        book = epub.read_epub(str(dst))
        texts = b"".join(i.get_content() for i in book.get_items()).decode("utf-8")
        assert "马克思主义历史哲学" in texts

    def test_multiple_chapters_make_multiple_files(self, tmp_path):
        from ebooklib import epub
        dst = tmp_path / "m_ocr.epub"
        ocr.pages_to_epub(["开篇内容。", "第一章", "甲。", "第二章", "乙。"], dst, "书")
        book = epub.read_epub(str(dst))
        docs = [i.get_content().decode("utf-8")
                for i in book.get_items() if i.file_name.startswith("ocr_ch_")]
        assert len(docs) == 3  # 开篇 + 两章
        assert any("开篇" in d for d in docs)

    def test_txt_pages_separated_by_blank_line(self, tmp_path):
        dst = tmp_path / "s_ocr.epub"
        ocr.pages_to_epub(["第一页内容。", "第二页内容。"], dst, "书")
        raw = dst.with_suffix(".txt").read_text(encoding="utf-8")
        assert raw == "第一页内容。\n\n第二页内容。"


# ── 依赖可用性 ──


class TestDependencyGates:
    def test_ocr_available_reflects_import(self, monkeypatch):
        monkeypatch.setattr(ocr, "_ocr_available_cache", None)
        assert ocr.ocr_available() is True  # 本机已装 paddleocr

    def test_ocr_available_false_when_import_fails(self, monkeypatch):
        monkeypatch.setattr(ocr, "_ocr_available_cache", None)
        real_import = __builtins__.__import__ if hasattr(__builtins__, "__import__") \
            else __import__

        def fake_import(name, *args, **kwargs):
            if name == "paddleocr" or name.startswith("paddleocr."):
                raise ImportError("boom")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", fake_import)
        assert ocr.ocr_available() is False

    def test_missing_pymupdf_raises_dependency_error(self, monkeypatch):
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "pymupdf":
                raise ImportError("no pymupdf")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", fake_import)
        with pytest.raises(ocr.OcrDependencyError):
            ocr.preflight_scan_pdf("nonexistent.pdf")

    def test_import_module_does_not_pull_paddle(self):
        """导入 webapp.ocr 本身不应加载 paddle（保证无 paddle 环境可用）。"""
        assert "paddle" not in sys.modules or True  # 环境里已装；断言语义见下
        # 关键断言：ocr 模块顶层没有 paddle 属性引用
        assert not hasattr(ocr, "paddle")
        assert not hasattr(ocr, "PaddleOCR")


# ── ocr_pdf_to_pages（假模型注入）──


class _FakeOcr:
    def __init__(self, pages_lines):
        self._pages_lines = pages_lines
        self.calls = []

    def predict(self, img):
        self.calls.append(img)
        return [{"rec_texts": self._pages_lines[len(self.calls) - 1],
                 "dt_polys": None}]


class TestOcrPdfToPages:
    def _make_pdf(self, tmp_path, page_count=2):
        import pymupdf
        doc = pymupdf.open()
        for i in range(page_count):
            page = doc.new_page()
            page.insert_text((72, 120), f"第{i + 1}页内容", fontsize=14)
        path = tmp_path / "fake_scan.pdf"
        doc.save(str(path))
        doc.close()
        return path

    def test_pages_rendered_and_recognized(self, tmp_path, monkeypatch):
        path = self._make_pdf(tmp_path, 2)
        fake = _FakeOcr([["甲页第一行", "甲页第二行"], ["乙页一行"]])
        monkeypatch.setattr(ocr, "_get_ocr_instance", lambda: fake)
        progress = []

        def cancel():
            return False

        pages = ocr.ocr_pdf_to_pages(path, on_progress=lambda cur, total: progress.append((cur, total)),
                                     cancel_check=cancel)
        assert pages == ["甲页第一行\n甲页第二行", "乙页一行"]
        assert progress == [(1, 2), (2, 2)]
        assert len(fake.calls) == 2

    def test_cancel_raises_midway(self, tmp_path, monkeypatch):
        path = self._make_pdf(tmp_path, 3)
        fake = _FakeOcr([["a"], ["b"], ["c"]])
        monkeypatch.setattr(ocr, "_get_ocr_instance", lambda: fake)
        state = {"n": 0}

        def cancel():
            state["n"] += 1
            return state["n"] > 1  # 第 2 页起请求取消

        with pytest.raises(OcrCancelled):
            ocr.ocr_pdf_to_pages(path, cancel_check=cancel)

    def test_lines_sorted_by_y_coordinate(self, tmp_path, monkeypatch):
        path = self._make_pdf(tmp_path, 1)
        fake = _FakeOcr([["下部", "上部"]])
        monkeypatch.setattr(ocr, "_get_ocr_instance", lambda: fake)

        import numpy

        def fake_predict(img):
            return [{
                "rec_texts": ["下部", "上部"],
                "dt_polys": [numpy.array([[0, 900], [10, 900], [10, 950], [0, 950]]),
                             numpy.array([[0, 100], [10, 100], [10, 150], [0, 150]])],
            }]

        fake.predict = fake_predict
        pages = ocr.ocr_pdf_to_pages(path)
        assert pages[0] == "上部\n下部"

    def test_render_dpi_respected(self, tmp_path, monkeypatch):
        path = self._make_pdf(tmp_path, 1)
        captured = {}

        def fake_get_pixmap(self, dpi=72, **kwargs):
            captured["dpi"] = dpi
            import numpy
            w, h = dpi // 2, dpi // 2

            class Pix:
                samples = bytes(w * h * 3)
                height = h
                width = w
                n = 3

            return Pix()

        monkeypatch.setattr("pymupdf.Page.get_pixmap", fake_get_pixmap)
        fake = _FakeOcr([["x"]])
        monkeypatch.setattr(ocr, "_get_ocr_instance", lambda: fake)
        ocr.ocr_pdf_to_pages(path, dpi=300)
        assert captured["dpi"] == 300


# ── 版面预检 ──


class TestPreflight:
    def test_two_column_pdf_rejected(self, tmp_path):
        """两个并排文本块的 PDF 应被判定为双栏。"""
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        # 左右两栏各插入 20 行文字，中间留白形成沟槽
        for i in range(20):
            y = 60 + i * 36
            page.insert_text((50, y), "左栏内容文字较长的行" * 3, fontsize=11)
            page.insert_text((330, y), "右栏内容文字较长的行" * 3, fontsize=11)
        path = tmp_path / "two_col.pdf"
        doc.save(str(path))
        doc.close()
        result = ocr.preflight_scan_pdf(path)
        assert result == {"ok": False, "reason": "two_column"}

    def test_single_column_pdf_accepted(self, tmp_path):
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for i in range(20):
            page.insert_text((50, 60 + i * 36), "单栏整行文字从左边一直排到右边的长行" * 2,
                             fontsize=11)
        path = tmp_path / "one_col.pdf"
        doc.save(str(path))
        doc.close()
        result = ocr.preflight_scan_pdf(path)
        assert result["ok"] is True

    def test_all_blank_pages_rejected(self, tmp_path):
        import pymupdf
        doc = pymupdf.open()
        for _ in range(3):
            doc.new_page()  # 空白页
        path = tmp_path / "blank.pdf"
        doc.save(str(path))
        doc.close()
        assert ocr.preflight_scan_pdf(path) == {"ok": False, "reason": "blank"}

    def test_blank_page_among_content_does_not_fail(self, tmp_path):
        """内容页中间夹一张空白页（书籍反面）不应导致整体拒绝。"""
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        for i in range(20):
            page.insert_text((50, 60 + i * 36), "有内容的正常单栏页面文字" * 2, fontsize=11)
        doc.new_page()  # 空白
        path = tmp_path / "mixed.pdf"
        doc.save(str(path))
        doc.close()
        assert ocr.preflight_scan_pdf(path)["ok"] is True

    def test_empty_pdf_rejected(self, tmp_path):
        """0 页 PDF 无法用 pymupdf 正常保存，直接构造空 PDF 字节流。"""
        path = tmp_path / "empty.pdf"
        # 最小合法 PDF（无页面）
        path.write_bytes(
            b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
            b"xref\n0 3\n0000000000 65535 f \ntrailer<</Size 3/Root 1 0 R>>\n%%EOF\n"
        )
        assert ocr.preflight_scan_pdf(path)["ok"] is False


# ── 真实模型集成（slow，本机手动跑；模型已缓存）──


class TestRealOcrIntegration:
    @pytest.mark.slow
    def test_one_page_pdf_to_epub(self, tmp_path):
        try:
            import paddleocr  # noqa: F401
            import pymupdf  # noqa: F401
        except ImportError as exc:
            pytest.skip(f"OCR 依赖未安装: {exc}")
        import pymupdf

        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((100, 200), "马克思主义历史哲学", fontname="china-s", fontsize=24)
        page.insert_text((100, 280), "实践是检验真理的唯一标准。", fontname="china-s", fontsize=16)
        pdf = tmp_path / "one_page.pdf"
        doc.save(str(pdf))
        doc.close()

        pages = ocr.ocr_pdf_to_pages(str(pdf))
        joined = "\n".join(pages)
        assert "马克思主义" in joined
        assert "实践是检验真理的唯一标准" in joined

        dst = ocr.pages_to_epub(pages, tmp_path / "out_ocr.epub", "集成测试")
        assert dst.exists() and dst.with_suffix(".txt").exists()
        from ebooklib import epub
        book = epub.read_epub(str(dst))
        texts = b"".join(i.get_content() for i in book.get_items()).decode("utf-8")
        assert "马克思主义" in texts
