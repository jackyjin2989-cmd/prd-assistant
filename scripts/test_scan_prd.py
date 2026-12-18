#!/usr/bin/env python3
"""scan_prd.py 的自动化测试（stdlib unittest，零依赖）。

跑法：
    python3 scripts/test_scan_prd.py
    python3 -m unittest discover -s scripts -p 'test_*.py'

维护约定：**新增或修改检查项时，必须同时加一条「应报」与一条「不应报」的用例**。
扫描类工具的第一杀手是误报 —— 规则写宽了就会被使用者弃用，而误报只有跑真实语料
才会暴露（历史教训：裸 XXX 占位模式误报 `XXXX.txt.enc.TEMP`；未扣除兄弟文档引用
导致把别人引用的图片报成未引用）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE / "scan_prd.py"
TMP_ROOT = pathlib.Path(tempfile.gettempdir()).resolve()
sys.path.insert(0, str(HERE))
os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

spec = importlib.util.spec_from_file_location("scan_prd", SCRIPT)
scan_prd = importlib.util.module_from_spec(spec)
sys.modules["scan_prd"] = scan_prd
spec.loader.exec_module(scan_prd)

PY = sys.executable


class ScanPrdTest(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(prefix="scanner-", dir=TMP_ROOT)
        self.addCleanup(self._tmp.cleanup)
        self.dir = pathlib.Path(self._tmp.name)

    # ---------- 工具 ----------
    def write(self, name: str, text: str) -> pathlib.Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def scan(self, name: str, text: str):
        findings, _ = scan_prd.scan_file(self.write(name, text))
        return findings

    @staticmethod
    def errors(findings) -> list[str]:
        return [f.message for f in findings if f.level == "error"]

    @staticmethod
    def reviews(findings) -> list[str]:
        return [f.message for f in findings if f.level == "review"]

    # ---------- 表格列数 ----------
    def test_table_column_mismatch_is_error(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n| A | B |\n|---|---|\n| 1 | 2 | 3 |\n")
        self.assertTrue(any("表格列数不一致" in m for m in self.errors(findings)))

    def test_consistent_table_passes(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n| A | B |\n|---|---|\n| 1 | 2 |\n")
        self.assertEqual(findings, [])

    def test_escaped_pipe_does_not_break_columns(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n| A | B |\n|---|---|\n| `a\\|b` | 2 |\n")
        self.assertFalse(any("表格列数不一致" in m for m in self.errors(findings)))

    def test_fenced_code_is_ignored(self) -> None:
        text = "# 标题\n\n```\n| A | B |\n|---|---|\n| 1 | 2 | 3 |\n### 跳级标题\n```\n"
        findings = self.scan("t.md", text)
        self.assertEqual(self.errors(findings), [])
        self.assertFalse(any("表格" in m or "层级" in m for m in self.reviews(findings)))

    # ---------- 标题层级 ----------
    def test_heading_level_jump_is_review(self) -> None:
        findings = self.scan("t.md", "# 一级\n\n### 直接三级\n")
        self.assertTrue(any("标题层级跳级" in m for m in self.reviews(findings)))

    def test_sequential_headings_pass(self) -> None:
        findings = self.scan("t.md", "# 一级\n\n## 二级\n\n### 三级\n")
        self.assertEqual(findings, [])

    # ---------- 图片 ----------
    def test_missing_image_and_empty_alt_are_errors(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n![](images/missing.png)\n")
        self.assertTrue(any("图片缺替代文本" in m for m in self.errors(findings)))
        self.assertTrue(any("图片文件不存在" in m for m in self.errors(findings)))

    def test_absolute_image_path_is_error(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n![图](/tmp/a.png)\n")
        self.assertTrue(any("绝对路径" in m for m in self.errors(findings)))

    def test_image_numbering_gap_is_review(self) -> None:
        self.write("images/01-a.png", "")
        self.write("images/03-c.png", "")
        text = "# 标题\n\n![a](images/01-a.png)\n\n![c](images/03-c.png)\n"
        findings = self.scan("t.md", text)
        self.assertTrue(any("编号不连续" in m for m in self.reviews(findings)))

    def test_unused_image_is_review(self) -> None:
        self.write("images/01-a.png", "")
        self.write("images/02-orphan.png", "")
        # 契约收窄：孤儿图只检查显式指定的资源目录，保留原应报断言。
        findings, _ = scan_prd.scan_file(self.write("t.md", "# 标题\n\n![a](images/01-a.png)\n"),
                                        assets_dirs=[pathlib.Path("images")])
        self.assertTrue(any("未引用" in m and "02-orphan" in m for m in self.reviews(findings)))

    def test_sibling_reference_suppresses_unused(self) -> None:
        """兄弟文档（哪怕用的是普通链接）引用过的图片，不该报未引用。"""
        self.write("images/01-a.png", "")
        self.write("images/02-b.png", "")
        self.write("other.md", "# 别的文档\n\n[02](images/02-b.png)\n")
        # 根与资源目录均显式授权后才可读兄弟文档，仍保留原不应报断言。
        findings, _ = scan_prd.scan_file(self.write("t.md", "# 标题\n\n![a](images/01-a.png)\n"),
                                        root=self.dir, assets_dirs=[pathlib.Path("images")])
        self.assertFalse(any("未引用" in m for m in self.reviews(findings)))

    # ---------- 占位与残留词 ----------
    def test_placeholder_is_error(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n待补图\n")
        self.assertTrue(any("待补图" in m for m in self.errors(findings)))

    def test_normal_placeholder_wording_is_allowed(self) -> None:
        text = "# 标题\n\n输入框占位符随币种变化。\n\n该模块整块不占位，其余内容前移。\n"
        findings = self.scan("t.md", text)
        self.assertEqual(findings, [])

    def test_scope_exclusion_word_is_review(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n本期不做优惠功能。\n")
        self.assertTrue(any("本期不做" in m for m in self.reviews(findings)))

    # ---------- 链接 ----------
    def test_broken_relative_link_is_error(self) -> None:
        findings = self.scan("t.md", "# 标题\n\n[文档](doc/missing.md)\n")
        self.assertTrue(any("相对链接失效" in m for m in self.errors(findings)))

    # ---------- 目录扫描与退出码 ----------
    def test_collect_skips_noise_dirs(self) -> None:
        self.write("keep.md", "# 保留\n")
        self.write(".git/hidden.md", "# 版本控制\n")
        self.write("node_modules/dep.md", "# 依赖\n")
        found = [p.name for p in scan_prd.collect([str(self.dir)])]
        self.assertEqual(found, ["keep.md"])

    def test_cli_exit_codes(self) -> None:
        bad = self.write("bad.md", "# 标题\n\n![](images/missing.png)\n")
        result = subprocess.run([PY, str(SCRIPT), str(bad)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout)

        good = self.write("good.md", "# 标题\n\n| A | B |\n|---|---|\n| 1 | 2 |\n")
        result = subprocess.run([PY, str(SCRIPT), str(good)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ack_output_preserves_reason(self) -> None:
        path = self.write("ack-target.md", "# 标题\n## 验收标准\n保持已有行为。\n")
        findings, _ = scan_prd.scan_file(path)
        ack = {"version": 1, "entries": [{"fingerprint": f.fingerprint, "reason": "用户要求保留验收"}
                                        for f in findings if f.level == "review"]}
        ack_path = self.write("ack.json", json.dumps(ack))
        result = subprocess.run([PY, str(SCRIPT), str(path), "--ack", str(ack_path), "--json", "--strict"],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        found = json.loads(result.stdout)["files"][0]["findings"]
        self.assertTrue(found)
        self.assertEqual(found[0]["acknowledgement_reason"], "用户要求保留验收")

    def test_ack_does_not_expand_default_scan_root(self) -> None:
        path = self.write("delivery/prd.md", "# 标题\n正常正文。\n")
        ack_path = self.write("outside.json", '{"version": 1, "entries": []}')
        with patch.object(pathlib.Path, "read_text", side_effect=AssertionError("不应读取根外ack")):
            code = scan_prd.main([str(path), "--ack", str(ack_path), "--json"])
        self.assertEqual(code, 2)

    # ---------- G07/G08 回归：正文与结构 ----------
    def test_words_and_links_ignore_fences_comments_inline(self) -> None:
        text = '# 标题\n````md\n```\nTODO ![图](missing.png)\n~~~\n````\n<!-- TODO -->\n`TODO [文](missing.md)`\n'
        self.assertEqual(self.scan("t.md", text), [])

    def test_real_placeholder_preserves_original_line(self) -> None:
        findings = self.scan("t.md", "<!-- TODO\n隐藏 -->\n`TODO`\nTODO\n")
        self.assertEqual([(f.code, f.line) for f in findings], [("PLACEHOLDER", 4)])

    def test_indented_backticks_do_not_hide_heading(self) -> None:
        findings = self.scan("t.md", "# 一级\n\n    ```\n\n### 正文\n")
        self.assertIn("HEADING_JUMP", [f.code for f in findings])

    def test_optional_outer_table_pipes(self) -> None:
        findings = self.scan("t.md", "A | B\n:---|---:\n1 | 2 | 3\n")
        self.assertEqual([f.code for f in findings], ["TABLE_COLUMNS"])

    def test_invalid_table_separator_is_not_table(self) -> None:
        for separator in ("|---||", "|---|text|", "|:|---|", "|---|---|---|"):
            with self.subTest(separator=separator):
                self.assertEqual(self.scan("t.md", f"|A|B|\n{separator}\n|1|2|3|\n"), [])

    def test_inline_code_raw_pipe_ignored_by_declared_subset(self) -> None:
        self.assertEqual(self.scan("t.md", "A | B\n---|---\n`a|b` | 2\n"), [])

    def test_even_backslash_does_not_escape_pipe(self) -> None:
        self.assertEqual(scan_prd.count_unescaped_pipes(r"a\\|b"), 1)
        self.assertEqual(scan_prd.count_unescaped_pipes(r"a\|b"), 0)

    def test_bom_and_crlf_heading(self) -> None:
        for text in ("\ufeff# 一级\n### 三级", "# 一级\r\n### 三级"):
            with self.subTest(text=text):
                self.assertEqual([f.code for f in self.scan("t.md", text)], ["HEADING_JUMP"])

    def test_optional_section_is_review_not_semantic_proof(self) -> None:
        self.assertEqual([f.code for f in self.scan("t.md", "# 改动\n## 验收标准\n具体内容")], ["OPTIONAL_SECTION"])

    def test_numbered_optional_sections(self) -> None:
        for title in ("1. 验收标准", "2.1 测试用例", "3、 FAQ", "4.2. 成功判定"):
            with self.subTest(title=title):
                findings = self.scan("t.md", "# 改动\n## " + title)
                self.assertEqual([(f.code, f.level, f.line) for f in findings],
                                 [("OPTIONAL_SECTION", "review", 2)])

    def test_numbered_business_heading_is_not_optional(self) -> None:
        self.assertEqual(self.scan("t.md", "# 改动\n## 2.1 保存结果\n## 3. 验收标准字段展示"), [])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "平台无 FIFO")
    def test_fifo_inputs_return_without_blocking(self) -> None:
        fifo = self.dir / "pipe.md"
        os.mkfifo(fifo)
        code = "import scan_prd,sys,pathlib; f,_=scan_prd.scan_file(pathlib.Path(sys.argv[1])); assert f[0].code=='INPUT_READ'"
        result = subprocess.run([PY, "-B", "-c", code, str(fifo)], cwd=HERE,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        doc = self.write("doc.md", "# 页面\n正文")
        result = subprocess.run([PY, "-B", str(SCRIPT), str(doc), "--ack", str(fifo), "--json"],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["exit_code"], 2)

    # ---------- 链接、图片与编码 ----------
    def test_angle_encoded_nested_and_titles_existing(self) -> None:
        self.write("with space.md", "# 说明")
        self.write("a(b).png", "")
        findings = self.scan("t.md", '[文](<with space.md> "标题")\n[文](with%20space.md)\n![图](a(b).png)')
        self.assertEqual(findings, [])

    def test_reference_missing_files_detected(self) -> None:
        findings = self.scan("t.md", "![图][i]\n[说明][]\n[i]: missing.png\n[说明]: missing.md")
        self.assertEqual([f.code for f in findings], ["IMAGE_MISSING", "LINK_MISSING"])

    def test_html_unquoted_missing_and_empty_alt(self) -> None:
        self.write("a.png", "")
        findings = self.scan("t.md", '<img src=missing.png alt=图>\n<img src="a.png" alt="">')
        self.assertEqual([f.code for f in findings], ["IMAGE_MISSING", "IMAGE_ALT"])

    def test_html_missing_alt_and_src(self) -> None:
        findings = self.scan("t.md", "<img>")
        self.assertEqual([f.code for f in findings], ["IMAGE_ALT", "IMAGE_SOURCE"])

    def test_local_query_uses_path_only_and_fragment_review(self) -> None:
        self.write("page.html", "<div></div>")
        self.write("image.svg", "<svg/>")
        findings = self.scan("t.md", "[文](page.html?state=empty#panel)\n![图](image.svg?v=1#view)")
        self.assertEqual([f.code for f in findings], ["FRAGMENT_UNCHECKED"] * 2)

    def test_fragment_only_does_not_read_sibling(self) -> None:
        self.assertEqual([f.code for f in self.scan("t.md", "[文](#missing)")], ["FRAGMENT_UNCHECKED"])

    def test_external_not_network_or_local_probe(self) -> None:
        file = self.write("t.md", "[文](https://example.invalid/a?q=1#part)\n![图](https://example.invalid/a.png)")
        with patch.object(pathlib.Path, "exists", side_effect=AssertionError("外链不得 exists")):
            findings, stats = scan_prd.scan_file(file)
        self.assertEqual(findings, [])
        self.assertEqual(stats["external_unchecked"], 2)

    def test_empty_target_and_undefined_reference_review(self) -> None:
        findings = self.scan("t.md", "[文](   )\n[说明][missing]")
        self.assertEqual([f.code for f in findings], ["LINK_EMPTY", "REFERENCE_UNDEFINED"])

    def test_missing_file_and_bad_encoding_structured(self) -> None:
        findings, _ = scan_prd.scan_file(self.dir / "missing.md")
        self.assertEqual(findings[0].code, "INPUT_READ")
        file = self.write("bad.md", "")
        file.write_bytes(b"# title\n\xff")
        self.assertEqual(scan_prd.scan_file(file)[0][0].code, "INPUT_ENCODING")
        self.assertEqual(self.scan("bad.md", "\ufffd")[0].code, "INPUT_ENCODING")

    def test_reused_image_deduplicated_after_path_normalization(self) -> None:
        self.write("images/01-a.png", "")
        text = "![图](images/01-a.png)\n![图](./images/%30%31-a.png)\n![图](images/../images/01-a.png)"
        self.assertEqual(self.scan("t.md", text), [])

    def test_number_sequences_separate_directories(self) -> None:
        self.write("a/01-a.png", "")
        self.write("b/01-b.png", "")
        self.assertEqual(self.scan("t.md", "![图](a/01-a.png)\n![图](b/01-b.png)"), [])

    def test_orphans_not_claimed_without_asset_directory(self) -> None:
        self.write("images/orphan.png", "")
        file = self.write("t.md", "# 标题")
        findings, stats = scan_prd.scan_file(file)
        self.assertEqual(findings, [])
        self.assertEqual(stats["assets_dirs_checked"], 0)

    def test_orphan_only_directory_found_when_explicit(self) -> None:
        self.write("images/orphan.png", "")
        findings, _ = scan_prd.scan_file(self.write("t.md", "# 标题"), assets_dirs=[pathlib.Path("images")])
        self.assertEqual([f.code for f in findings], ["IMAGE_UNUSED"])

    def test_same_basename_current_doc_not_confused(self) -> None:
        self.write("images/same.png", "")
        self.write("other/same.png", "")
        findings, _ = scan_prd.scan_file(self.write("t.md", "![图](other/same.png)"), assets_dirs=[pathlib.Path("images")])
        self.assertEqual([f.code for f in findings], ["IMAGE_UNUSED"])
        self.assertIn("images/same.png", findings[0].message)

    def test_same_basename_sibling_not_confused(self) -> None:
        self.write("images/same.png", "")
        self.write("other/same.png", "")
        self.write("other.md", "[图](other/same.png)")
        findings, _ = scan_prd.scan_file(self.write("t.md", "# 标题"), root=self.dir, assets_dirs=[pathlib.Path("images")])
        self.assertEqual([f.code for f in findings], ["IMAGE_UNUSED"])

    # ---------- 授权根与人工 canary ----------
    def test_parent_shared_allowed_only_with_explicit_root(self) -> None:
        self.write("shared/a.png", "")
        file = self.write("docs/t.md", "![图](../shared/a.png)")
        self.assertEqual(scan_prd.scan_file(file, root=self.dir)[0], [])
        self.assertEqual(scan_prd.scan_file(file)[0][0].code, "PATH_UNSAFE")

    def test_encoded_absolute_and_nested_escape_no_probe(self) -> None:
        targets = ("C%3A%2Foutside/a.png", "%5c%5cserver/share/a.png", "file%3A%2F%2Fa.png", "%252e%252e/outside.md")
        file = self.write("t.md", "\n".join(f"![图]({target})" for target in targets))
        with patch.object(pathlib.Path, "exists", side_effect=AssertionError("越界前不得 exists")), \
             patch.object(pathlib.Path, "iterdir", side_effect=AssertionError("越界前不得遍历")):
            findings, _ = scan_prd.scan_file(file)
        self.assertEqual([f.code for f in findings], ["PATH_UNSAFE"] * 4)

    def test_parent_escape_no_metadata_or_read_canary(self) -> None:
        self.write("outside/canary.md", "人工 CANARY")
        file = self.write("root/t.md", "[文](../outside/canary.md)")
        real_open = pathlib.Path.open
        opened = []
        def guarded(path, *args, **kwargs):
            opened.append(path)
            self.assertEqual(path, file)
            return real_open(path, *args, **kwargs)
        with patch.object(pathlib.Path, "open", guarded), \
             patch.object(pathlib.Path, "exists", side_effect=AssertionError("越界不 stat")), \
             patch.object(pathlib.Path, "iterdir", side_effect=AssertionError("越界不枚举")):
            findings, _ = scan_prd.scan_file(file)
        self.assertEqual([f.code for f in findings], ["PATH_UNSAFE"])
        self.assertEqual(opened, [file])

    def test_single_file_never_reads_unselected_sibling(self) -> None:
        file = self.write("t.md", "# 正文")
        self.write("sibling.md", "人工 CANARY")
        real_open = pathlib.Path.open
        opened = []
        def guarded(path, *args, **kwargs):
            opened.append(path)
            self.assertEqual(path, file)
            return real_open(path, *args, **kwargs)
        with patch.object(pathlib.Path, "open", guarded):
            self.assertEqual(scan_prd.scan_file(file, root=self.dir)[0], [])
        self.assertEqual(opened, [file])

    def test_actual_symlink_main_and_sibling_canary(self) -> None:
        outside = self.write("outside/canary.md", "人工 CANARY")
        file = self.write("root/t.md", "# 正文")
        self.write("root/images/orphan.png", "")
        link = file.parent / "linked.md"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"无法创建真实 symlink：{exc}")
        real_open = pathlib.Path.open
        opened = []
        def guarded(path, *args, **kwargs):
            opened.append(path)
            self.assertNotEqual(path.resolve(), outside)
            return real_open(path, *args, **kwargs)
        with patch.object(pathlib.Path, "open", guarded):
            findings, _ = scan_prd.scan_file(link)
            self.assertEqual(findings[0].code, "PATH_BOUNDARY")
            findings, _ = scan_prd.scan_file(file, root=file.parent, assets_dirs=[pathlib.Path("images")])
            self.assertEqual([f.code for f in findings], ["IMAGE_UNUSED"])
            self.assertEqual(scan_prd.collect([str(file.parent)]), [file])
        self.assertEqual(opened, [file])

    def test_actual_directory_symlink_not_followed_inside_root(self) -> None:
        self.write("source/canary.md", "人工 CANARY")
        file = self.write("docs/t.md", "# 标题")
        link = file.parent / "linked"
        try:
            link.symlink_to(self.dir / "source", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"无法创建真实目录 symlink：{exc}")
        self.assertEqual(scan_prd.collect([str(file.parent)], root=self.dir), [file])
        with self.assertRaises(ValueError):
            scan_prd.collect([str(link)], root=self.dir)

    def test_actual_junction_not_traversed(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows junction 专项")
        import _winapi
        self.write("outside/canary.md", "人工 CANARY")
        file = self.write("root/t.md", "# 标题")
        _winapi.CreateJunction(str(self.dir / "outside"), str(file.parent / "junction"))
        self.assertEqual(scan_prd.collect([str(file.parent)]), [file])

    def test_asset_directory_escape_configuration_error(self) -> None:
        self.write("outside/a.png", "")
        file = self.write("root/t.md", "# 标题")
        findings, _ = scan_prd.scan_file(file, assets_dirs=[pathlib.Path("../outside")])
        self.assertEqual([f.code for f in findings], ["ASSET_INPUT"])

    def test_collect_deduplicates_case_extension_and_rejects_non_md(self) -> None:
        file = self.write("doc.MD", "# 标题")
        self.assertEqual(scan_prd.collect([str(self.dir), str(file), str(file)]), [file])
        with self.assertRaises(ValueError):
            scan_prd.collect([str(self.write("bad.txt", "# 标题"))])

    def test_multiple_targets_do_not_get_common_parent_root(self) -> None:
        left = self.write("left/a.md", "[文](../right/b.md)")
        right = self.write("right/b.md", "# 标题")
        contexts = scan_prd._collect_context([str(left), str(right)])
        self.assertEqual(contexts, {left: left.parent, right: right.parent})
        self.assertEqual(scan_prd.scan_file(left, root=contexts[left])[0][0].code, "PATH_UNSAFE")

    def test_directory_target_root_allows_shared_subdirectories(self) -> None:
        self.write("shared/a.md", "# 标题")
        file = self.write("docs/t.md", "[文](../shared/a.md)")
        contexts = scan_prd._collect_context([str(self.dir)])
        self.assertEqual(contexts[file], self.dir)
        self.assertEqual(scan_prd.scan_file(file, root=contexts[file])[0], [])

    # ---------- CLI、JSON、ack ----------
    def cli(self, *args: object):
        result = subprocess.run([PY, "-B", "-X", "utf8", str(SCRIPT), "--json", *(str(arg) for arg in args)],
                                capture_output=True, text=True, encoding="utf-8", cwd=self.dir)
        self.assertNotIn("Traceback", result.stderr)
        return result.returncode, json.loads(result.stdout)

    def ack_for(self, file: pathlib.Path, *, reason: str = "用户已确认保留") -> pathlib.Path:
        findings, _ = scan_prd.scan_file(file)
        return self.write("ack.json", json.dumps({"version": 1, "entries": [
            {"fingerprint": f.fingerprint, "reason": reason} for f in findings
        ]}, ensure_ascii=False))

    def test_cli_strict_pending_and_acknowledged_review(self) -> None:
        file = self.write("t.md", "# 标题\n本期不做批量操作")
        self.assertEqual(self.cli(file)[0], 0)
        self.assertEqual(self.cli("--strict", file)[0], 1)
        ack = self.ack_for(file)
        code, result = self.cli("--strict", "--ack", ack, file)
        self.assertEqual(code, 0)
        self.assertTrue(result["files"][0]["findings"][0]["acknowledged"])
        self.assertEqual(result["pending_review"], 0)

    def test_ack_never_suppresses_security_error(self) -> None:
        file = self.write("t.md", "![图](../outside/a.png)")
        ack = self.ack_for(file)
        code, result = self.cli("--strict", "--ack", ack, file)
        self.assertEqual(code, 1)
        self.assertFalse(result["files"][0]["findings"][0]["acknowledged"])

    def test_ack_stale_after_any_document_change(self) -> None:
        file = self.write("t.md", "本期不做批量操作")
        ack = self.ack_for(file)
        file.write_text("本期不做批量操作\n新增说明", encoding="utf-8")
        code, result = self.cli("--strict", "--ack", ack, file)
        self.assertEqual(code, 2)
        self.assertIn("过期", result["configuration_error"])

    def test_ack_empty_reason_invalid(self) -> None:
        file = self.write("t.md", "本期不做批量操作")
        self.assertEqual(self.cli("--ack", self.ack_for(file, reason="  "), file)[0], 2)

    def test_ack_malformed_schema_json_and_duplicates(self) -> None:
        file = self.write("t.md", "本期不做批量操作")
        fingerprint = scan_prd.scan_file(file)[0][0].fingerprint
        entry = {"fingerprint": fingerprint, "reason": "已确认"}
        values = ["not json", "[]", json.dumps({"version": True, "entries": []}),
                  json.dumps({"version": 1, "entries": [entry, entry]}),
                  json.dumps({"version": 2, "entries": []})]
        for body in values:
            with self.subTest(body=body):
                self.assertEqual(self.cli("--ack", self.write("ack.json", body), file)[0], 2)

    def test_ack_explicit_root_refuses_outside_before_read(self) -> None:
        file = self.write("root/t.md", "# 标题")
        ack = self.write("outside/ack.json", '{"version": 1, "entries": []}')
        self.assertEqual(self.cli("--root", file.parent, "--ack", ack, file)[0], 2)

    def test_ack_outside_requires_explicit_shared_root(self) -> None:
        file = self.write("root/t.md", "# 标题")
        ack = self.write("outside/ack.json", '{"version": 1, "entries": []}')
        # 与README统一：--ack只选文件，不隐式扩展已授权根；显式共享根才可读取。
        self.assertEqual(self.cli("--ack", ack, file)[0], 2)
        self.assertEqual(self.cli("--root", self.dir, "--ack", ack, file)[0], 0)

    def test_ack_public_api_and_stale_validation(self) -> None:
        file = self.write("t.md", "本期不做批量操作")
        value = json.loads(self.ack_for(file).read_text(encoding="utf-8"))
        self.assertTrue(scan_prd.scan_file(file, acknowledgements=value)[0][0].acknowledged)
        value["entries"][0]["fingerprint"] = "0" * 64
        with self.assertRaises(ValueError):
            scan_prd.scan_file(file, acknowledgements=value)

    def test_fingerprint_stable_and_bound_to_document_identity(self) -> None:
        file = self.write("one.md", "本期不做批量操作")
        other = self.write("two.md", "本期不做批量操作")
        first = scan_prd.scan_file(file)[0][0].fingerprint
        self.assertEqual(first, scan_prd.scan_file(file)[0][0].fingerprint)
        self.assertNotEqual(first, scan_prd.scan_file(other)[0][0].fingerprint)
        self.assertRegex(first, r"^[0-9a-f]{64}$")

    def test_cli_input_errors_exit_two_and_json(self) -> None:
        for args in ((), (self.dir / "missing.md",), (self.write("bad.txt", "x"),), ("--unknown",)):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args)[0], 2)
        invalid = self.write("bad.md", "")
        invalid.write_bytes(b"\xff")
        self.assertEqual(self.cli(invalid)[0], 2)

    def test_cli_assets_require_root_and_show_coverage(self) -> None:
        file = self.write("t.md", "# 标题")
        self.write("images/orphan.png", "")
        self.assertEqual(self.cli("--assets-dir", "images", file)[0], 2)
        code, result = self.cli("--root", self.dir, "--assets-dir", "images", "--strict", file)
        self.assertEqual(code, 1)
        self.assertEqual(result["files"][0]["findings"][0]["code"], "IMAGE_UNUSED")
        self.assertEqual(self.cli(file)[1]["scope"]["orphan_images"], "未检查")

    def test_cli_relative_explicit_root(self) -> None:
        file = self.write("root/t.md", "# 标题")
        self.assertEqual(self.cli("--root", "root", file)[0], 0)

    def test_cli_multi_document_ack_is_validated_globally(self) -> None:
        one = self.write("one.md", "本期不做批量操作")
        two = self.write("two.md", "本期不做批量操作")
        findings = scan_prd.scan_file(one)[0] + scan_prd.scan_file(two)[0]
        ack = self.write("ack.json", json.dumps({"version": 1, "entries": [
            {"fingerprint": f.fingerprint, "reason": "明确确认"} for f in findings
        ]}))
        code, result = self.cli("--strict", "--ack", ack, one, two, one)
        self.assertEqual(code, 0)
        self.assertEqual(len(result["files"]), 2)
        self.assertEqual(result["acknowledged"], 2)

    # ---------- 格式强约束：--profile / --deferred ----------
    def profiled(self, text: str, profile: str | None = None, deferred: str | list[str] | None = None):
        findings, _ = scan_prd.scan_file(self.write("profile.md", text), profile=profile, deferred=deferred)
        return [f.code for f in findings]

    def profile_findings(self, text: str, profile: str | None = None, deferred: str | list[str] | None = None):
        findings, _ = scan_prd.scan_file(self.write("profile.md", text), profile=profile, deferred=deferred)
        return findings

    @staticmethod
    def profile_base(profile: str) -> str:
        """各档位自身都合规的正文前缀，让同一批句子在 A/B/C 上都能跑。"""
        return "正文。\n\n" if profile == "A" else "# 总标题\n\n## 1. 背景\n\n"

    def test_profile_a_allows_ordered_list_without_title(self) -> None:
        text = "1. 标签为空时展示提示区，不阻止保存。\n2. 提示文案随币种变化。\n"
        self.assertEqual(self.profiled(text, "A"), [])

    def test_profile_bc_require_unique_unnumbered_title(self) -> None:
        missing = "## 1. 背景\n\n正文。\n"
        duplicated = "# 总标题\n\n# 第二个总标题\n\n## 1. 背景\n\n正文。\n"
        for profile in ("B", "C"):
            with self.subTest(profile=profile, case="missing"):
                self.assertIn("PROFILE_TITLE", self.profiled(missing, profile))
            with self.subTest(profile=profile, case="duplicated"):
                self.assertIn("PROFILE_TITLE", self.profiled(duplicated, profile))
        # 不应报：唯一无编号总标题 + 至少一个二级章节
        valid = "# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n\n## 2. 页面改动\n"
        for profile in ("B", "C"):
            with self.subTest(profile=profile, case="valid"):
                self.assertEqual(self.profiled(valid, profile), [])

    def test_profile_bc_require_level_two_section(self) -> None:
        text = "# 总标题\n\n正文只有一级标题。\n"
        for profile in ("B", "C"):
            with self.subTest(profile=profile):
                self.assertIn("PROFILE_SECTION", self.profiled(text, profile))
        # 不应报：A 档不要求总标题与二级章节
        self.assertEqual(self.profiled(text, "A"), [])

    def test_section_numbering_gap_dup_and_orphan(self) -> None:
        text = ("# 总标题\n\n## 1. 背景\n\n## 3. 跳号\n\n## 1. 重复\n\n"
                "### 2.1 孤儿子节\n")
        codes = self.profiled(text, "B")
        self.assertIn("NUMBERING_GAP", codes)
        self.assertIn("NUMBERING_DUP", codes)
        self.assertIn("NUMBERING_ORPHAN", codes)
        # 不应报：连续、不重复、父节齐全
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n\n### 1.2 规则\n\n## 2. 页面\n", "B"), [])

    def test_numbering_inside_code_blocks_is_ignored(self) -> None:
        text = ("# 总标题\n\n## 1. 背景\n\n```md\n## 5. 代码块里的编号\n\n### 5.9 代码块孤儿子节\n```\n\n"
                "正文引用 `## 7. 行内编号` 结束。\n")
        self.assertEqual(self.profiled(text, "B"), [])

    def test_profile_handles_single_line_document(self) -> None:
        self.assertEqual(self.profiled("只有一行的短文档。", "A"), [])
        codes = self.profiled("只有一行的短文档。", "B")
        self.assertIn("PROFILE_TITLE", codes)
        self.assertIn("PROFILE_SECTION", codes)

    def test_tbd_requires_authorized_question_id(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        without_id = base + "提示文案：待确认。\n"
        unauthorized = base + "提示文案：待确认（Q-002，用户已明确暂缓）。\n"
        authorized = base + "提示文案：待确认（Q-001，用户已明确暂缓）。\n"
        self.assertIn("TBD_NO_ID", self.profiled(without_id, "B", "Q-001"))
        self.assertIn("TBD_NOT_AUTHORIZED", self.profiled(unauthorized, "B", "Q-001"))
        self.assertEqual(self.profiled(authorized, "B", "Q-001"), [])
        # 不给白名单时任何编号都不算获准
        self.assertIn("TBD_NOT_AUTHORIZED", self.profiled(authorized, "B"))

    def test_without_profile_old_behavior_unchanged(self) -> None:
        text = ("## 1. 背景\n\n## 3. 跳号\n\n### 2.1 孤儿子节\n\n"
                "提示文案：待确认（Q-001）。\n")
        findings, _ = scan_prd.scan_file(self.write("legacy.md", text))
        self.assertEqual(findings, [])
        code, result = self.cli(self.dir / "legacy.md")
        self.assertEqual(code, 0)
        # 不给 --profile 时 JSON 不带这两个键（契约收窄：不再输出恒为空的 profile/deferred）
        self.assertNotIn("profile", result)
        self.assertNotIn("deferred", result)

    def test_cli_profile_json_carries_profile_and_deferred(self) -> None:
        file = self.write("t.md", "# 总标题\n\n## 2. 跳号\n\n提示文案：待确认。\n")
        code, result = self.cli("--profile", "B", "--deferred", "Q-001,Q-002", file)
        self.assertEqual(code, 1)
        self.assertEqual(result["profile"], "B")
        self.assertEqual(result["deferred"], ["Q-001", "Q-002"])
        self.assertEqual({item["code"] for item in result["files"][0]["findings"]},
                         {"NUMBERING_GAP", "TBD_NO_ID"})

    def test_cli_invalid_profile_and_deferred_are_configuration_errors(self) -> None:
        file = self.write("t.md", "# 总标题\n\n## 1. 背景\n")
        self.assertEqual(self.cli("--profile", "D", file)[0], 2)
        self.assertEqual(self.cli("--profile", "B", "--deferred", "Q-1", file)[0], 2)
        with self.assertRaises(ValueError):
            scan_prd.scan_file(file, profile="D")
        with self.assertRaises(ValueError):
            scan_prd.scan_profile("# 总标题\n", "D")

    # ---------- 格式强约束：待确认逐处绑定编号 ----------
    def test_tbd_id_must_be_bound_per_occurrence_not_borrowed(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        # 应报：第二处「待确认」不能借用同一行第一处的编号
        for row in ("文案待确认（Q-001），权限待确认。\n", "文案待确认（Q-001）；权限待确认。\n",
                    "文案待确认（Q-001）、权限待确认。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B", "Q-001"), ["TBD_NO_ID"])
        # 不应报：两处各自带编号
        self.assertEqual(self.profiled(base + "文案待确认（Q-001），权限待确认（Q-001）。\n", "B", "Q-001"), [])
        # 应报：同一个编号记号不能被两处共用（第一处绑定 Q-001，第二处报缺编号）
        self.assertEqual(self.profiled(base + "Q-001：文案待确认与权限待确认。\n", "B", "Q-001"), ["TBD_NO_ID"])

    def test_tbd_each_occurrence_is_judged_separately(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        # 一行两处都缺编号 → 两处各报一条
        self.assertEqual(self.profiled(base + "文案待确认，权限待确认。\n", "B"), ["TBD_NO_ID", "TBD_NO_ID"])
        # 一行两处编号都未获准 → 两处各报一条
        self.assertEqual(self.profiled(base + "文案待确认（Q-002），权限待确认（Q-003）。\n", "B", "Q-001"),
                         ["TBD_NOT_AUTHORIZED", "TBD_NOT_AUTHORIZED"])
        # 不应报：一处获准、一处带自己的获准编号
        self.assertEqual(self.profiled(base + "文案待确认（Q-001），权限待确认（Q-001）。\n", "B", "Q-001"), [])

    def test_tbd_id_rejects_longer_token(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        # 应报：Q-001x / Q-0011 / Q-001-2 / Q-001_a 都不是完整编号
        for row in ("提示文案待确认（Q-001x）。\n", "提示文案待确认（Q-0011）。\n",
                    "提示文案待确认（Q-001-2）。\n", "提示文案待确认（Q-001_a）。\n",
                    "Q-001x：提示文案待确认。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B", "Q-001"), ["TBD_NO_ID"])
        # 不应报：完整编号，括号类型与有无空格都允许
        for row in ("提示文案待确认（Q-001）。\n", "提示文案待确认 (Q-001)。\n",
                    "提示文案待确认【Q-001】。\n", "提示文案待确认 [Q-001]。\n",
                    "提示文案待确认 Q-001。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B", "Q-001"), [])

    def test_tbd_id_before_word_binds_only_within_clause(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        # 不应报：词前同一分句内紧邻的完整编号
        for row in ("Q-001：提示文案待确认。\n", "（Q-001）提示文案待确认。\n",
                    "Q-001 提示文案待确认。\n", "【Q-001】: 提示文案待确认。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B", "Q-001"), [])
        # 应报：跨分句不借号
        self.assertEqual(self.profiled(base + "Q-001：已解决，权限待确认。\n", "B", "Q-001"), ["TBD_NO_ID"])
        # 应报：编号前紧跟字母/数字/下划线/连字符，不算完整编号
        for row in ("XQ-001：提示文案待确认。\n", "9Q-001：提示文案待确认。\n",
                    "_Q-001：提示文案待确认。\n", "-Q-001：提示文案待确认。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B", "Q-001"), ["TBD_NO_ID"])
        # 应报：词后只允许空格和一个开括号，冒号不算
        self.assertEqual(self.profiled(base + "提示文案待确认：Q-001。\n", "B", "Q-001"), ["TBD_NO_ID"])
        # 应报：两个开括号也不算紧邻
        self.assertEqual(self.profiled(base + "提示文案待确认（（Q-001）。\n", "B", "Q-001"), ["TBD_NO_ID"])

    def test_tbd_negation_in_same_clause_is_not_reported(self) -> None:
        base = "# 总标题\n\n## 1. 背景\n\n"
        # 不应报：同一分句词前有否定词
        for row in ("无需等待确认。\n", "无待确认事项。\n", "本版本没有待确认项。\n",
                    "暂无待确认。\n", "不再保留待确认标记。\n", "本版无改动：无需等待确认。\n"):
            with self.subTest(row=row):
                self.assertEqual(self.profiled(base + row, "B"), [])
        # 应报：否定词在别的分句，不能抑制本处
        self.assertEqual(self.profiled(base + "无需等待确认，权限待确认。\n", "B"), ["TBD_NO_ID"])
        self.assertEqual(self.profiled(base + "本版无改动：权限待确认。\n", "B"), ["TBD_NO_ID"])
        # 应报：否定词在词后不算
        self.assertEqual(self.profiled(base + "权限待确认，无需处理。\n", "B"), ["TBD_NO_ID"])

    def test_tbd_id_token_binds_only_one_occurrence(self) -> None:
        """一个编号记号只能绑定一处「待确认」；A/B/C 三档同一批句子。"""
        for profile in ("A", "B", "C"):
            base = self.profile_base(profile)
            # 应报：同一个记号被两处共用 —— 第一处绑定 Q-001，第二处报缺编号
            for row in ("Q-001：文案待确认与权限待确认。\n", "待确认（Q-001）待确认。\n",
                        "文案待确认（Q-001）与权限待确认。\n"):
                with self.subTest(profile=profile, row=row):
                    self.assertEqual(self.profiled(base + row, profile, "Q-001"), ["TBD_NO_ID"])
            # 报的是第二处：第一处已绑定 Q-001，定位上下文落在第二处
            findings = self.profile_findings(base + "Q-001：文案待确认与权限待确认。\n", profile, "Q-001")
            self.assertEqual([f.code for f in findings], ["TBD_NO_ID"])
            self.assertIn("权限待确认", findings[0].message)
            # 不应报：同一行两处各自带编号
            with self.subTest(profile=profile, case="own_tokens"):
                self.assertEqual(self.profiled(base + "文案待确认（Q-001），权限待确认（Q-002）。\n",
                                               profile, "Q-001,Q-002"), [])
            # 不应报：两个记号同值也各绑一处（按记号实例占用，不按编号值）
            with self.subTest(profile=profile, case="same_value_two_tokens"):
                self.assertEqual(self.profiled(base + "文案待确认（Q-001），权限待确认（Q-001）。\n",
                                               profile, "Q-001"), [])
            # 不应报：一处获准、一处带自己的编号
            with self.subTest(profile=profile, case="one_authorized_one_own"):
                self.assertEqual(self.profiled(base + "Q-001：文案待确认，权限待确认（Q-002）。\n",
                                               profile, "Q-001,Q-002"), [])
            # 应报：共用记号之外的第二处带自己的编号，但该编号未获准
            with self.subTest(profile=profile, case="second_own_unauthorized"):
                self.assertEqual(self.profiled(base + "Q-001：文案待确认与权限待确认（Q-002）。\n",
                                               profile, "Q-001"), ["TBD_NOT_AUTHORIZED"])

    def test_tbd_negation_must_directly_modify_the_word(self) -> None:
        """只有直接否定才抑制；A/B/C 三档同一批句子。"""
        for profile in ("A", "B", "C"):
            base = self.profile_base(profile)
            # 应报：否定词并不直接修饰「待确认」，照常要求编号
            for row in ("无权限时反馈待确认。\n", "本版本无改动，权限待确认。\n", "无权限待确认。\n",
                        "无需，待确认。\n", "无需：待确认。\n", "无需一二三四五待确认。\n",
                        "无需等待确认，权限待确认。\n", "权限待确认，无需处理。\n"):
                with self.subTest(profile=profile, row=row, case="report"):
                    self.assertEqual(self.profiled(base + row, profile), ["TBD_NO_ID"])
            # 不应报：直接否定（0–4 个字填充、无标点；裸「无」必须紧邻）
            for row in ("无需等待确认。\n", "无待确认事项。\n", "没有待确认项。\n",
                        "本需求无待确认事项。\n", "暂无待确认。\n", "不再保留待确认标记。\n",
                        "不再有待确认。\n", "不需要再等待确认。\n", "无需一二三四待确认。\n"):
                with self.subTest(profile=profile, row=row, case="pass"):
                    self.assertEqual(self.profiled(base + row, profile), [])

    # ---------- 格式强约束：章节结构 ----------
    def test_profile_bc_reject_numbered_or_extra_level_one_title(self) -> None:
        numbered = "# 1. 总标题\n\n## 1. 背景\n\n正文。\n"
        extra_numbered = "# 总标题\n\n# 2. 第二个总标题\n\n## 1. 背景\n\n正文。\n"
        extra = "# 总标题\n\n# 第二个总标题\n\n## 1. 背景\n\n正文。\n"
        for profile in ("B", "C"):
            for case, text in (("numbered", numbered), ("extra_numbered", extra_numbered), ("extra", extra)):
                with self.subTest(profile=profile, case=case):
                    self.assertEqual(self.profiled(text, profile), ["PROFILE_TITLE"])
        # 不应报：唯一且不编号的一级标题
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n", "B"), [])
        # 不应报：版本号不是章节编号
        self.assertEqual(self.profiled("# 3.2.0 发布说明\n\n## 1. 背景\n", "B"), [])
        # A 档不要求总标题，但已有编号标题仍按层级规则检查
        self.assertEqual(self.profiled("# 1. 总标题\n\n## 1. 背景\n", "A"), ["NUMBERING_LEVEL"])

    def test_profile_bc_require_numbered_subsections(self) -> None:
        text = "# 总标题\n\n## 背景\n\n### 范围\n"
        for profile in ("A", "B", "C"):
            with self.subTest(profile=profile):
                self.assertEqual(self.profiled(text, profile), ["PROFILE_SECTION", "PROFILE_SECTION"])
        # 不应报：二级及以下都带编号
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n", "B"), [])

    def test_profile_a_requires_numbering_for_existing_sections(self) -> None:
        """A 档不要求总标题、不要求必须有章节；但只要出现二级及以下章节，每个都必须带编号。"""
        # 应报：出现二级及以下章节却没编号
        self.assertEqual(self.profiled("# 总标题\n\n## 背景\n\n### 范围\n", "A"),
                         ["PROFILE_SECTION", "PROFILE_SECTION"])
        self.assertEqual(self.profiled("## 1. 背景\n\n### 范围\n", "A"), ["PROFILE_SECTION"])
        # 不应报：A 档无章节（有序列表、单行、只有一级标题）
        self.assertEqual(self.profiled("1. 标签为空时展示提示区。\n2. 提示文案随币种变化。\n", "A"), [])
        self.assertEqual(self.profiled("只有一行的短文档。", "A"), [])
        self.assertEqual(self.profiled("# 总标题\n\n正文只有一级标题。\n", "A"), [])
        # 不应报：A 档有章节且全编号（有无总标题都通过）
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n", "A"), [])
        self.assertEqual(self.profiled("## 1. 背景\n\n### 1.1 范围\n", "A"), [])
        # 不应报：版本号样式不算缺编号
        self.assertEqual(self.profiled("# 总标题\n\n## 3.2.0 发布\n\n正文。\n", "A"), [])
        # A 档仍不要求总标题，也不要求必须有二级章节
        self.assertNotIn("PROFILE_TITLE", self.profiled("# 1. 总标题\n\n## 1. 背景\n", "A"))
        self.assertNotIn("PROFILE_SECTION", self.profiled("# 总标题\n\n正文只有一级标题。\n", "A"))
        # A 档编号连续性、重复、层级、父子检查照旧
        codes = self.profiled("# 总标题\n\n## 1. 背景\n\n## 3. 跳号\n\n## 1. 重复\n\n### 2.1 孤儿子节\n", "A")
        self.assertEqual(codes, ["NUMBERING_GAP", "NUMBERING_DUP", "NUMBERING_ORPHAN"])

    def test_numbering_level_must_match_heading_level(self) -> None:
        mismatch = "# 总标题\n\n## 1.1 背景\n\n### 1.1.1 范围\n"
        for profile in ("A", "B", "C"):
            with self.subTest(profile=profile):
                self.assertEqual(self.profiled(mismatch, profile), ["NUMBERING_LEVEL", "NUMBERING_LEVEL"])
        # 不应报：编号深度 = 标题层级 − 1
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n\n#### 1.1.1 细节\n", "B"), [])

    def test_version_number_heading_is_not_section_number(self) -> None:
        text = "# 总标题\n\n## 3.2.0 发布\n\n正文。\n"
        for profile in ("B", "C"):
            with self.subTest(profile=profile):
                self.assertEqual(self.profiled(text, profile), [])
        # 版本号标题不参与连续性，也不算缺编号
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n## 2.0.0 发布\n\n## 2. 页面\n", "B"), [])
        # 应报：深度不足 3 的 0 结尾仍是章节编号，层级不符要报
        self.assertEqual(self.profiled("# 总标题\n\n## 1.0 背景\n", "B"), ["NUMBERING_LEVEL"])

    def test_numbering_orphan_requires_preceding_matching_parent(self) -> None:
        before_parent = "# 总标题\n\n### 1.1 范围\n\n## 1. 背景\n"
        wrong_parent = "# 总标题\n\n## 1. 背景\n\n## 2. 页面\n\n### 1.1 范围\n"
        for text in (before_parent, wrong_parent):
            for profile in ("A", "B", "C"):
                with self.subTest(text=text, profile=profile):
                    codes = self.profiled(text, profile)
                    self.assertIn("NUMBERING_ORPHAN", codes)
                    # 孤儿不重复计入连续性
                    self.assertNotIn("NUMBERING_GAP", codes)
        # 不应报：父节在前且就是当前上级标题
        self.assertEqual(self.profiled(
            "# 总标题\n\n## 1. 背景\n\n### 1.1 范围\n\n### 1.2 规则\n\n## 2. 页面\n\n### 2.1 布局\n", "B"), [])
        # 重复不重复计入连续性
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n## 1. 重复\n\n## 2. 页面\n", "B"),
                         ["NUMBERING_DUP"])

    def test_inline_code_after_number_is_still_numbered(self) -> None:
        text = "# 总标题\n\n## 1. `getUserInfo`\n\n### 1.1 `detail`\n"
        for profile in ("B", "C"):
            with self.subTest(profile=profile):
                self.assertEqual(self.profiled(text, profile), [])
        # 应报：没有编号的二级标题仍要报，哪怕标题里有行内代码
        self.assertEqual(self.profiled("# 总标题\n\n## 背景 `getUserInfo`\n", "B"), ["PROFILE_SECTION"])
        # 不应报：围栏代码块里的编号标题仍被屏蔽
        self.assertEqual(self.profiled("# 总标题\n\n## 1. 背景\n\n```\n## 5. `code`\n```\n", "B"), [])

    # ---------- CLI：--deferred / JSON 兼容 ----------
    def test_cli_deferred_without_profile_is_configuration_error(self) -> None:
        file = self.write("t.md", "# 总标题\n\n## 1. 背景\n\n提示文案：待确认（Q-001）。\n")
        code, result = self.cli("--deferred", "Q-001", file)
        self.assertEqual(code, 2)
        self.assertIn("--profile", result["configuration_error"])
        # 不应报：与 --profile 同用时正常参与校验
        code, result = self.cli("--profile", "B", "--deferred", "Q-001", file)
        self.assertEqual(code, 0)
        self.assertEqual(result["profile"], "B")
        self.assertEqual(result["deferred"], ["Q-001"])

    def test_cli_json_omits_profile_keys_without_profile(self) -> None:
        file = self.write("t.md", "# 总标题\n\n## 1. 背景\n")
        code, result = self.cli(file)
        self.assertEqual(code, 0)
        self.assertNotIn("profile", result)
        self.assertNotIn("deferred", result)
        # 给了 --profile 才输出
        code, result = self.cli("--profile", "A", file)
        self.assertEqual(code, 0)
        self.assertEqual(result["profile"], "A")
        self.assertEqual(result["deferred"], [])

    def test_cli_profile_combines_with_strict_and_ack(self) -> None:
        file = self.write("t.md", "# 总标题\n\n## 1. 背景\n\n本期不做批量操作。\n")
        self.assertEqual(self.cli("--profile", "B", file)[0], 0)
        self.assertEqual(self.cli("--profile", "B", "--strict", file)[0], 1)
        code, result = self.cli("--profile", "B", "--strict", "--ack", self.ack_for(file), file)
        self.assertEqual(code, 0)
        self.assertEqual(result["profile"], "B")
        self.assertEqual(result["pending_review"], 0)
        # profile 的 error 不能被 ack 消除
        broken = self.write("broken.md", "# 总标题\n\n## 背景\n\n本期不做批量操作。\n")
        code, result = self.cli("--profile", "B", "--strict", "--ack", self.ack_for(broken), broken)
        self.assertEqual(code, 1)
        self.assertEqual({item["code"] for item in result["files"][0]["findings"]}, {"PROFILE_SECTION", "SCOPE_WORD"})
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["pending_review"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
