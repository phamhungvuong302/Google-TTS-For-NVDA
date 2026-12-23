"""Tests for pure helper functions in build_i18n.py.

Covers PO file parsing, MO compilation, language code normalization,
string formatting utilities, and manifest value extraction.
"""

from __future__ import annotations

import gettext
import html
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import build_i18n
from tests.test_support import (
    interactive_options_for,
    patched_i18n_cli,
    temporary_doc_tree,
    temporary_manifest_file,
    temporary_po_file,
)


def _html_to_markdown(html_input: str) -> str:
    conv = build_i18n._DocHtmlToMarkdown()
    conv.feed(html_input)
    conv.close()
    return conv.get_markdown()


# ---------------------------------------------------------------------------
# _parse_po
# ---------------------------------------------------------------------------


class ParsePoTests(unittest.TestCase):
    """Verify PO file parsing handles standard and edge-case files."""

    def test_simple_po(self) -> None:
        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "Привіт"\n') as po_path:
            catalog = build_i18n._parse_po(po_path)
            self.assertIn("Hello", catalog)
            self.assertEqual("Привіт", catalog["Hello"])

    def test_multiline_msgstr(self) -> None:
        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgid "Multi"\nmsgstr ""\n"line1\\n"\n"line2"\n') as po_path:
            catalog = build_i18n._parse_po(po_path)
            self.assertEqual("line1\nline2", catalog["Multi"])

    def test_empty_msgstr_not_included(self) -> None:
        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgid "Untranslated"\nmsgstr ""\n') as po_path:
            catalog = build_i18n._parse_po(po_path)
            self.assertNotIn("Untranslated", catalog)

    def test_include_untranslated(self) -> None:
        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgid "Untranslated"\nmsgstr ""\n') as po_path:
            catalog = build_i18n._parse_po(po_path, include_untranslated=True)
            self.assertIn("Untranslated", catalog)

    def test_msgctxt_is_skipped(self) -> None:
        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgctxt "ctx"\nmsgid "Key"\nmsgstr "Val"\n') as po_path:
            catalog = build_i18n._parse_po(po_path)
            self.assertEqual("Val", catalog["Key"])


# ---------------------------------------------------------------------------
# _format_set
# ---------------------------------------------------------------------------


class FormatSetTests(unittest.TestCase):
    """Verify _format_set extracts placeholders from format strings."""

    def test_python_brace_placeholders(self) -> None:
        result = build_i18n._format_set("Hello {name}, you have {count} items")
        self.assertEqual({"{name}", "{count}"}, result)

    def test_no_placeholders(self) -> None:
        result = build_i18n._format_set("No placeholders here")
        self.assertEqual(set(), result)

    def test_empty_string(self) -> None:
        result = build_i18n._format_set("")
        self.assertEqual(set(), result)

    def test_repeated_placeholder(self) -> None:
        result = build_i18n._format_set("{x} and {x}")
        self.assertEqual({"{x}"}, result)


# ---------------------------------------------------------------------------
# _normalize_language_code
# ---------------------------------------------------------------------------


class NormalizeLanguageCodeTests(unittest.TestCase):
    """Verify _normalize_language_code normalizes language codes."""

    def test_simple_code(self) -> None:
        self.assertEqual("en", build_i18n._normalize_language_code("en"))

    def test_locale_with_dash(self) -> None:
        self.assertEqual("en_US", build_i18n._normalize_language_code("en-us"))

    def test_locale_with_underscore(self) -> None:
        self.assertEqual("en_US", build_i18n._normalize_language_code("en_US"))

    def test_whitespace_trimmed(self) -> None:
        self.assertEqual("fr_FR", build_i18n._normalize_language_code("  fr-fr  "))

    def test_empty_string(self) -> None:
        self.assertEqual("", build_i18n._normalize_language_code(""))


# ---------------------------------------------------------------------------
# _po_escape and _po_quoted_lines
# ---------------------------------------------------------------------------


class PoEscapeTests(unittest.TestCase):
    """Verify PO string escaping and quoting."""

    def test_backslash_escaped(self) -> None:
        result = build_i18n._po_escape("path\\to")
        self.assertEqual("path\\\\to", result)

    def test_quote_escaped(self) -> None:
        result = build_i18n._po_escape('say "hello"')
        self.assertEqual('say \\"hello\\"', result)

    def test_newline_escaped(self) -> None:
        result = build_i18n._po_escape("line1\nline2")
        self.assertEqual("line1\\nline2", result)

    def test_tab_escaped(self) -> None:
        result = build_i18n._po_escape("col1\tcol2")
        self.assertEqual("col1\\tcol2", result)

    def test_quoted_lines_single_line(self) -> None:
        result = build_i18n._po_quoted_lines("hello")
        self.assertEqual(['"hello"'], result)

    def test_quoted_lines_empty(self) -> None:
        result = build_i18n._po_quoted_lines("")
        self.assertEqual(['""'], result)

    def test_po_escape_control_characters_and_unicode_line_separators(self) -> None:
        escaped = build_i18n._po_escape("a\x07b\x08c\x0cd\x0be")
        self.assertEqual(r"a\ab\bc\fd\ve", escaped)

        msg = "Line1\u2028Line2\u2029End"
        quoted = "\n".join(build_i18n._po_quoted_lines(msg))
        with temporary_po_file(f'msgid ""\nmsgstr ""\n\nmsgid {quoted}\nmsgstr "Val"\n', "u2028.po") as po_path:
            catalog = build_i18n._parse_po(po_path)
            self.assertEqual("Val", catalog[msg])

    def test_po_parser_strict_validation_fuzzy_reset_and_header_comments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            po_path = Path(td) / "strict.po"
            po_path.write_text(
                "# File comment\n"
                "#, fuzzy\n"
                'msgid ""\n'
                'msgstr "Language: vi\\n"\n\n'
                '#~ msgid "Old"\n'
                '#~ msgstr "Cũ"\n\n'
                'msgid"Compact"\n'
                'msgstr "Gọn"\n',
                encoding="utf-8",
            )
            catalog = build_i18n._parse_po(po_path, include_fuzzy=True)
            self.assertIn("", catalog)
            self.assertEqual("Gọn", catalog["Compact"])
            self.assertEqual(set(), build_i18n._po_fuzzy_msgids(po_path))
            self.assertEqual(["# File comment"], build_i18n._extract_po_header_comments(po_path))

            no_hdr = Path(td) / "no_header.po"
            no_hdr.write_text('# First entry comment\nmsgid "First"\nmsgstr "Đầu"\n', encoding="utf-8")
            self.assertEqual([], build_i18n._extract_po_header_comments(no_hdr))

            bad_po = Path(td) / "bad.po"
            bad_po.write_text('msgid ""\nmsgstr ""\n\nunknown_directive "x"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                build_i18n._iter_po_entries(bad_po)

            bad_str_po = Path(td) / "bad_str.po"
            bad_str_po.write_text('msgid ""\nmsgstr ""\n\nmsgid """triple"""\nmsgstr "x"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                build_i18n._iter_po_entries(bad_str_po)


# ---------------------------------------------------------------------------
# _purge_obsolete_po_entries
# ---------------------------------------------------------------------------


class PurgeObsoleteTests(unittest.TestCase):
    """Verify _purge_obsolete_po_entries removes obsolete blocks."""

    def test_removes_obsolete_entries(self) -> None:
        text = (
            '# Header\n\nmsgid ""\nmsgstr "Language: uk\\n"\n\n'
            "#: current.py:1\n"
            'msgid "Current"\nmsgstr "Поточний"\n\n'
            '#, python-brace-format\n#~ msgid "Old {name}"\n#~ msgstr "Старий {name}"\n\n'
            '#~\tmsgid "OldTab"\n#~\tmsgstr "Cũ"\n\n'
            '#~   msgid "OldSpace"\n#~   msgstr "Cũ 2"\n'
        )
        updated, removed = build_i18n._purge_obsolete_po_entries(text)
        self.assertEqual(3, removed)
        self.assertIn('msgid "Current"', updated)
        self.assertNotIn("Old {name}", updated)
        self.assertNotIn("OldTab", updated)
        self.assertNotIn("OldSpace", updated)

    def test_no_obsolete(self) -> None:
        text = 'msgid ""\nmsgstr ""\n\nmsgid "Key"\nmsgstr "Val"\n'
        updated, removed = build_i18n._purge_obsolete_po_entries(text)
        self.assertEqual(0, removed)
        self.assertIn('msgid "Key"', updated)

    def test_purge_obsolete_preserves_unicode_line_separator_entries(self) -> None:
        text = (
            'msgid ""\nmsgstr ""\n\nmsgid "Line\u2028Break"\nmsgstr "Val\u2028Out"\n\n#~ msgid "Old"\n#~ msgstr "Cũ"\n'
        )
        updated, removed = build_i18n._purge_obsolete_po_entries(text)
        self.assertEqual(1, removed)
        self.assertIn("Line\u2028Break", updated)


# ---------------------------------------------------------------------------
# _manifest_values
# ---------------------------------------------------------------------------


class ManifestValuesTests(unittest.TestCase):
    """Verify _manifest_values reads triple-quoted fields."""

    def test_reads_summary_and_description(self) -> None:
        values = build_i18n._manifest_values()
        self.assertIn("summary", values)
        self.assertIn("description", values)
        self.assertTrue(values["summary"])
        self.assertTrue(values["description"])

    def test_manifest_values_handles_single_triple_quotes_and_literal_backslashes(self) -> None:
        with temporary_manifest_file(
            build_i18n,
            "summary = 'Google \"TTS\" Line\\Path'\n"
            "description = '''Multi \"\"\"quoted\"\"\" block'''\n"
            "changelog = \n"
            'other = """Not changelog"""\n',
        ):
            values = build_i18n._manifest_values()
        self.assertEqual('Google "TTS" Line\\Path', values["summary"])
        self.assertEqual('Multi """quoted""" block', values["description"])
        self.assertNotIn("changelog", values)


# ---------------------------------------------------------------------------
# _message_preview
# ---------------------------------------------------------------------------


class MessagePreviewTests(unittest.TestCase):
    """Verify _message_preview truncates long messages."""

    def test_short_message(self) -> None:
        result = build_i18n._message_preview("Hello")
        self.assertEqual("Hello", result)

    def test_long_message_truncated(self) -> None:
        result = build_i18n._message_preview("A" * 200, limit=50)
        self.assertEqual(50, len(result))
        self.assertTrue(result.endswith("..."))

    def test_newline_replaced(self) -> None:
        result = build_i18n._message_preview("line1\nline2")
        self.assertIn("\\n", result)
        self.assertNotIn("\n", result)


# ---------------------------------------------------------------------------
# _get_interpolations and _check_format_interpolations
# ---------------------------------------------------------------------------


class FormatInterpolationTests(unittest.TestCase):
    """Verify format string and interpolation validation."""

    def test_unnamed_percent_matching(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Found %d items in %s.",
            "Найдено %d элементов в %s.",
        )
        self.assertEqual([], alerts)

    def test_unnamed_percent_count_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Found %d items in %s.",
            "Найдено %d элементов.",
        )
        self.assertTrue(any("unnamed percent interpolations differ" in a for a in alerts))

    def test_unnamed_percent_type_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Count: %d",
            "Count: %s",
        )
        self.assertTrue(any("unnamed percent interpolations differ" in a for a in alerts))

    def test_unnamed_percent_escaped_percent(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Completed 100%% of %d tasks.",
            "100%% von %d Aufgaben abgeschlossen.",
        )
        self.assertEqual([], alerts)

    def test_named_percent_matching_any_order(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "%(name)s has %(count)d items",
            "%(count)d items for %(name)s",
        )
        self.assertEqual([], alerts)

    def test_named_percent_key_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Hello %(name)s",
            "Bonjour %(nom)s",
        )
        self.assertTrue(any("missing named percent interpolation" in a for a in alerts))
        self.assertTrue(any("extra named percent interpolation" in a for a in alerts))

    def test_named_percent_type_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Items: %(count)d",
            "Items: %(count)s",
        )
        self.assertTrue(any("missing named percent interpolation" in a for a in alerts))
        self.assertTrue(any("extra named percent interpolation" in a for a in alerts))

    def test_brace_format_matching(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Hello {name}, score {score}",
            "Hola {name}, puntuación {score}",
        )
        self.assertEqual([], alerts)

    def test_brace_format_key_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Hello {name}",
            "Hola {nombre}",
        )
        self.assertTrue(any("missing brace format interpolation" in a for a in alerts))
        self.assertTrue(any("extra brace format interpolation" in a for a in alerts))

    def test_mixed_interpolation_alert(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Hello {name}",
            "Bonjour %s",
        )
        self.assertTrue(len(alerts) >= 2)

    def test_unnumbered_brace_format_count_mismatch(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Value is {} and {}",
            "Значение равно {}",
        )
        self.assertTrue(any("unnumbered brace format count mismatch" in a for a in alerts))

    def test_unexpected_unnumbered_brace_format(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Hello {name}",
            "こんにちは {name} {}",
        )
        self.assertTrue(any("unexpected presence of unnumbered brace format" in a for a in alerts))

    def test_unnumbered_brace_format_matching(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "{} + {} = {}",
            "{} 加 {} 等于 {}",
        )
        self.assertEqual([], alerts)

    def test_formatted_unnumbered_brace_matching(self) -> None:
        alerts = build_i18n._check_format_interpolations(
            "Code {:04d}",
            "Mã {:04d}",
        )
        self.assertEqual([], alerts)


# ---------------------------------------------------------------------------
# Fuzzy PO entries handling
# ---------------------------------------------------------------------------


class FuzzyPoTests(unittest.TestCase):
    """Verify handling of fuzzy (#, fuzzy) translation entries."""

    def test_fuzzy_excluded_when_flag_false(self) -> None:
        content = (
            'msgid ""\nmsgstr ""\n\nmsgid "Accepted"\nmsgstr "Прийнято"\n\n#, fuzzy\nmsgid "Draft"\nmsgstr "Чернетка"\n'
        )
        with temporary_po_file(content) as po_path:
            catalog = build_i18n._parse_po(po_path, include_fuzzy=False)
            self.assertIn("Accepted", catalog)
            self.assertNotIn("Draft", catalog)

    def test_fuzzy_included_when_flag_true(self) -> None:
        content = 'msgid ""\nmsgstr ""\n\n#, fuzzy\nmsgid "Draft"\nmsgstr "Чернетка"\n'
        with temporary_po_file(content) as po_path:
            catalog = build_i18n._parse_po(po_path, include_fuzzy=True)
            self.assertIn("Draft", catalog)
            self.assertEqual("Чернетка", catalog["Draft"])

    def test_po_fuzzy_msgids(self) -> None:
        content = (
            'msgid ""\nmsgstr ""\n\n'
            'msgid "Normal"\nmsgstr "Звичайний"\n\n'
            '#, fuzzy, python-format\nmsgid "Fuzzy %s"\nmsgstr "Нечіткий %s"\n'
        )
        with temporary_po_file(content) as po_path:
            fuzzy_ids = build_i18n._po_fuzzy_msgids(po_path)
            self.assertEqual({"Fuzzy %s"}, fuzzy_ids)


# ---------------------------------------------------------------------------
# RTL and documentation compilation
# ---------------------------------------------------------------------------


class DocumentationAndRtlTests(unittest.TestCase):
    """Verify RTL language detection and PO-to-HTML documentation compilation."""

    def test_is_rtl_language(self) -> None:
        for code in (
            "ar",
            "fa",
            "he",
            "ur",
            "ar_SA",
            "ar-SA",
            "  fa-IR  ",
            "fa_IR",
            "he_IL",
            "he-IL",
            "ckb",
            "ckb-IQ",
            "ps",
            "sd",
            "sd_PK",
            "ug",
            "yi",
        ):
            self.assertTrue(build_i18n._is_rtl_language(code), f"Expected RTL for {code}")
        for code in ("en", "vi", "fr", "de", "ru", "uk", "zh_CN", "zh_TW", "ja"):
            self.assertFalse(build_i18n._is_rtl_language(code), f"Expected LTR for {code}")

    def test_check_doc_language_rtl_check_only_vs_build(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<p>Hello</p>",
            lang="ar",
            po_text='msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "مرحبا"\n',
            html_text="<html><head><title>Old</title></head><body><p>Old</p></body></html>",
        ):
            # When check_only=True, reports error about stale HTML
            errors_check = build_i18n._check_doc_language("ar", check_only=True)
            self.assertTrue(any('missing dir="rtl"' in e for e in errors_check))

            # When check_only=False (build mode), stale HTML is ignored because po_file exists and will overwrite it
            errors_build = build_i18n._check_doc_language("ar", check_only=False)
            self.assertFalse(any('missing dir="rtl"' in e for e in errors_build))

    def test_build_doc_from_po_handles_malformed_po_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            en_html = root / "doc" / "en" / "readme.html"
            en_html.parent.mkdir(parents=True)
            en_html.write_text("<p>Hello</p>", encoding="utf-8")
            bad_po = root / "bad.po"
            bad_po.write_text('msgid "unterminated\n', encoding="utf-8")
            out_html = root / "out.html"
            with (
                mock.patch.object(build_i18n, "DOC_EN_PATH", en_html),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                success, msg = build_i18n._build_doc_from_po("vi", bad_po, out_html)
                self.assertFalse(success)
                self.assertIn("could not parse", msg)

    def test_build_doc_for_language_creates_html_with_rtl(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html='<!DOCTYPE html><html lang="en"><head><title>Guide</title></head><body><p>Content</p></body></html>',
            lang="ar",
            po_text=(
                'msgid ""\nmsgstr ""\n\nmsgid "Guide"\nmsgstr "دليل المستخدم"\n\n'
                'msgid "Content"\nmsgstr "محتوى التجربة."\n'
            ),
        ) as env:
            success, msg = build_i18n._build_doc_for_language("ar")
            self.assertTrue(success)
            self.assertIn("Generated", msg)
            self.assertTrue(env.html_file.is_file())
            content = env.html_file.read_text(encoding="utf-8")
            self.assertIn('dir="rtl"', content)
            self.assertIn('lang="ar"', content)
            self.assertIn("<title>دليل المستخدم</title>", content)

    def test_build_doc_for_language_cleans_stale_mo_files(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html='<!DOCTYPE html><html lang="en"><head><title>Title</title></head><body><p>Text</p></body></html>',
            lang="vi",
            po_text='msgid ""\nmsgstr ""\n\nmsgid "Title"\nmsgstr "Tiêu đề"\n',
        ) as env:
            stray_mo = env.lang_dir / "readme.mo"
            stray_mo.write_bytes(b"\xde\x12\x04\x95")
            success, _ = build_i18n._build_doc_for_language("vi")
            self.assertTrue(success)
            self.assertFalse(stray_mo.exists())

    def test_doc_html_extractor_and_rebuilder_roundtrip(self) -> None:
        sample_html = (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '\t<meta charset="UTF-8">\n'
            "\t<title>Add-on Title</title>\n"
            "</head>\n"
            "<body>\n"
            "\t<h1>Main Heading</h1>\n"
            '\t<p>Welcome to <strong>Google TTS</strong>. Visit <a href="https://example.com">link</a>.</p>\n'
            "\t<ul>\n"
            "\t\t<li>Parent item\n"
            "\t\t\t<ul>\n"
            "\t\t\t\t<li>Nested sub-item</li>\n"
            "\t\t\t</ul>\n"
            "\t\t</li>\n"
            "\t</ul>\n"
            "</body>\n"
            "</html>\n"
        )
        extractor = build_i18n._DocHtmlExtractor()
        extractor.feed(sample_html)
        segments = [seg for _, seg in extractor.segments]
        self.assertIn("Add-on Title", segments)
        self.assertIn("Main Heading", segments)
        self.assertIn('Welcome to <strong>Google TTS</strong>. Visit <a href="https://example.com">link</a>.', segments)
        self.assertIn("Parent item", segments)
        self.assertIn("Nested sub-item", segments)

        catalog = {
            "Add-on Title": "Título del complemento",
            "Main Heading": "Encabezado principal",
            'Welcome to <strong>Google TTS</strong>. Visit <a href="https://example.com">link</a>.': (
                'Bienvenido a <strong>Google TTS</strong>. Visita <a href="https://example.com">el enlace</a>.'
            ),
            "Parent item": "Elemento principal",
            "Nested sub-item": "Subelemento anidado",
        }
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="es", is_rtl=False)
        rebuilder.feed(sample_html)
        rebuilt = "".join(rebuilder.output)

        self.assertIn('<html lang="es">', rebuilt)
        self.assertIn("<title>Título del complemento</title>", rebuilt)
        self.assertIn("<h1>Encabezado principal</h1>", rebuilt)
        self.assertIn("Bienvenido a", rebuilt)
        self.assertIn("Elemento principal", rebuilt)
        self.assertIn("Subelemento anidado", rebuilt)

    def test_doc_html_rebuilder_applies_rtl_direction(self) -> None:
        sample_html = '<!DOCTYPE html><html lang="en"><head><title>Title</title></head><body><p>Text</p></body></html>'
        catalog = {"Title": "عنوان", "Text": "نص"}
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="ar", is_rtl=True)
        rebuilder.feed(sample_html)
        rebuilt = "".join(rebuilder.output)
        self.assertIn('lang="ar"', rebuilt)
        self.assertIn('dir="rtl"', rebuilt)
        self.assertIn("عنوان", rebuilt)

    def test_write_doc_pot_generates_valid_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_en = root / "doc" / "en" / "readme.html"
            doc_en.parent.mkdir(parents=True)
            doc_en.write_text(
                '<!DOCTYPE html><html lang="en"><head><title>Guide</title></head>'
                "<body><h1>Header</h1><p>Doc content.</p></body></html>",
                encoding="utf-8",
            )
            pot_file = root / "doc" / "readme.pot"
            with (
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en),
                mock.patch.object(build_i18n, "DOC_POT_PATH", pot_file),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                result_path = build_i18n._write_doc_pot(pot_file)
                self.assertTrue(result_path.is_file())
                content = result_path.read_text(encoding="utf-8")
                self.assertIn('msgid "Guide"', content)
                self.assertIn('msgid "Header"', content)
                self.assertIn('msgid "Doc content."', content)

    def test_build_doc_from_po_compiles_html(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_en = root / "doc" / "en" / "readme.html"
            doc_en.parent.mkdir(parents=True)
            doc_en.write_text(
                '<!DOCTYPE html><html lang="en"><head><title>Hello</title></head><body><p>Content</p></body></html>',
                encoding="utf-8",
            )
            po_file = root / "doc" / "zh_CN" / "readme.po"
            po_file.parent.mkdir(parents=True)
            po_file.write_text(
                'msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "你好"\n\nmsgid "Content"\nmsgstr "内容"\n',
                encoding="utf-8",
            )
            out_html = root / "doc" / "zh_CN" / "readme.html"
            with (
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                success, msg = build_i18n._build_doc_from_po("zh_CN", po_file, out_html)
                self.assertTrue(success)
                self.assertTrue(out_html.is_file())
                self.assertTrue(po_file.exists())
                content = out_html.read_text(encoding="utf-8")
                self.assertIn("<title>你好</title>", content)
                self.assertIn("<p>内容</p>", content)
                self.assertIn('lang="zh-CN"', content)

    def test_update_doc_po_from_template_prepopulates_from_existing_html(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_en = root / "doc" / "en" / "readme.html"
            doc_en.parent.mkdir(parents=True)
            doc_en.write_text(
                '<!DOCTYPE html><html lang="en"><head><title>Greeting</title></head>'
                "<body><p>Sentence one.</p></body></html>",
                encoding="utf-8",
            )
            doc_pot = root / "doc" / "readme.pot"
            doc_vi_html = root / "doc" / "vi" / "readme.html"
            doc_vi_html.parent.mkdir(parents=True)
            doc_vi_html.write_text(
                '<!DOCTYPE html><html lang="vi"><head><title>Chào hỏi</title></head>'
                "<body><p>Câu một.</p></body></html>",
                encoding="utf-8",
            )
            with (
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en),
                mock.patch.object(build_i18n, "DOC_POT_PATH", doc_pot),
                mock.patch.object(build_i18n, "DOC_DIR", root / "doc"),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                build_i18n._write_doc_pot(doc_pot)
                preserved, added, removed = build_i18n._update_doc_po_from_template("vi", msgmerge_path=None)
                po_path = root / "doc" / "vi" / "readme.po"
                self.assertTrue(po_path.is_file())
                catalog = build_i18n._parse_po(po_path)
                self.assertEqual("Chào hỏi", catalog.get("Greeting"))
                self.assertEqual("Câu một.", catalog.get("Sentence one."))
                self.assertEqual(2, preserved)
                self.assertEqual(0, added)
                self.assertEqual(0, removed)


# ---------------------------------------------------------------------------
# _check_html_tag_interpolations
# ---------------------------------------------------------------------------


class CheckHtmlTagInterpolationsTests(unittest.TestCase):
    """Verify HTML inline tag validation for doc translations."""

    def test_matching_tags_pass(self) -> None:
        msgid = 'Press <kbd>Ctrl+S</kbd> to <a href="https://example.com">save</a>.'
        msgstr = 'Appuyez sur <kbd>Ctrl+S</kbd> pour <a href="https://example.com">enregistrer</a>.'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertEqual([], errors)

    def test_unbalanced_tag_detected(self) -> None:
        msgid = "<strong>Title</strong>"
        msgstr = "<strong>Заголовок"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unbalanced <strong>" in e for e in errors))

    def test_missing_tag_detected(self) -> None:
        msgid = "Press <kbd>NVDA+Ctrl+S</kbd>"
        msgstr = "Drücken Sie NVDA+Ctrl+S"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("missing HTML tag: ['kbd']" in e for e in errors))

    def test_tag_count_mismatch_detected(self) -> None:
        msgid = "Use <code>foo</code> and <code>bar</code>"
        msgstr = "Usa <code>foo</code> y bar"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("<code> tag count mismatch" in e for e in errors))

    def test_href_mismatch_detected(self) -> None:
        msgid = '<a href="https://example.com/a">link</a>'
        msgstr = '<a href="https://example.com/b">リンク</a>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("<a> href mismatch" in e for e in errors))

    def test_empty_msgstr_returns_no_errors(self) -> None:
        msgid = "<strong>Text</strong>"
        self.assertEqual([], build_i18n._check_html_tag_interpolations(msgid, ""))

    def test_disallowed_dangerous_tag_detected(self) -> None:
        msgid = "Run the application"
        msgstr = "Запустить приложение <script>alert(1)</script>"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("disallowed HTML tag: <script>" in e for e in errors))

    def test_disallowed_inline_event_handler_detected(self) -> None:
        msgid = "Click <b>here</b>"
        msgstr = 'Haz clic <b onclick="evil()">aquí</b>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("disallowed inline event handler in HTML tag" in e for e in errors))

    def test_mismatched_nesting_order_detected(self) -> None:
        msgid = "<kbd><code>Ctrl+C</code></kbd>"
        msgstr = "<kbd><code>Ctrl+C</kbd></code>"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("mismatched closing tag: expected </code>, got </kbd>" in e for e in errors))

    def test_closing_tag_without_opening_tag_detected(self) -> None:
        msgid = "Plain text"
        msgstr = "Einfacher Text</kbd>"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("closing </kbd> tag without matching opening tag" in e for e in errors))

    def test_unexpected_closing_for_void_element_detected(self) -> None:
        msgid = "Line 1<br>Line 2"
        msgstr = "Ligne 1</br>Ligne 2"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unexpected closing tag for void element </br>" in e for e in errors))

    def test_unexpected_extra_tag_detected(self) -> None:
        msgid = "Plain message without tags"
        msgstr = "普通消息<b>加粗</b>"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unexpected HTML tag: ['b']" in e for e in errors))

    def test_unsafe_href_scheme_detected(self) -> None:
        msgid = '<a href="javascript:alert(1)">Click</a>'
        msgstr = '<a href="javascript:alert(1)">Натисніть</a>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unsafe <a> href scheme" in e for e in errors))

    def test_closing_tag_with_whitespace_passes(self) -> None:
        msgid = "<code>sample</code>"
        msgstr = "<code>exemple</code >"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertEqual([], errors)

    def test_void_tags_with_slash_pass(self) -> None:
        msgid = "Line 1<br>Line 2"
        msgstr = "Zeile 1<br/>Zeile 2"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertEqual([], errors)

    def test_format_html_attrs(self) -> None:
        attrs = [("href", "https://example.com?a=1&b=2"), ("title", 'say "hello"'), ("disabled", None)]
        formatted = build_i18n._format_html_attrs(attrs)
        self.assertEqual(' href="https://example.com?a=1&amp;b=2" title="say &quot;hello&quot;" disabled', formatted)

    def test_unsafe_href_with_html_entity_detected(self) -> None:
        msgid = '<a href="https://example.com">Click</a>'
        msgstr = '<a href="jav&#x61;script:alert(1)">Klicken</a>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unsafe <a> href scheme" in e for e in errors))

        msgstr2 = '<a href="javascript&colon;alert(1)">Klicken</a>'
        errors2 = build_i18n._check_html_tag_interpolations(msgid, msgstr2)
        self.assertTrue(any("unsafe <a> href scheme" in e for e in errors2))

    def test_href_with_spaces_and_unquoted(self) -> None:
        msgid = '<a href="https://example.com">Click</a>'
        msgstr1 = '<a href = "https://example.com">Pulsa</a>'
        self.assertEqual([], build_i18n._check_html_tag_interpolations(msgid, msgstr1))

        msgstr2 = "<a href=https://example.com>Pulsa</a>"
        self.assertEqual([], build_i18n._check_html_tag_interpolations(msgid, msgstr2))

    def test_unbalanced_comments_detected(self) -> None:
        msgid = "Plain text"
        for malformed in (
            "Текст <!-- незакрытый комментарий",
            "Текст <!-->",
            "Текст <!--->",
            "Текст <!-- bad --!>",
            "Текст --> лишнее закрытие",
        ):
            with self.subTest(malformed=malformed):
                errors = build_i18n._check_html_tag_interpolations(msgid, malformed)
                self.assertTrue(any("unbalanced HTML comment" in e for e in errors), errors)

        # Escaped comment delimiters must not trigger false positives.
        self.assertEqual([], build_i18n._check_html_tag_interpolations(msgid, "&lt;!-- escaped --&gt;"))

        # Simulate Python 3.11/3.12 HTMLParser.goahead(end=1) splitting unclosed '<!--' across handle_data calls.
        split_scanner = build_i18n._HtmlTagScanner("Текст <!-- незакрытый комментарий")
        split_scanner.handle_data("Текст ")
        split_scanner.handle_data("<")
        split_scanner.handle_data("!-- незакрытый комментарий")
        split_scanner.close()
        self.assertEqual(1, split_scanner.malformed_comments)
        self.assertEqual(0, split_scanner.valid_comments)

        escaped_scanner = build_i18n._HtmlTagScanner("&lt;!-- not a comment")
        escaped_scanner.handle_entityref("lt")
        escaped_scanner.handle_data("!-- not a comment")
        escaped_scanner.close()
        self.assertEqual(0, escaped_scanner.malformed_comments)

    def test_entity_encoded_event_handler_detected(self) -> None:
        msgid = "<b>Bold</b>"
        msgstr = '<b on&#99;lick="alert(1)">Gras</b>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("disallowed inline event handler" in e for e in errors))

    def test_extract_po_from_doc_html_preserves_translations_with_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            en_html = root / "en.html"
            vi_html = root / "vi.html"
            out_po = root / "readme.po"

            # en has 3 paragraphs; vi was translated when en had only p1 and p3 (p2 is newly added to en)
            en_html.write_text(
                "<!DOCTYPE html><html><body><p>First paragraph with <kbd>Ctrl+1</kbd>.</p><p>Added middle paragraph.</p><p>Third paragraph with <kbd>Ctrl+3</kbd>.</p></body></html>",
                encoding="utf-8",
            )
            vi_html.write_text(
                "<!DOCTYPE html><html><body><p>Đoạn thứ nhất với <kbd>Ctrl+1</kbd>.</p><p>Đoạn thứ ba với <kbd>Ctrl+3</kbd>.</p></body></html>",
                encoding="utf-8",
            )
            with mock.patch.object(build_i18n, "ADDON_DIR", root):
                success = build_i18n._extract_po_from_doc_html(en_html, vi_html, "vi", out_po)
            self.assertTrue(success)
            catalog = build_i18n._parse_po(out_po, include_untranslated=True)
            self.assertEqual(
                "Đoạn thứ nhất với <kbd>Ctrl+1</kbd>.", catalog.get("First paragraph with <kbd>Ctrl+1</kbd>.")
            )
            self.assertEqual(
                "Đoạn thứ ba với <kbd>Ctrl+3</kbd>.", catalog.get("Third paragraph with <kbd>Ctrl+3</kbd>.")
            )
            self.assertEqual("", catalog.get("Added middle paragraph."))

    def test_write_translated_manifest_falls_back_on_empty_or_whitespace(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            temporary_manifest_file(
                build_i18n,
                'summary = "English summary"\ndescription = """English desc"""\nchangelog = """English changes"""\n',
            ),
        ):
            lang_dir = Path(td) / "vi"
            lang_dir.mkdir(parents=True)
            # Empty summary falls back while valid description translates
            build_i18n._write_translated_manifest(
                lang_dir,
                {"English summary": "", "English desc": "Mô tả", "English changes": "Thay đổi"},
            )
            result = (lang_dir / "manifest.ini").read_text(encoding="utf-8")
            self.assertIn('summary = "English summary"', result)
            self.assertIn('description = """Mô tả"""', result)
            self.assertIn('changelog = """Thay đổi"""', result)

            # Whitespace-only values also fall back to English source strings
            build_i18n._write_translated_manifest(
                lang_dir,
                {
                    "English summary": "   \t  ",
                    "English desc": "\n  \n",
                    "English changes": "  ",
                },
            )
            result_ws = (lang_dir / "manifest.ini").read_text(encoding="utf-8")
            self.assertIn('summary = "English summary"', result_ws)
            self.assertIn('description = """English desc"""', result_ws)
            self.assertIn('changelog = """English changes"""', result_ws)

    def test_inline_style_attribute_detected(self) -> None:
        msgid = "<b>Bold</b>"
        msgstr = '<b style="color:red">Negrita</b>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("disallowed inline style attribute" in e for e in errors))

    def test_entity_encoded_style_attribute_detected(self) -> None:
        msgid = "<b>Bold</b>"
        msgstr = '<b st&#121;le="display:none">Fett</b>'
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("disallowed inline style attribute" in e for e in errors))

    def test_slash_delimited_event_handler_and_href(self) -> None:
        msgid = '<a href="https://example.com">Link</a>'
        msgstr_bad = "<a/onclick=alert(1)>Link</a>"
        errors = build_i18n._check_html_tag_interpolations(msgid, msgstr_bad)
        self.assertTrue(any("disallowed inline event handler" in e for e in errors))

        msgstr_good = '<a/href="https://example.com">Link</a>'
        self.assertEqual([], build_i18n._check_html_tag_interpolations(msgid, msgstr_good))

    def test_disallowed_media_tags_detected(self) -> None:
        msgid = "<p>Text</p>"
        for tag in ("audio", "video", "source"):
            msgstr = f"<{tag}>Text</{tag}>"
            errors = build_i18n._check_html_tag_interpolations(msgid, msgstr)
            self.assertTrue(any(f"disallowed HTML tag: <{tag}>" in e for e in errors))

    def test_doc_target_languages_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "doc" / "vi").mkdir(parents=True)
            (root / "doc" / "en").mkdir(parents=True)
            (root / "locale" / "vi").mkdir(parents=True)
            with (
                mock.patch.object(build_i18n, "DOC_DIR", root / "doc"),
                mock.patch.object(build_i18n, "LOCALE_DIR", root / "locale"),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                # Empty code error
                targets, errs = build_i18n._doc_target_languages(["", "vi"])
                self.assertIn("empty language code.", errs)
                self.assertEqual(["vi"], targets)

                # "en" without include_en
                targets, errs = build_i18n._doc_target_languages(["en"])
                self.assertTrue(any("English is the documentation source" in e for e in errs))

                # Non-existent language without allow_create
                targets, errs = build_i18n._doc_target_languages(["fr"], allow_create=False)
                self.assertTrue(any("documentation folder is missing" in e for e in errs))

                # Non-existent language with allow_create
                targets, errs = build_i18n._doc_target_languages(["fr"], allow_create=True)
                self.assertEqual([], errs)
                self.assertEqual(["fr"], targets)
                self.assertTrue((root / "doc" / "fr").is_dir())

    def test_check_catalog_detects_html_issues_in_ui(self) -> None:
        cat = {"Hello <kbd>Ctrl+C</kbd>": "Bonjour <kbd>Ctrl+C"}  # unclosed kbd
        errors = build_i18n._check_catalog(Path("fr"), cat, checks={build_i18n.CHECK_PLACEHOLDERS})
        self.assertTrue(any("HTML tag issue" in e for e in errors))

    def test_check_doc_language_detects_placeholders_and_missing_source(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<p>Version %s</p>",
            lang="de",
            po_text='msgid ""\nmsgstr ""\n\nmsgid "Version %s"\nmsgstr "Version"\n',
        ) as env:
            errors = build_i18n._check_doc_language("de")
            self.assertTrue(any("placeholder mismatch in readme.po" in e for e in errors))

            # Missing en source file
            with mock.patch.object(build_i18n, "DOC_EN_PATH", env.root / "nonexistent" / "readme.html"):
                errors = build_i18n._check_doc_language("de")
                self.assertTrue(any("English source document missing" in e for e in errors))

    def test_check_catalog_detects_injected_html_tags_in_plain_msgid(self) -> None:
        cat = {"Plain English without tags": "Traducción con <script>alert(1)</script>"}
        errors = build_i18n._check_catalog(Path("es"), cat, checks={build_i18n.CHECK_PLACEHOLDERS})
        self.assertTrue(any("HTML tag issue" in e for e in errors))
        self.assertTrue(any("disallowed HTML tag: <script>" in e for e in errors))

    def test_language_dirs_deduplicates_repeated_locales(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            locale_root = root / "locale"
            (locale_root / "vi").mkdir(parents=True)
            with mock.patch.object(build_i18n, "LOCALE_DIR", locale_root):
                dirs, errs = build_i18n._language_dirs(["vi", "vi", "VI"])
                self.assertEqual(len(dirs), 1)
                self.assertEqual(dirs[0].name, "vi")
                self.assertEqual(errs, [])

    def test_doc_html_extractor_and_rebuilder_void_elements(self) -> None:
        html_input = "<p>Line 1<br/>Line 2<br>Line 3<img src='test.png'/>End</p>"
        extractor = build_i18n._DocHtmlExtractor()
        extractor.feed(html_input)
        self.assertEqual(len(extractor.segments), 1)
        segment = extractor.segments[0][1]
        self.assertNotIn("</br>", segment)
        self.assertNotIn("</img>", segment)
        tag_errors = build_i18n._check_html_tag_interpolations(segment, segment)
        self.assertEqual(tag_errors, [])

        catalog = {segment: "行 1<br/>行 2<br>行 3<img src='test.png'/>終了"}
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="ja", is_rtl=False)
        rebuilder.feed(html_input)
        output = "".join(rebuilder.output)
        self.assertNotIn("</br>", output)
        self.assertNotIn("</img>", output)
        self.assertIn("<br>", output)
        self.assertIn("終了", output)

    def test_check_doc_language_separates_docs_and_placeholders(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<p>Hello</p>",
            lang="vi",
            # Valid translated string but with bad HTML tag
            po_text='msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "Xin chào <script>alert(1)</script>"\n',
        ):
            # When checking only CHECK_DOCS (translation completeness), placeholder/tag check is not run
            errors_docs_only = build_i18n._check_doc_language("vi", checks={build_i18n.CHECK_DOCS})
            self.assertEqual(errors_docs_only, [])

            # When checking CHECK_PLACEHOLDERS, the bad HTML tag is detected
            errors_placeholders = build_i18n._check_doc_language("vi", checks={build_i18n.CHECK_PLACEHOLDERS})
            self.assertTrue(any("HTML tag issue" in e for e in errors_placeholders))

    def test_check_catalog_formats_long_msgid_with_preview(self) -> None:
        long_msgid = "Start of message " + ("very long text " * 20) + "{code} end"
        bad_msgstr = "Début du message " + ("texte très long " * 20) + "sans variable"
        errors = build_i18n._check_catalog(
            Path("fr"),
            {long_msgid: bad_msgstr},
            checks={build_i18n.CHECK_PLACEHOLDERS},
        )
        self.assertTrue(any("placeholder mismatch for 'Start of message" in e for e in errors))
        self.assertTrue(any("..." in e for e in errors))

    def test_describe_checks_empty_returns_none(self) -> None:
        self.assertEqual(build_i18n._describe_checks(set()), "none")
        self.assertEqual(build_i18n._describe_doc_checks(set()), "none")

    def test_obsolete_and_context_do_not_leak_fuzzy_in_parse_po(self) -> None:
        with temporary_po_file(
            'msgid ""\nmsgstr ""\n\n'
            'msgid "prev"\nmsgstr "trước"\n\n'
            "#, fuzzy\n"
            '#~ msgid "obsolete"\n'
            '#~ msgstr "cũ"\n\n'
            'msgctxt "button"\n'
            '"label"\n'
            'msgid "valid"\n'
            'msgstr "hợp lệ"\n'
        ) as po_file:
            # Fuzzy should NOT include 'valid' because fuzzy belonged to the obsolete entry
            non_fuzzy_catalog = build_i18n._parse_po(po_file, include_fuzzy=False)
            self.assertEqual(non_fuzzy_catalog.get("prev"), "trước")
            self.assertEqual(non_fuzzy_catalog.get("valid"), "hợp lệ")

            fuzzy_ids = build_i18n._po_fuzzy_msgids(po_file)
            self.assertNotIn("valid", fuzzy_ids)

    def test_po_escape_and_quoted_lines_with_crlf_and_cr(self) -> None:
        escaped = build_i18n._po_escape('line1\r\nline2\tline3\\"')
        self.assertIn("\\r", escaped)
        self.assertIn("\\n", escaped)
        self.assertIn("\\t", escaped)

        quoted = build_i18n._po_quoted_lines("first\r\nsecond\r\n")
        self.assertEqual(quoted, ['""', '"first\\n"', '"second\\n"'])

        empty_quoted = build_i18n._po_quoted_lines("")
        self.assertEqual(empty_quoted, ['""'])

    def test_quote_manifest_value_and_write_translated_manifest_edge_cases(self) -> None:
        # Quote manifest value strips newlines
        quoted = build_i18n._quote_manifest_value("line1\r\nline2")
        self.assertNotIn("\n", quoted)
        self.assertNotIn("\r", quoted)

        with (
            tempfile.TemporaryDirectory() as td,
            temporary_manifest_file(
                build_i18n,
                'name = googleTts\nsummary = "Add-on Summary"\ndescription = """Add-on Description"""\n',
            ),
        ):
            lang_dir = Path(td) / "vi"
            lang_dir.mkdir(parents=True)
            # Translation description ends with quote "
            cat = {
                "Add-on Summary": 'Mô tả "ngắn"',
                "Add-on Description": 'Chi tiết với "ngoặc kép"',
            }
            build_i18n._write_translated_manifest(lang_dir, cat)
            written = (lang_dir / "manifest.ini").read_text(encoding="utf-8")
            self.assertIn("summary = 'Mô tả \"ngắn\"'", written)
            # Must not end with 4 quotes """"
            self.assertNotIn('""""', written)
            try:
                import configobj

                parsed_cfg = configobj.ConfigObj(written.splitlines())
                self.assertEqual('Mô tả "ngắn"', parsed_cfg["summary"])
                self.assertEqual('Chi tiết với "ngoặc kép"\n', parsed_cfg["description"])
            except ImportError:
                pass

    def test_language_dirs_rejects_en_and_filters_addon_languages(self) -> None:
        dirs, errors = build_i18n._language_dirs(["en"])
        self.assertEqual(dirs, [])
        self.assertTrue(any("en: English is the source language" in e for e in errors))

        with tempfile.TemporaryDirectory() as td:
            locale_dir = Path(td) / "locale"
            (locale_dir / "en").mkdir(parents=True)
            (locale_dir / "vi").mkdir(parents=True)
            with mock.patch.object(build_i18n, "LOCALE_DIR", locale_dir):
                all_langs = build_i18n._addon_languages()
                self.assertNotIn("en", all_langs)
                self.assertIn("vi", all_langs)

                auto_dirs, auto_errors = build_i18n._language_dirs(None)
                self.assertEqual([d.name for d in auto_dirs], ["vi"])
                self.assertEqual(auto_errors, [])

    def test_supported_nvda_languages_always_includes_en(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            loc = Path(td) / "locale"
            (loc / "vi").mkdir(parents=True)
            supported, found = build_i18n._supported_nvda_languages_from_dirs([loc])
            self.assertIsNotNone(supported)
            assert supported is not None
            self.assertIn("en", supported)
            self.assertIn("vi", supported)

    def test_doc_html_nested_translatable_tags(self) -> None:
        html = "<blockquote>\n  <p>First paragraph in quote</p>\n  <p>Second paragraph in quote</p>\n</blockquote>\n"
        extractor = build_i18n._DocHtmlExtractor()
        extractor.feed(html)
        segs = [s for _, s in extractor.segments]
        self.assertEqual(segs, ["First paragraph in quote", "Second paragraph in quote"])

        catalog = {
            "First paragraph in quote": "Первый абзац цитаты",
            "Second paragraph in quote": "Второй абзац цитаты",
        }
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="ru", is_rtl=False)
        rebuilder.feed(html)
        rebuilt = "".join(rebuilder.output)
        self.assertIn("<p>Первый абзац цитаты</p>", rebuilt)
        self.assertIn("<p>Второй абзац цитаты</p>", rebuilt)

    def test_doc_segment_signature_and_extract_missing_files(self) -> None:
        sig = build_i18n._doc_segment_signature('<a href="url">link</a> with 123 numbers')
        self.assertEqual(sig, (("a",), ("123",)))

        # Missing files returns False
        success = build_i18n._extract_po_from_doc_html(
            Path("nonexistent1.html"),
            Path("nonexistent2.html"),
            "vi",
            Path("out.po"),
        )
        self.assertFalse(success)

    def test_get_interpolations_escaped_percent_and_braces(self) -> None:
        # %%s should not be counted as %s
        unnamed, named, braces, unnumbered = build_i18n._get_interpolations("100%% sure and %d count")
        self.assertEqual(unnamed, ["%d"])
        self.assertEqual(named, set())

        # %%(name)s should not be counted as named percent
        unnamed2, named2, _, _ = build_i18n._get_interpolations("100%%(name)s vs %(real)s")
        self.assertEqual(named2, {"%(real)s"})

        # {{escaped}} should not be counted as format field
        _, _, braces3, unnumbered3 = build_i18n._get_interpolations("{{literal}} and {name} and {}")
        self.assertEqual(braces3, {"{name}"})
        self.assertEqual(unnumbered3, 1)

    def test_purge_obsolete_po_entries_empty_and_all_obsolete(self) -> None:
        cleaned, count = build_i18n._purge_obsolete_po_entries("")
        self.assertEqual(cleaned, "")
        self.assertEqual(count, 0)

        all_obs = '#~ msgid "foo"\n#~ msgstr "bar"\n'
        cleaned2, count2 = build_i18n._purge_obsolete_po_entries(all_obs)
        self.assertEqual(cleaned2, "")
        self.assertEqual(count2, 1)

    def test_re_named_percent_does_not_eat_closing_parentheses(self) -> None:
        matches = build_i18n.RE_NAMED_PERCENT.findall("%(first)s and some text)s")
        self.assertEqual(matches, ["%(first)s"])

        flags_match = build_i18n.RE_NAMED_PERCENT.findall("%(count)02d and %(name)-10s")
        self.assertEqual(flags_match, ["%(count)02d", "%(name)-10s"])

    def test_write_pot_custom_pot_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_path = Path(td) / "custom.pot"
            with mock.patch.object(build_i18n, "_manifest_version", return_value="1.0"):
                result = build_i18n._write_pot({"Test string": ["file.py:10"]}, pot_path=custom_path)
            self.assertEqual(result, custom_path)
            self.assertTrue(custom_path.is_file())
            content = custom_path.read_text(encoding="utf-8")
            self.assertIn('msgid "Test string"', content)

    def test_update_po_and_doc_po_reject_en_source_language(self) -> None:
        with self.assertRaisesRegex(ValueError, "English is the source language"):
            build_i18n._update_po_from_template(Path("some/path/en"), None, {})

        with self.assertRaisesRegex(ValueError, "English is the documentation source"):
            build_i18n._update_doc_po_from_template("en", None)

        built, msg = build_i18n._build_doc_from_po("en", Path("fake.po"), Path("fake.html"))
        self.assertFalse(built)
        self.assertIn("cannot build English documentation from PO", msg)

        built_for_lang, msg_for_lang = build_i18n._build_doc_for_language("en")
        self.assertFalse(built_for_lang)
        self.assertIn("English source document", msg_for_lang)

        success = build_i18n._extract_po_from_doc_html(Path("en.html"), Path("en.html"), "en", Path("out.po"))
        self.assertFalse(success)

    def test_check_doc_language_flags_stale_mo_and_en_readme_po(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_en = root / "doc" / "en"
            doc_en.mkdir(parents=True)
            (doc_en / "readme.html").write_text("<html>English</html>", encoding="utf-8")
            (doc_en / "readme.po").write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
            (doc_en / "stale.mo").write_bytes(b"\x00")

            doc_vi = root / "doc" / "vi"
            doc_vi.mkdir(parents=True)
            (doc_vi / "readme.html").write_text("<html>Tieng Viet</html>", encoding="utf-8")
            (doc_vi / "stale.mo").write_bytes(b"\x00")

            locale_vi = root / "locale" / "vi"
            (locale_vi / "LC_MESSAGES").mkdir(parents=True)
            (locale_vi / "LC_MESSAGES" / "nvda.po").write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")

            with (
                mock.patch.object(build_i18n, "DOC_DIR", root / "doc"),
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en / "readme.html"),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
            ):
                # en check should flag unexpected readme.po and unexpected .mo
                en_errors = build_i18n._check_doc_language("en", supported_languages={"en"})
                self.assertTrue(any("unexpected readme.po" in err for err in en_errors))
                self.assertTrue(any("unexpected .mo file" in err for err in en_errors))

                # vi check should flag unexpected .mo
                vi_doc_errors = build_i18n._check_doc_language("vi", supported_languages={"vi"})
                self.assertTrue(any("unexpected .mo file" in err for err in vi_doc_errors))

                # UI check with CHECK_DOCS should also flag unexpected .mo in doc folder
                vi_ui_errors = build_i18n._check_language_files(
                    locale_vi,
                    supported_languages={"vi"},
                    checks={build_i18n.CHECK_DOCS},
                )
                self.assertTrue(any("unexpected .mo file in documentation folder" in err for err in vi_ui_errors))

    def test_check_language_files_and_catalog_optional_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lang_dir = root / "vi"
            (lang_dir / "LC_MESSAGES").mkdir(parents=True)
            (lang_dir / "LC_MESSAGES" / "nvda.po").write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "Hello"\nmsgstr "Xin chào"\n',
                encoding="utf-8",
            )
            (lang_dir / "manifest.ini").write_text("summary = Test\n", encoding="utf-8")

            # _check_language_files with default args passes on valid locale files
            errors = build_i18n._check_language_files(lang_dir)
            self.assertEqual([], errors)

            # _check_catalog with placeholder check passes on matching translation and catches mismatches
            cat_errors = build_i18n._check_catalog(
                lang_dir,
                {"Hello {name}": "Xin chào {name}"},
                checks={build_i18n.CHECK_PLACEHOLDERS},
            )
            self.assertEqual([], cat_errors)
            bad_cat_errors = build_i18n._check_catalog(
                lang_dir,
                {"Hello {name}": "Xin chào"},
                checks={build_i18n.CHECK_PLACEHOLDERS},
            )
            self.assertTrue(any("missing brace format interpolation" in e for e in bad_cat_errors))

    def test_manifest_values_single_quotes(self) -> None:
        with temporary_manifest_file(
            build_i18n,
            "summary = 'Single Quoted Summary'\n"
            "description = '''Triple single quoted\ndescription.'''\n"
            "changelog = '''Single changelog.'''\n",
        ):
            values = build_i18n._manifest_values()
        self.assertEqual("Single Quoted Summary", values.get("summary"))
        self.assertEqual("Triple single quoted\ndescription.", values.get("description"))
        self.assertEqual("Single changelog.", values.get("changelog"))

    def test_write_translated_manifest_creates_directory_and_normalizes_newlines(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            temporary_manifest_file(
                build_i18n,
                'summary = "Summary"\ndescription = """Desc"""\nchangelog = """Change"""\n',
            ),
        ):
            non_existent_dir = Path(td) / "new_lang"
            catalog = {
                "Summary": "Resumen",
                "Desc": "Línea 1\r\nLínea 2",
                "Change": "Notas\r\nVersión 1.0",
            }
            build_i18n._write_translated_manifest(non_existent_dir, catalog)
            self.assertTrue(non_existent_dir.is_dir())
            written = (non_existent_dir / "manifest.ini").read_text(encoding="utf-8")
            self.assertIn('summary = "Resumen"', written)
            self.assertNotIn("\r\n", written)
            self.assertIn("Línea 1\nLínea 2", written)

    def test_comma_separated_language_requests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            locale_dir = root / "locale"
            (locale_dir / "es" / "LC_MESSAGES").mkdir(parents=True)
            (locale_dir / "vi" / "LC_MESSAGES").mkdir(parents=True)
            doc_dir = root / "doc"
            (doc_dir / "es").mkdir(parents=True)
            (doc_dir / "vi").mkdir(parents=True)

            with (
                mock.patch.object(build_i18n, "LOCALE_DIR", locale_dir),
                mock.patch.object(build_i18n, "DOC_DIR", doc_dir),
            ):
                dirs, errors = build_i18n._language_dirs(["es,vi"])
                self.assertEqual([], errors)
                self.assertEqual([locale_dir / "es", locale_dir / "vi"], dirs)

                targets, doc_errors = build_i18n._doc_target_languages(["es,vi"])
                self.assertEqual([], doc_errors)
                self.assertEqual(["es", "vi"], targets)

    def test_doc_segment_signature_case_insensitive(self) -> None:
        sig_upper = build_i18n._doc_segment_signature("Press <CODE>Ctrl+F</CODE> in 2026")
        sig_lower = build_i18n._doc_segment_signature("Press <code>Ctrl+F</code> in 2026")
        self.assertEqual(sig_upper, sig_lower)

    def test_update_doc_po_fallback_when_html_extract_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_dir = root / "doc"
            doc_en = doc_dir / "en"
            doc_en.mkdir(parents=True)
            (doc_en / "readme.html").write_text(
                "<!DOCTYPE html><html><body><p>Hello world</p></body></html>", encoding="utf-8"
            )

            doc_vi = doc_dir / "vi"
            doc_vi.mkdir(parents=True)
            # Create a broken html file
            (doc_vi / "readme.html").write_text("<not-closed>", encoding="utf-8")

            with (
                mock.patch.object(build_i18n, "DOC_DIR", doc_dir),
                mock.patch.object(build_i18n, "DOC_POT_PATH", doc_dir / "readme.pot"),
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en / "readme.html"),
                mock.patch.object(build_i18n, "_extract_po_from_doc_html", return_value=False),
            ):
                preserved, added, removed = build_i18n._update_doc_po_from_template("vi", None)
                self.assertTrue((doc_vi / "readme.po").is_file())
                po_content = (doc_vi / "readme.po").read_text(encoding="utf-8")
                self.assertIn("Language: vi", po_content)
                self.assertIn("Hello world", po_content)

    def test_build_doc_from_po_cannot_overwrite_english_doc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            en_doc = Path(td) / "readme.html"
            en_doc.write_text("<html>English</html>", encoding="utf-8")
            fake_po = Path(td) / "fake.po"
            fake_po.write_text('msgid "test"\nmsgstr "test"\n', encoding="utf-8")
            with mock.patch.object(build_i18n, "DOC_EN_PATH", en_doc):
                success, msg = build_i18n._build_doc_from_po("vi", fake_po, en_doc)
                self.assertFalse(success)
                self.assertIn("cannot overwrite English source document", msg)

    def test_extract_po_from_doc_html_same_path_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc = Path(td) / "readme.html"
            doc.write_text("<html>Hello</html>", encoding="utf-8")
            out_po = Path(td) / "out.po"
            success = build_i18n._extract_po_from_doc_html(doc, doc, "vi", out_po)
            self.assertFalse(success)
            self.assertFalse(out_po.exists())

    def test_decode_po_string_error_handling(self) -> None:
        self.assertEqual("test", build_i18n._decode_po_string('"test"'))
        with self.assertRaises(ValueError) as ctx:
            build_i18n._decode_po_string("unquoted")
        self.assertIn("malformed PO string", str(ctx.exception))

    def test_extract_hrefs_with_data_attributes_and_whitespace(self) -> None:
        text = '<a data-href="bad" href="https://example.com/test?a=1&amp;b=2">Link</a>'
        hrefs = build_i18n._extract_hrefs(text)
        self.assertEqual(["https://example.com/test?a=1&b=2"], hrefs)

    def test_check_html_tag_interpolations_entities_and_safe_data_attributes(self) -> None:
        msgid = '<a href="https://example.com?a=1&amp;b=2">Link</a>'
        msgstr = '<a href="https://example.com?a=1&b=2">Liên kết</a>'
        alerts = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertEqual([], alerts)

        # Ensure data-style and data-onclick are not flagged
        safe_str = '<span data-style="bold" data-onclick="noop">Text</span>'
        safe_id = "<span>Text</span>"
        alerts_safe = build_i18n._check_html_tag_interpolations(safe_id, safe_str)
        self.assertEqual([], alerts_safe)

    def test_check_html_tag_interpolations_unsafe_schemes_obfuscated(self) -> None:
        msgid = "<a>Link</a>"
        msgstr = '<a href="jav&#97;script:alert(1)">Link</a>'
        alerts = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertTrue(any("unsafe <a> href scheme" in a for a in alerts))

    def test_doc_html_extractor_and_rebuilder_close_flushes_data(self) -> None:
        ext = build_i18n._DocHtmlExtractor()
        ext.feed("<p>Unclosed paragraph")
        ext.close()
        self.assertEqual(1, len(ext.segments))
        self.assertEqual("Unclosed paragraph", ext.segments[0][1])

        rebuilder = build_i18n._DocHtmlRebuilder({"Unclosed paragraph": "Đoạn chưa đóng"}, "vi", is_rtl=False)
        rebuilder.feed("<p>Unclosed paragraph")
        rebuilder.close()
        output = "".join(rebuilder.output)
        self.assertIn("Đoạn chưa đóng", output)

    def test_language_dirs_and_doc_target_languages_oserror(self) -> None:
        with mock.patch("pathlib.Path.mkdir", side_effect=OSError("Access denied")):
            dirs, errs = build_i18n._language_dirs(["new_lang"], allow_create=True)
            self.assertEqual([], dirs)
            self.assertTrue(any("could not create translation folder" in e for e in errs))

            targets, doc_errs = build_i18n._doc_target_languages(["new_lang"], allow_create=True)
            self.assertEqual([], targets)
            self.assertTrue(any("could not create documentation folder" in e for e in doc_errs))

    def test_check_doc_language_flags_missing_en_doc(self) -> None:
        with temporary_doc_tree(build_i18n, patch_addon_dir=False):
            errs = build_i18n._check_doc_language("en")
            self.assertTrue(any("missing English source document" in e for e in errs))

    def test_check_doc_and_files_rtl_read_oserror(self) -> None:
        with (
            temporary_doc_tree(
                build_i18n,
                lang="ar",
                html_text="placeholder",
                locale_po_text='msgid ""\nmsgstr ""\n',
                manifest_text="summary = Test\n",
                patch_en_path=False,
            ) as env,
            mock.patch("pathlib.Path.read_text", side_effect=OSError("File locked")),
        ):
            doc_errs = build_i18n._check_doc_language(
                "ar",
                checks={build_i18n.CHECK_DOCS},
                check_only=True,
            )
            self.assertTrue(any("could not read" in e for e in doc_errs))

            file_errs = build_i18n._check_language_files(
                env.locale_lang_dir,
                checks={build_i18n.CHECK_DOCS},
                check_only=True,
            )
            self.assertTrue(any("could not read" in e for e in file_errs))

    def test_atomic_write_text_and_bytes_creates_target_and_parents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            text_target = root / "nested" / "dir" / "out.txt"
            build_i18n._atomic_write_text(text_target, "test content\n")
            self.assertTrue(text_target.is_file())
            self.assertEqual("test content\n", text_target.read_text(encoding="utf-8"))

            bin_target = root / "nested" / "bin" / "out.bin"
            build_i18n._atomic_write_bytes(bin_target, b"\x00\x01\x02")
            self.assertTrue(bin_target.is_file())
            self.assertEqual(b"\x00\x01\x02", bin_target.read_bytes())

    def test_atomic_write_cleans_up_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            text_target = root / "fail.txt"
            with (
                mock.patch("pathlib.Path.replace", side_effect=OSError("Disk full")),
                self.assertRaises(OSError),
            ):
                build_i18n._atomic_write_text(text_target, "data")
            # Ensure no orphaned temp files remained
            tmp_files = list(root.glob("*.tmp"))
            self.assertEqual([], tmp_files)

    def test_compile_mo_and_manifest_atomic_writes(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            temporary_manifest_file(build_i18n, 'summary = "Test"\ndescription = """Desc"""\n'),
        ):
            lang_dir = Path(td) / "vi"
            mo_path = lang_dir / "LC_MESSAGES" / "nvda.mo"
            catalog = {"Hello": "Xin chào"}
            build_i18n._compile_mo(catalog, mo_path)
            build_i18n._write_translated_manifest(lang_dir, catalog)

            self.assertTrue(mo_path.is_file())
            self.assertGreater(mo_path.stat().st_size, 28)
            manifest_path = lang_dir / "manifest.ini"
            self.assertTrue(manifest_path.is_file())
            content = manifest_path.read_text(encoding="utf-8")
            self.assertIn("summary =", content)

    def test_main_build_docs_catches_write_doc_pot_error(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--build-docs", "-l", "vi"]) as cli,
            mock.patch.object(build_i18n, "DOC_EN_PATH", Path("non_existent/readme.html")),
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
            mock.patch.object(build_i18n, "_write_doc_pot", side_effect=RuntimeError("Doc POT error")),
        ):
            res = build_i18n.main()
            self.assertEqual(1, res)
            cli.print_mock.assert_any_call("[ERROR] Doc POT error")

    def test_main_build_ui_catches_write_pot_error(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--build", "-l", "vi"]) as cli,
            mock.patch.object(build_i18n, "_translatable_source_messages", return_value={"Hello": ["a.py:1"]}),
            mock.patch.object(build_i18n, "_language_dirs", return_value=([Path("locale/vi")], [])),
            mock.patch.object(build_i18n, "_check_language_files", return_value=[]),
            mock.patch.object(build_i18n, "_check_catalog", return_value=[]),
            mock.patch.object(build_i18n, "_write_pot", side_effect=OSError("Cannot write POT")),
        ):
            res = build_i18n.main()
            self.assertEqual(1, res)
            cli.print_mock.assert_any_call("[ERROR] Cannot write POT")

    def test_main_build_ui_catches_compile_mo_error(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--build", "-l", "vi"]) as cli,
            mock.patch.object(build_i18n, "_translatable_source_messages", return_value={"test": ["a.py:1"]}),
            mock.patch.object(build_i18n, "_language_dirs", return_value=([Path("locale/vi")], [])),
            mock.patch.object(build_i18n, "_check_language_files", return_value=[]),
            mock.patch.object(build_i18n, "_check_catalog", return_value=[]),
            mock.patch.object(build_i18n, "_write_pot", return_value=build_i18n.POT_PATH),
            mock.patch.object(
                build_i18n,
                "_parse_po_details",
                return_value=({"test": "dịch"}, {"test": "dịch"}, set()),
            ),
            mock.patch.object(build_i18n, "_compile_mo", side_effect=OSError("Permission denied")),
        ):
            res = build_i18n.main()
            self.assertEqual(1, res)
            cli.print_mock.assert_any_call("[ERROR] vi: failed to write generated files: Permission denied")

    def test_check_doc_language_en_detects_html_issues(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<p>Hello <script>alert(1)</script></p>",
        ):
            errs = build_i18n._check_doc_language("en", checks={build_i18n.CHECK_PLACEHOLDERS})
            self.assertTrue(any("disallowed HTML tag: <script>" in e for e in errs))

    def test_main_check_docs_with_en(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--check-docs", "-l", "en"]) as cli,
            mock.patch.object(build_i18n, "DOC_EN_PATH", Path("doc/en/readme.html")),
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
            mock.patch.object(build_i18n, "_check_doc_language", return_value=[]) as check_mock,
        ):
            res = build_i18n.main()
            self.assertEqual(0, res)
            check_mock.assert_called_once_with("en", supported_languages=mock.ANY, checks=mock.ANY, check_only=True)
            cli.print_mock.assert_any_call("  Passed: English source document")

    def test_main_check_docs_all_includes_en(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--check-docs"]) as cli,
            mock.patch.object(build_i18n, "_addon_doc_languages", return_value=["vi"]),
            mock.patch.object(build_i18n, "DOC_EN_PATH", Path("doc/en/readme.html")),
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
            mock.patch.object(build_i18n, "_check_doc_language", return_value=[]),
        ):
            res = build_i18n.main()
            self.assertEqual(0, res)
            cli.print_mock.assert_any_call("  Passed: English source document")

    def test_main_build_docs_catches_build_error(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--build-docs", "-l", "vi"]) as cli,
            mock.patch.object(build_i18n, "DOC_EN_PATH", Path("doc/en/readme.html")),
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
            mock.patch.object(build_i18n, "_write_doc_pot", return_value=build_i18n.DOC_POT_PATH),
            mock.patch.object(build_i18n, "_check_doc_language", return_value=[]),
            mock.patch.object(build_i18n, "_build_doc_for_language", side_effect=OSError("Disk full")),
        ):
            res = build_i18n.main()
            self.assertEqual(1, res)
            cli.print_mock.assert_any_call("[ERROR] vi: failed to build documentation: Disk full")

    def test_translatable_source_messages_wraps_syntax_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            src_dir.mkdir()
            (src_dir / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            with (
                mock.patch.object(build_i18n, "TRANSLATABLE_SOURCE_DIRS", (src_dir,)),
                mock.patch.object(build_i18n, "_manifest_values", return_value={}),
            ):
                with self.assertRaises(ValueError) as ctx:
                    build_i18n._translatable_source_messages()
                self.assertIn("Could not parse", str(ctx.exception))

    def test_percent_format_ignores_plus_minus_and_url_percent_encoding(self) -> None:
        self.assertEqual(
            [],
            build_i18n._check_format_interpolations(
                "Up to 50%+a at https://example.com/a%2F%20b",
                "Lên đến 50%+a tại https://example.com/a%2F%20b",
            ),
        )
        alerts = build_i18n._check_format_interpolations("100%d items", "items")
        self.assertTrue(any("unnamed percent interpolations differ" in a for a in alerts))

    def test_void_html_tags_checked_for_missing_or_extra(self) -> None:
        missing_errs = build_i18n._check_html_tag_interpolations("Line 1<br>Line 2", "Dòng 1 Dòng 2")
        self.assertTrue(any("missing HTML tag: ['br']" in e for e in missing_errs))
        extra_errs = build_i18n._check_html_tag_interpolations("Plain text", "Plain<hr>text")
        self.assertTrue(any("unexpected HTML tag: ['hr']" in e for e in extra_errs))
        self.assertEqual([], build_i18n._check_html_tag_interpolations("A<br>B", "A<br/>B"))

    def test_extractor_and_rebuilder_void_and_optional_close_tags(self) -> None:
        html_doc = (
            "<html><body>"
            "<p>Word<wbr/>break<p>Next"
            "<dl><dt>Term<dd>Def</dl>"
            "<ul><li>Outer<ul><li>Inner</ul>Tail</li></ul>"
            "</body></html>"
        )
        segs = [s for _, s in build_i18n._extract_doc_segments(html_doc)]
        self.assertEqual(["Word<wbr>break", "Next", "Term", "Def", "Outer", "Inner", "Tail"], segs)

        catalog = {
            "Word<wbr>break": "Từ<wbr>ngắt",
            "Next": "Tiếp",
            "Term": "Thuật ngữ",
            "Def": "Định nghĩa",
            "Outer": "Ngoài",
            "Inner": "Trong",
            "Tail": "Đuôi",
        }
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="vi", is_rtl=False)
        rebuilder.feed(html_doc)
        rebuilder.close()
        rebuilt = "".join(rebuilder.output)
        for translated in catalog.values():
            self.assertIn(translated, rebuilt)


# ---------------------------------------------------------------------------
# Markdown <-> HTML conversion tests
# ---------------------------------------------------------------------------


class DocHtmlToMarkdownTests(unittest.TestCase):
    def test_headings_conversion(self) -> None:
        md = _html_to_markdown("<h1>Title</h1><h2>Section</h2><h3>Sub</h3>")
        self.assertIn("# Title", md)
        self.assertIn("## Section", md)
        self.assertIn("### Sub", md)

    def test_paragraphs_and_inline_formatting(self) -> None:
        md = _html_to_markdown(
            "<p>A paragraph with <strong>bold</strong>, <em>italic</em>, "
            '<code>code</code>, <kbd>Ctrl+S</kbd>, and <a href="https://example.com">link</a>.</p>'
        )
        self.assertIn("**bold**", md)
        self.assertIn("*italic*", md)
        self.assertIn("`code`", md)
        self.assertIn("<kbd>Ctrl+S</kbd>", md)
        self.assertIn("[link](https://example.com)", md)

    def test_lists_and_nested_lists(self) -> None:
        md = _html_to_markdown("<ul><li>Item 1</li><li>Item 2<ul><li>Sub 2.1</li><li>Sub 2.2</li></ul></li></ul>")
        self.assertIn("* Item 1", md)
        self.assertIn("* Item 2", md)
        self.assertIn("  * Sub 2.1", md)
        self.assertIn("  * Sub 2.2", md)

    def test_ordered_list(self) -> None:
        md = _html_to_markdown("<ol><li>First</li><li>Second</li></ol>")
        self.assertIn("1. First", md)
        self.assertIn("2. Second", md)

    def test_blockquote_and_hr(self) -> None:
        md = _html_to_markdown("<blockquote><p>Quote text</p></blockquote><hr><p>After hr</p>")
        self.assertIn("> Quote text", md)
        self.assertIn("---", md)
        self.assertIn("After hr", md)

    def test_anchor_without_href_table_cell_blocks_and_li_headings(self) -> None:
        md = _html_to_markdown(
            '<h1><a id="top"></a>Top Section</h1>'
            "<table><tr><th>Col</th></tr><tr><td><p>One</p><p>Two</p></td></tr></table>"
            "<ul><li><h2>Subhead</h2></li></ul>"
        )
        self.assertIn("# Top Section", md)
        self.assertNotIn("[]()", md)
        self.assertIn("| One Two |", md)
        self.assertIn("* ## Subhead", md)

    def test_pre_code_br_entities_backticks_and_blank_lines(self) -> None:
        md = _html_to_markdown(
            "<pre><code>line1<br>A &rarr; B\n\n\n```nested```</code></pre>"
            "<p>Inline <code>X &rarr; Y</code> and prose A &rarr; B.</p>"
        )
        self.assertIn("````\nline1\nA \u2192 B\n\n\n```nested```\n````", md)
        self.assertIn("`X \u2192 Y`", md)
        self.assertIn("A &rarr; B.", md)

    def test_close_flushes_table_with_alignments(self) -> None:
        md = _html_to_markdown('<table><tr><th align="center">Head</th></tr><tr><td>Val</td></tr>')
        self.assertIn("| Head |", md)
        self.assertIn("| :---: |", md)
        self.assertIn("| Val |", md)

    def test_sanitize_href_no_double_escape_and_nested_emphasis_and_title_entities(self) -> None:
        self.assertEqual(
            "https://example.com/?a=1&amp;b=2&amp;copy=3",
            build_i18n._sanitize_href("https://example.com/?a=1&amp;b=2&copy=3"),
        )
        inline = build_i18n._format_inline_markdown("**bold *italic* bold** and __strong _em_ strong__")
        self.assertIn("<strong>bold <em>italic</em> bold</strong>", inline)
        self.assertIn("<strong>strong <em>em</em> strong</strong>", inline)

        md_with_code_comment = "```python\n# not title\n```\n\n# Real &copy; Title\n\nBody.\n"
        self.assertEqual("Real &copy; Title", build_i18n._get_title_from_markdown(md_with_code_comment))
        doc_html = build_i18n._markdown_to_doc_html(md_with_code_comment, language="en")
        self.assertIn("<title>Real &copy; Title</title>", doc_html)
        with mock.patch.object(build_i18n, "_NH3_AVAILABLE", False):
            fallback_html = build_i18n._generate_doc_html_body("**hello**")
        self.assertIn("<p><strong>hello</strong></p>", fallback_html)

    def test_code_fence(self) -> None:
        md = _html_to_markdown("<pre><code>def foo():\n    return 42\n</code></pre>")
        self.assertIn("```\ndef foo():\n    return 42\n```", md)

    def test_entities_preserved(self) -> None:
        md = _html_to_markdown("<p>Menu &rarr; Settings &copy; 2026</p>")
        self.assertIn("&rarr;", md)
        self.assertIn("&copy;", md)


class SanitizeHrefTests(unittest.TestCase):
    def test_safe_urls(self) -> None:
        self.assertEqual("https://example.com/test", build_i18n._sanitize_href("https://example.com/test"))
        self.assertEqual("doc/readme.html", build_i18n._sanitize_href("doc/readme.html"))
        self.assertEqual("#section-1", build_i18n._sanitize_href("#section-1"))

    def test_malicious_javascript_urls(self) -> None:
        self.assertEqual("#", build_i18n._sanitize_href("javascript:alert(1)"))
        self.assertEqual("#", build_i18n._sanitize_href("JAVASCRIPT:alert(1)"))
        self.assertEqual("#", build_i18n._sanitize_href("  javascript:alert(1)  "))
        self.assertEqual("#", build_i18n._sanitize_href("java\x00script:alert(1)"))
        self.assertEqual("#", build_i18n._sanitize_href("java\tscript:alert(1)"))

    def test_malicious_data_and_vbscript(self) -> None:
        self.assertEqual("#", build_i18n._sanitize_href("data:text/html,<script>alert(1)</script>"))
        self.assertEqual("#", build_i18n._sanitize_href("vbscript:msgbox(1)"))


class FormatInlineMarkdownTests(unittest.TestCase):
    def test_bold_italic_and_code(self) -> None:
        text = "Text with **bold**, *italic*, and `code`."
        formatted = build_i18n._format_inline_markdown(text)
        self.assertEqual("Text with <strong>bold</strong>, <em>italic</em>, and <code>code</code>.", formatted)

    def test_snake_case_not_italicized(self) -> None:
        text = "Variable `my_var_name` and plain text_variable_name should be preserved."
        formatted = build_i18n._format_inline_markdown(text)
        self.assertIn("<code>my_var_name</code>", formatted)
        self.assertIn("text_variable_name", formatted)
        self.assertNotIn("<em>variable</em>", formatted)

    def test_safe_kbd_tag(self) -> None:
        text = "Press <kbd>Ctrl+S</kbd> to save."
        formatted = build_i18n._format_inline_markdown(text)
        self.assertEqual("Press <kbd>Ctrl+S</kbd> to save.", formatted)

    def test_dangerous_html_tags_are_escaped(self) -> None:
        text = 'Malicious <script>alert(1)</script> and <img src=x onerror=alert(1)> and <iframe src="foo"></iframe>.'
        formatted = build_i18n._format_inline_markdown(text)
        self.assertNotIn("<script>", formatted)
        self.assertNotIn("<img", formatted)
        self.assertNotIn("<iframe", formatted)
        self.assertIn("&lt;script&gt;", formatted)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", formatted)
        self.assertIn('&lt;iframe src="foo"&gt;', formatted)

    def test_kbd_with_events_is_escaped(self) -> None:
        text = 'Malicious <kbd onclick="bad()">Key</kbd>.'
        formatted = build_i18n._format_inline_markdown(text)
        self.assertNotIn('<kbd onclick="bad()">', formatted)
        self.assertIn('&lt;kbd onclick="bad()"&gt;', formatted)

    def test_link_sanitization(self) -> None:
        text = "Good [Link](https://example.org) and bad [XSS](javascript:alert(1))."
        formatted = build_i18n._format_inline_markdown(text)
        self.assertIn('<a href="https://example.org">Link</a>', formatted)
        self.assertIn('<a href="#">XSS</a>', formatted)


class MarkdownToDocHtmlTests(unittest.TestCase):
    def test_ltr_html_generation(self) -> None:
        md = "# Heading 1\n\nParagraph text.\n\n* List item 1\n* List item 2\n"
        doc = build_i18n._markdown_to_doc_html(md, language="vi", is_rtl=False)
        self.assertIn("<!DOCTYPE html>", doc)
        self.assertIn('<html lang="vi">', doc)
        self.assertNotIn('dir="rtl"', doc)
        self.assertIn("<title>Heading 1</title>", doc)
        self.assertIn("Heading 1</h1>", doc)
        self.assertIn("<p>Paragraph text.</p>", doc)
        self.assertIn("<li>List item 1</li>", doc)

    def test_rtl_html_generation(self) -> None:
        md = "# Arabic Title\n\nArabic text.\n"
        doc = build_i18n._markdown_to_doc_html(md, language="ar", is_rtl=True)
        self.assertIn('<html lang="ar" dir="rtl">', doc)
        self.assertIn("<title>Arabic Title</title>", doc)

    def test_markdown_sanitization_removes_xss(self) -> None:
        md = "# Title\n\n<script>alert('xss')</script>\n\n<img src=x onerror=alert(1)>\n\n[Bad link](javascript:alert(1))"
        doc = build_i18n._markdown_to_doc_html(md, language="en", is_rtl=False)
        self.assertNotIn("<script>", doc)
        self.assertNotIn("onerror", doc)
        self.assertNotIn("javascript:alert", doc)

    def test_markdown_allows_kbd_and_mathml(self) -> None:
        md = "# Keys\n\nPress <kbd>NVDA+Ctrl+S</kbd> to open settings.\n\n<math><mrow><mi>x</mi></mrow></math>"
        doc = build_i18n._markdown_to_doc_html(md, language="en", is_rtl=False)
        self.assertIn("<kbd>NVDA+Ctrl+S</kbd>", doc)
        self.assertIn("<math>", doc)

    def test_markdownlint_comments_stripped(self) -> None:
        md = "# Title <!-- markdownlint-disable -->\n\nContent <!-- markdownlint-capture -->\n"
        doc = build_i18n._markdown_to_doc_html(md, language="en", is_rtl=False)
        self.assertNotIn("markdownlint", doc)

    def test_doc_title_from_heading_or_kc_title(self) -> None:
        md1 = "<!-- KC:title: Custom Key Commands Title -->\n\n# Body Heading\n"
        self.assertEqual("Custom Key Commands Title", build_i18n._get_title_from_markdown(md1))

        md2 = "# My Accessible Addon\n\nSome text\n"
        self.assertEqual("My Accessible Addon", build_i18n._get_title_from_markdown(md2))


class ConvertHtmlAndMdFilesTests(unittest.TestCase):
    def test_table_html_to_md_and_back(self) -> None:
        html_input = (
            "<h1>Shortcuts</h1>\n"
            "<table>\n"
            "<thead><tr><th>Key</th><th>Description</th></tr></thead>\n"
            "<tbody>\n"
            "<tr><td><kbd>NVDA+S</kbd></td><td>Synthesizer dialog</td></tr>\n"
            "<tr><td><kbd>NVDA+V</kbd></td><td>Voice settings</td></tr>\n"
            "</tbody>\n"
            "</table>"
        )
        md = _html_to_markdown(html_input)
        self.assertIn("| Key | Description |", md)
        self.assertIn("| --- | --- |", md)
        self.assertIn("| <kbd>NVDA+S</kbd> | Synthesizer dialog |", md)
        self.assertIn("| <kbd>NVDA+V</kbd> | Voice settings |", md)

        # Roundtrip to HTML
        html_out = build_i18n._markdown_to_doc_html(md, language="en", is_rtl=False)
        self.assertIn("<table>", html_out)
        self.assertIn("<th>Key</th>", html_out)
        self.assertIn("<td><kbd>NVDA+S</kbd></td>", html_out)

    def test_roundtrip_english_doc(self) -> None:
        en_html_path = build_i18n.DOC_EN_PATH
        self.assertTrue(en_html_path.is_file(), f"Missing English documentation file: {en_html_path}")
        with tempfile.TemporaryDirectory() as td:
            temp_dir = Path(td)
            md_path = temp_dir / "readme.md"
            rebuilt_html_path = temp_dir / "readme.html"

            ok1, _ = build_i18n._convert_html_file_to_md(en_html_path, md_path)
            self.assertTrue(ok1)
            self.assertTrue(md_path.is_file())

            ok2, _ = build_i18n._convert_md_file_to_html(md_path, rebuilt_html_path, "en")
            self.assertTrue(ok2)
            self.assertTrue(rebuilt_html_path.is_file())

            ext1 = build_i18n._DocHtmlExtractor()
            ext1.feed(en_html_path.read_text(encoding="utf-8-sig"))
            ext1.close()

            ext2 = build_i18n._DocHtmlExtractor()
            ext2.feed(rebuilt_html_path.read_text(encoding="utf-8-sig"))
            ext2.close()

            self.assertEqual(len(ext1.segments), len(ext2.segments))
            for i, ((_, seg1), (_, seg2)) in enumerate(zip(ext1.segments, ext2.segments, strict=True)):
                self.assertEqual(html.unescape(seg1), html.unescape(seg2), f"Segment {i} mismatch")

    def test_missing_files_error_handling(self) -> None:
        ok1, msg1 = build_i18n._convert_html_file_to_md(Path("nonexistent.html"), Path("out.md"))
        self.assertFalse(ok1)
        self.assertIn("HTML file not found", msg1)

        ok2, msg2 = build_i18n._convert_md_file_to_html(Path("nonexistent.md"), Path("out.html"), "en")
        self.assertFalse(ok2)
        self.assertIn("Markdown file not found", msg2)

    def test_doc_html_to_markdown_flushes_unclosed_buffer_at_eof(self) -> None:
        md = _html_to_markdown("<p>Unclosed paragraph")
        self.assertIn("Unclosed paragraph", md)

    def test_format_inline_markdown_supports_image(self) -> None:
        text = "Here is an image: ![Diagram](https://example.com/pic_1.png)"
        formatted = build_i18n._format_inline_markdown(text)
        self.assertIn('<img src="https://example.com/pic_1.png" alt="Diagram">', formatted)
        self.assertNotIn("!<a", formatted)

    def test_render_table_html_handles_uneven_row_columns(self) -> None:
        headers = ["Col 1", "Col 2"]
        alignments = ["left", "right"]
        rows = [["A", "B", "Extra"]]
        table_html = build_i18n._render_table_html(headers, alignments, rows)
        self.assertIn("<td>Extra</td>", table_html)

    def test_doc_html_to_markdown_preserves_table_alignments(self) -> None:
        html_input = (
            "<table>\n"
            '<thead><tr><th align="left">Left</th><th align="center">Center</th><th align="right">Right</th></tr></thead>\n'
            "<tbody><tr><td>1</td><td>2</td><td>3</td></tr></tbody>\n"
            "</table>"
        )
        md = _html_to_markdown(html_input)
        self.assertIn("| :--- | :---: | ---: |", md)

    def test_fallback_markdown_to_html_body_flushes_unclosed_code_block(self) -> None:
        md = "# Heading\n\n```python\nprint('hello')\n"
        html_body = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn('<pre><code class="language-python">print(&#x27;hello&#x27;)</code></pre>', html_body)

        md_no_lang = "# Heading\n\n```\nprint('hello')\n"
        html_no_lang = build_i18n._fallback_markdown_to_html_body(md_no_lang)
        self.assertIn("<pre><code>print(&#x27;hello&#x27;)</code></pre>", html_no_lang)


class BuildDocForLanguageMarkdownTests(unittest.TestCase):
    def test_priority_1_compile_from_po_when_po_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc_dir = Path(td) / "doc" / "vi"
            doc_dir.mkdir(parents=True)
            po_file = doc_dir / "readme.po"
            po_file.write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
            md_file = doc_dir / "readme.md"
            md_file.write_text("# Tiêu đề\n", encoding="utf-8")
            with (
                mock.patch.object(build_i18n, "DOC_DIR", Path(td) / "doc"),
                mock.patch.object(build_i18n, "_build_doc_from_po", return_value=(True, "from po")) as po_mock,
            ):
                ok, msg = build_i18n._build_doc_for_language("vi")
                self.assertTrue(ok)
                self.assertEqual("from po", msg)
                po_mock.assert_called_once()

    def test_priority_2_compile_from_md_when_no_po(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc_dir = Path(td) / "doc" / "ja"
            doc_dir.mkdir(parents=True)
            md_file = doc_dir / "readme.md"
            md_file.write_text("# タイトル\n\n段落の内容です。\n", encoding="utf-8")
            html_file = doc_dir / "readme.html"
            with mock.patch.object(build_i18n, "DOC_DIR", Path(td) / "doc"):
                ok, msg = build_i18n._build_doc_for_language("ja")
                self.assertTrue(ok)
                self.assertTrue(html_file.is_file())
                self.assertIn("readme.md", msg)
                content = html_file.read_text(encoding="utf-8")
                self.assertIn("<title>タイトル</title>", content)
                self.assertIn("段落の内容です。", content)

    def test_priority_3_keep_html_when_no_po_and_no_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc_dir = Path(td) / "doc" / "vi"
            doc_dir.mkdir(parents=True)
            html_file = doc_dir / "readme.html"
            html_file.write_text("<!DOCTYPE html><html><body>Existing</body></html>", encoding="utf-8")
            with mock.patch.object(build_i18n, "DOC_DIR", Path(td) / "doc"):
                ok, msg = build_i18n._build_doc_for_language("vi")
                self.assertFalse(ok)
                self.assertIn("already exists", msg)

    def test_priority_4_fail_when_no_files_found(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc_dir = Path(td) / "doc" / "vi"
            doc_dir.mkdir(parents=True)
            with mock.patch.object(build_i18n, "DOC_DIR", Path(td) / "doc"):
                ok, msg = build_i18n._build_doc_for_language("vi")
                self.assertFalse(ok)
                self.assertIn("no readme.po, readme.md, or readme.html found", msg)

    def test_english_cannot_be_built(self) -> None:
        ok, msg = build_i18n._build_doc_for_language("en")
        self.assertFalse(ok)
        self.assertIn("English source document", msg)

    def test_update_doc_po_from_template_skips_stale_html_when_md_fails_and_counts_new(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_en = root / "doc" / "en" / "readme.html"
            doc_en.parent.mkdir(parents=True)
            doc_en.write_text("<html><head><title>T</title></head><body><p>Body</p></body></html>", encoding="utf-8")
            doc_pot = root / "doc" / "readme.pot"
            vi_dir = root / "doc" / "vi"
            vi_dir.mkdir(parents=True)
            (vi_dir / "readme.md").write_text("# Broken\n", encoding="utf-8")
            (vi_dir / "readme.html").write_text(
                "<html><head><title>Cũ</title></head><body><p>Thân</p></body></html>",
                encoding="utf-8",
            )
            with (
                mock.patch.object(build_i18n, "DOC_EN_PATH", doc_en),
                mock.patch.object(build_i18n, "DOC_POT_PATH", doc_pot),
                mock.patch.object(build_i18n, "DOC_DIR", root / "doc"),
                mock.patch.object(build_i18n, "ADDON_DIR", root),
                mock.patch.object(build_i18n, "_convert_md_file_to_html", return_value=(False, "md fail")),
            ):
                preserved, added, removed = build_i18n._update_doc_po_from_template("vi", msgmerge_path=None)
            self.assertEqual((0, 2, 0), (preserved, added, removed))
            catalog = build_i18n._parse_po(vi_dir / "readme.po", include_untranslated=True)
            self.assertEqual("", catalog.get("T"))


class CheckDocLanguageMarkdownTests(unittest.TestCase):
    def test_check_doc_language_recognizes_readme_md(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<!DOCTYPE html><html><head><title>Title</title></head><body><h1>Title</h1><p>Content</p></body></html>",
            lang="vi",
            md_text="# Tiêu đề\n\nNội dung\n",
            patch_addon_dir=False,
        ):
            errors = build_i18n._check_doc_language("vi", check_only=True)
            self.assertEqual([], errors)

    def test_check_language_files_recognizes_readme_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            locale_vi = root / "locale" / "vi"
            (locale_vi / "LC_MESSAGES").mkdir(parents=True)
            (locale_vi / "LC_MESSAGES" / "nvda.po").write_text('msgid ""\nmsgstr ""\n', encoding="utf-8")
            (locale_vi / "manifest.ini").write_text("summary = Test\n", encoding="utf-8")

            vi_doc_dir = root / "doc" / "vi"
            vi_doc_dir.mkdir(parents=True)
            (vi_doc_dir / "readme.md").write_text("# Tiêu đề\n", encoding="utf-8")

            with (
                mock.patch.object(build_i18n, "DOC_DIR", root / "doc"),
                mock.patch.object(build_i18n, "LOCALE_DIR", root / "locale"),
            ):
                errors = build_i18n._check_language_files(locale_vi, check_only=True)
                self.assertEqual([], errors)


class InteractiveOptionsMarkdownTests(unittest.TestCase):
    def test_interactive_task_7_html_to_md(self) -> None:
        options = interactive_options_for(build_i18n, ["7", "1"], doc_languages=["vi"])
        self.assertIsNone(options[0])  # all locales
        self.assertTrue(options[9])  # html_to_md
        self.assertFalse(options[10])  # md_to_html

    def test_interactive_task_8_md_to_html(self) -> None:
        options = interactive_options_for(build_i18n, ["8", "1"], doc_languages=["vi"])
        self.assertIsNone(options[0])  # all locales
        self.assertFalse(options[9])  # html_to_md
        self.assertTrue(options[10])  # md_to_html


class MainCliMarkdownTests(unittest.TestCase):
    def test_html_to_md_flag(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--html-to-md", "-l", "vi"]),
            mock.patch.object(build_i18n, "_doc_target_languages", return_value=(["vi"], [])),
            mock.patch.object(build_i18n, "_convert_html_file_to_md", return_value=(True, "Converted")) as conv_mock,
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
        ):
            res = build_i18n.main()
            self.assertEqual(0, res)
            conv_mock.assert_called_once()

    def test_md_to_html_flag(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--md-to-html", "-l", "vi"]),
            mock.patch.object(build_i18n, "_doc_target_languages", return_value=(["vi"], [])),
            mock.patch.object(build_i18n, "_convert_md_file_to_html", return_value=(True, "Converted")) as conv_mock,
            mock.patch.object(build_i18n.Path, "is_file", return_value=True),
        ):
            res = build_i18n.main()
            self.assertEqual(0, res)
            conv_mock.assert_called_once()

    def test_conflicting_flags_rejected(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--html-to-md", "--md-to-html", "-l", "vi"], capture_stderr=True) as cli,
            self.assertRaises(SystemExit) as ctx,
        ):
            build_i18n.main()
        self.assertEqual(2, ctx.exception.code)
        self.assertTrue(cli.stderr.getvalue())

    def test_html_to_md_requires_language_or_all(self) -> None:
        with (
            patched_i18n_cli(build_i18n, ["--html-to-md"], capture_stderr=True) as cli,
            self.assertRaises(SystemExit) as ctx,
        ):
            build_i18n.main()
        self.assertEqual(2, ctx.exception.code)
        self.assertTrue(cli.stderr.getvalue())

    def test_main_build_docs_reports_error_when_source_exists_with_stale_html(self) -> None:
        with (
            temporary_doc_tree(
                build_i18n,
                en_html="<html><body><p>Hi</p></body></html>",
                lang="vi",
                po_text='msgid ""\nmsgstr ""\n',
                html_text="<html><body><p>Stale</p></body></html>",
                patch_doc_pot=True,
            ) as env,
            patched_i18n_cli(build_i18n, ["--build-docs", "-l", "vi"]) as cli,
            mock.patch.object(build_i18n, "_write_doc_pot", return_value=env.doc_pot),
            mock.patch.object(build_i18n, "_check_doc_language", return_value=[]),
            mock.patch.object(build_i18n, "_build_doc_for_language", return_value=(False, "vi: rebuild failed")),
        ):
            res = build_i18n.main()
        self.assertEqual(1, res)
        cli.print_mock.assert_any_call("[ERROR] vi: rebuild failed")

    def test_main_rejects_menu_combined_with_action_or_language_flags(self) -> None:
        for argv, expected in (
            (["--build-ui", "--menu"], "--menu cannot be combined with --build-ui"),
            (["--menu", "-l", "vi"], "--menu cannot be combined with --language"),
            (["--menu", "--all-languages"], "--menu cannot be combined with --all-languages"),
        ):
            with (
                self.subTest(argv=argv),
                patched_i18n_cli(build_i18n, argv, capture_print=False, capture_stderr=True) as cli,
                self.assertRaises(SystemExit) as cm,
            ):
                build_i18n.main()
            self.assertEqual(2, cm.exception.code)
            self.assertIn(expected, cli.stderr.getvalue())

    def test_parse_checks_rejects_empty_and_doc_prompt_rejects_ui_only(self) -> None:
        with self.assertRaises(ValueError):
            build_i18n._parse_checks([" , "], strict=False)
        with (
            mock.patch("builtins.input", side_effect=["7", "ui", "docs"]),
            mock.patch("builtins.print") as print_mock,
        ):
            selected = build_i18n._prompt_doc_checks(build_i18n.DEFAULT_DOC_CHECKS, allow_back=True)
        self.assertEqual({"docs"}, selected)
        self.assertTrue(any("unknown check 'ui'" in str(call) for call in print_mock.call_args_list))


class DocBuildIntegrationTests(unittest.TestCase):
    def test_find_msgfmt_custom_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "msgfmt.exe"
            fake_exe.write_text("placeholder", encoding="utf-8")
            self.assertEqual(fake_exe.resolve(), build_i18n._find_msgfmt(fake_exe))
            non_existent = Path(td) / "missing_msgfmt.exe"
            self.assertIsNone(build_i18n._find_msgfmt(non_existent))

    def test_check_po_syntax_with_msgfmt_edge_cases(self) -> None:
        # None or missing msgfmt returns empty errors
        self.assertEqual([], build_i18n._check_po_syntax_with_msgfmt(Path("missing.po"), msgfmt_path=None))

        with tempfile.TemporaryDirectory() as td:
            # Headerless PO file (no charset) skips msgfmt; fallback still catches broken syntax
            po_file = Path(td) / "no_charset.po"
            po_file.write_text('msgid ""\nmsgstr ""\n\nmsgid "A"\nmsgstr "B"\n', encoding="utf-8")
            with mock.patch("subprocess.run", side_effect=AssertionError("msgfmt must be skipped without charset")):
                self.assertEqual([], build_i18n._check_po_syntax_with_msgfmt(po_file))

            # Valid PO with UTF-8 charset header
            valid_po = Path(td) / "valid.po"
            valid_po.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "Hello"\nmsgstr "Xin chào"\n',
                encoding="utf-8",
            )
            msgfmt_path = build_i18n._find_msgfmt()
            if msgfmt_path is None:
                self.skipTest("msgfmt binary is not installed in this environment")
            errs = build_i18n._check_po_syntax_with_msgfmt(valid_po, msgfmt_path=msgfmt_path)
            self.assertEqual([], errs)

            # Invalid PO with unclosed quote
            bad_po = Path(td) / "bad.po"
            bad_po.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "Hello\nmsgstr "Xin chào"\n',
                encoding="utf-8",
            )
            errs_bad = build_i18n._check_po_syntax_with_msgfmt(bad_po, msgfmt_path=msgfmt_path)
            self.assertTrue(len(errs_bad) > 0)
            self.assertTrue(any("msgfmt syntax error" in e for e in errs_bad))

    def test_compile_mo_file_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            po_path = Path(td) / "nvda.po"
            po_path.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "Google TTS"\nmsgstr "Google TTS VN"\n',
                encoding="utf-8",
            )
            mo_path = Path(td) / "nvda.mo"
            catalog = {"": "Content-Type: text/plain; charset=UTF-8\n", "Google TTS": "Google TTS VN"}
            build_i18n._compile_mo_file(po_path, mo_path, catalog)
            self.assertTrue(mo_path.is_file())
            self.assertGreater(mo_path.stat().st_size, 0)

            with open(mo_path, "rb") as fp:
                trans = gettext.GNUTranslations(fp)
            self.assertEqual("Google TTS VN", trans.gettext("Google TTS"))

    def test_check_html_content_with_lxml(self) -> None:
        with mock.patch.object(build_i18n, "_LXML_AVAILABLE", False):
            self.assertEqual([], build_i18n._check_html_content_with_lxml("<p><b>test</i></p>"))
        if not build_i18n._LXML_AVAILABLE:
            self.skipTest("lxml is not installed in this environment")

        valid_html = "<!DOCTYPE html><html><head><title>Test</title></head><body><p>Valid</p></body></html>"
        self.assertEqual([], build_i18n._check_html_content_with_lxml(valid_html))

        mismatched_html = "<!DOCTYPE html><html><body><p><b>Hello</i></p></body></html>"
        errors = build_i18n._check_html_content_with_lxml(mismatched_html, "test.html")
        self.assertTrue(len(errors) > 0)
        self.assertTrue(any("HTML syntax error" in e for e in errors))

    def test_convert_html_file_to_md_rejects_broken_html(self) -> None:
        if not build_i18n._LXML_AVAILABLE:
            self.skipTest("lxml is not installed in this environment")
        with tempfile.TemporaryDirectory() as td:
            bad_html = Path(td) / "bad.html"
            bad_html.write_text("<!DOCTYPE html><html><body><p><b>Hello</i></p></body></html>", encoding="utf-8")
            target_md = Path(td) / "out.md"
            success, msg = build_i18n._convert_html_file_to_md(bad_html, target_md)
            self.assertFalse(success)
            self.assertIn("HTML file has syntax errors", msg)


class FallbackMarkdownTableTests(unittest.TestCase):
    def test_parse_table_separator_valid_and_invalid(self) -> None:
        self.assertEqual(
            ["left", "center", "right", None], build_i18n._parse_table_separator("| :--- | :---: | ---: | --- |")
        )
        self.assertEqual([None, None], build_i18n._parse_table_separator("--- | ---"))
        self.assertIsNone(build_i18n._parse_table_separator("not a separator"))
        self.assertIsNone(build_i18n._parse_table_separator("| --- | abc |"))
        self.assertIsNone(build_i18n._parse_table_separator(""))

    def test_split_table_row_with_escaped_pipe(self) -> None:
        row = r"| Key | Symbol \| Description |"
        cells = build_i18n._split_table_row(row)
        self.assertEqual(["Key", "Symbol | Description"], cells)

        even_bs = build_i18n._split_table_row(r"| Path\\ | A\|B | End\\|")
        self.assertEqual([r"Path\\", "A|B", r"End\\"], even_bs)
        trailing_escaped = build_i18n._split_table_row(r"| A | B\|")
        self.assertEqual(["A", "B|"], trailing_escaped)

    def test_table_parsing_with_alignments_and_formatting(self) -> None:
        md = (
            "| Command | Key | Description |\n"
            "| :--- | :---: | ---: |\n"
            "| **Save** | <kbd>Ctrl+S</kbd> | Save current *document* |\n"
            "| **Open** | <kbd>Ctrl+O</kbd> | Open `file` |\n"
        )
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn("<table>", html_out)
        self.assertIn("<thead>", html_out)
        self.assertIn('<td align="left"><strong>Save</strong></td>', html_out)
        self.assertIn('<th align="left">Command</th>', html_out)
        self.assertIn('<th align="center">Key</th>', html_out)
        self.assertIn('<th align="right">Description</th>', html_out)
        self.assertIn("<tbody>", html_out)
        self.assertIn('<td align="center"><kbd>Ctrl+S</kbd></td>', html_out)
        self.assertIn('<td align="right">Save current <em>document</em></td>', html_out)
        self.assertIn('<td align="right">Open <code>file</code></td>', html_out)


class DefinitionListTests(unittest.TestCase):
    def test_fallback_markdown_definition_list(self) -> None:
        md = "Term 1\n:   Definition 1\n\nTerm 2\n:   Definition 2\n"
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn("<dl>", html_out)
        self.assertIn("<dt>Term 1</dt>", html_out)
        self.assertIn("<dd>Definition 1</dd>", html_out)
        self.assertIn("<dt>Term 2</dt>", html_out)
        self.assertIn("<dd>Definition 2</dd>", html_out)

    def test_fallback_markdown_multiple_definitions_and_multiline(self) -> None:
        md = "Pear\n:   A pomaceous fruit\n    grown on trees.\n:   Yellow or green fruit.\n"
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn("<dl>", html_out)
        self.assertIn("<dt>Pear</dt>", html_out)
        self.assertIn("<dd>A pomaceous fruit grown on trees.</dd>", html_out)
        self.assertIn("<dd>Yellow or green fruit.</dd>", html_out)

    def test_doc_html_to_markdown_definition_list(self) -> None:
        html_in = "<dl>\n<dt>Term 1</dt>\n<dd>Definition 1</dd>\n<dt>Term 2</dt>\n<dd><p>Definition 2</p></dd>\n</dl>"
        md = _html_to_markdown(html_in)
        self.assertIn("Term 1\n:   Definition 1", md)
        self.assertIn("Term 2\n:   Definition 2", md)

    def test_fallback_markdown_dl_list_dedent_fence_and_continuation(self) -> None:
        md = (
            "````markdown\n"
            "```python\n"
            "x = 1\n"
            "```\n"
            "````\n\n"
            "* outer\n"
            "  two-space continuation\n"
            "  * level2\n"
            "    * level4\n"
            " * level1\n\n"
            "Term 1\n"
            ":   Def 1\n"
            "Following paragraph.\n"
        )
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn('<pre><code class="language-markdown">```python\nx = 1\n```</code></pre>', html_out)
        self.assertIn("<li>outer two-space continuation", html_out)
        self.assertIn("<ul>\n\t\t\t<li>level1", html_out)
        self.assertLess(html_out.index("</dl>"), html_out.index("<p>Following paragraph.</p>"))


class PoSyntaxFallbackTests(unittest.TestCase):
    def test_check_po_syntax_fallback_detects_duplicate_msgid(self) -> None:
        with temporary_po_file(
            'msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "Hola"\n\nmsgid "Hello"\nmsgstr "Buenas"\n',
            "duplicate.po",
        ) as po_file:
            errs = build_i18n._check_po_syntax_fallback(po_file)
            self.assertTrue(len(errs) > 0)
            self.assertTrue(any("duplicate message definition" in e for e in errs))
            self.assertTrue(any("Hello" in e for e in errs))

    def test_check_po_syntax_fallback_valid_po_no_errors(self) -> None:
        with temporary_po_file(
            'msgid ""\nmsgstr ""\n\nmsgid "One"\nmsgstr "Eins"\n\nmsgid "Two"\nmsgstr "Zwei"\n',
            "valid.po",
        ) as po_file:
            errs = build_i18n._check_po_syntax_fallback(po_file)
            self.assertEqual([], errs)

    def test_check_language_files_detects_duplicate_msgid_without_msgfmt(self) -> None:
        with (
            temporary_doc_tree(
                build_i18n,
                lang="vi",
                create_lang_dir=False,
                locale_po_text='msgid ""\nmsgstr ""\n\nmsgid "Same"\nmsgstr "A"\n\nmsgid "Same"\nmsgstr "B"\n',
                patch_en_path=False,
            ) as env,
            mock.patch.object(build_i18n, "_find_msgfmt", return_value=None),
        ):
            errs = build_i18n._check_language_files(env.locale_lang_dir, check_only=False, msgfmt_path=None)
            self.assertTrue(any("duplicate message definition" in e for e in errs))

    def test_check_po_syntax_uses_fallback_when_charset_missing_even_with_msgfmt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_file = root / "dup.po"
            po_file.write_text(
                'msgid ""\nmsgstr ""\n\nmsgid "Dup"\nmsgstr "A"\n\nmsgid "Dup"\nmsgstr "B"\n',
                encoding="utf-8",
            )
            fake_msgfmt = root / "msgfmt.exe"
            fake_msgfmt.write_text("stub", encoding="utf-8")
            errs = build_i18n._check_po_syntax(po_file, msgfmt_path=fake_msgfmt)
            self.assertTrue(any("duplicate message definition" in e for e in errs))

    def test_check_doc_language_detects_duplicate_msgid_without_msgfmt(self) -> None:
        with (
            temporary_doc_tree(
                build_i18n,
                en_html="<p>Same</p>",
                lang="vi",
                po_text='msgid ""\nmsgstr ""\n\nmsgid "Same"\nmsgstr "A"\n\nmsgid "Same"\nmsgstr "B"\n',
            ),
            mock.patch.object(build_i18n, "_find_msgfmt", return_value=None),
        ):
            errs = build_i18n._check_doc_language("vi", msgfmt_path=None)
            self.assertTrue(any("duplicate message definition" in e for e in errs))


class DocListAndValidationTests(unittest.TestCase):
    def test_doc_html_to_markdown_loose_lists_with_p(self) -> None:
        md = _html_to_markdown("<ul><li><p>Item 1</p></li><li><p>Item 2</p></li></ul>")
        self.assertEqual("* Item 1\n* Item 2\n", md)

    def test_doc_html_to_markdown_ordered_loose_list(self) -> None:
        md = _html_to_markdown("<ol><li><p>First</p></li><li><p>Second</p></li></ol>")
        self.assertEqual("1. First\n2. Second\n", md)

    def test_doc_html_to_markdown_nested_list_with_p(self) -> None:
        md = _html_to_markdown("<ul><li><p>Parent</p><ul><li>Child</li></ul></li></ul>")
        self.assertEqual("* Parent\n  * Child\n", md)
        self.assertNotIn("* \n", md)

    def test_fallback_markdown_to_html_body_nested_lists(self) -> None:
        md = "* A\n  * B\n  * C\n* D\n"
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn("<ul>", html_out)
        self.assertIn("<li>A", html_out)
        self.assertIn("<li>B</li>", html_out)
        self.assertIn("<li>C</li>", html_out)
        self.assertIn("<li>D</li>", html_out)
        # Verify HTML syntax validation
        errs = build_i18n._check_html_content_with_lxml(f"<html><body>{html_out}</body></html>")
        self.assertEqual([], errs)

    def test_fallback_markdown_to_html_body_mixed_sublist(self) -> None:
        md = "* A\n  1. B\n  2. C\n* D\n"
        html_out = build_i18n._fallback_markdown_to_html_body(md)
        self.assertIn("<ul>", html_out)
        self.assertIn("<ol>", html_out)
        errs = build_i18n._check_html_content_with_lxml(f"<html><body>{html_out}</body></html>")
        self.assertEqual([], errs)

    def test_check_doc_language_prioritizes_markdown_over_html(self) -> None:
        with temporary_doc_tree(
            build_i18n,
            en_html="<!DOCTYPE html><html><head><title>Title</title></head><body><h1>Title</h1>\n<p>New content</p></body></html>",
            lang="vi",
            # readme.md has matching content, readme.html has stale mismatched content
            md_text="# Tiêu đề\n\nNội dung mới",
            html_text="<html><body><p>Nội dung cũ</p></body></html>",
        ):
            errs = build_i18n._check_doc_language("vi", checks={"docs"})
            self.assertEqual([], errs)

    def test_check_doc_language_detects_whitespace_untranslated(self) -> None:
        with (
            temporary_doc_tree(
                build_i18n,
                en_html="<p>Hello</p>",
                lang="vi",
                po_text='msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "   "\n',
            ),
            mock.patch.object(build_i18n, "_find_msgfmt", return_value=None),
        ):
            errs = build_i18n._check_doc_language("vi", checks={"docs"})
            self.assertTrue(any("untranslated documentation string" in e for e in errs))

    def test_doc_html_rebuilder_whitespace_translation_fallbacks_to_source(self) -> None:
        catalog = {"Hello": "   "}
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="vi", is_rtl=False)
        rebuilder.feed("<p>Hello</p>")
        rebuilder.close()
        out = "".join(rebuilder.output)
        self.assertIn("<p>Hello</p>", out)

    def test_merge_po_header_default_comments(self) -> None:
        lines = build_i18n._merge_po_header("Language: vi\n", language="vi", comments=None)
        header_text = "\n".join(lines)
        self.assertIn("# Google TTS For NVDA translation.", header_text)
        self.assertIn('"Language: vi\\n"', header_text)

    def test_iter_po_entries_with_tabs_and_extra_spaces(self) -> None:
        with temporary_po_file(
            'msgid\t""\nmsgstr\t""\n\n'
            'msgctxt\t"ctx"\n'
            'msgid\t"TabKey"\n'
            'msgstr\t"TabVal"\n\n'
            'msgid   "SpaceKey"\n'
            'msgstr   "SpaceVal"\n\n'
            "msgid\n"
            '"NewlineKey"\n'
            "msgstr\n"
            '"NewlineVal"\n',
        ) as po_file:
            entries = build_i18n._iter_po_entries(po_file)
            entries_dict = {m: s for m, s, _ in entries}
            self.assertEqual("TabVal", entries_dict.get("TabKey"))
            self.assertEqual("SpaceVal", entries_dict.get("SpaceKey"))
            self.assertEqual("NewlineVal", entries_dict.get("NewlineKey"))

    def test_merge_po_header_with_doc_default_comments(self) -> None:
        doc_comments = [
            "# Google TTS For NVDA documentation translation.",
            "# Copyright (C) 2026 Google TTS For NVDA contributors",
            "# This file is distributed under the same license as the add-on.",
            "#",
        ]
        lines = build_i18n._merge_po_header(
            "Language: vi\n",
            language="vi",
            comments=None,
            default_comments=doc_comments,
        )
        header_text = "\n".join(lines)
        self.assertIn("# Google TTS For NVDA documentation translation.", header_text)
        self.assertIn('"Language: vi\\n"', header_text)

    def test_compile_mo_file_cleans_up_temp_on_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_file = root / "test.po"
            po_file.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Hi"\nmsgstr "Chào"\n',
                encoding="utf-8",
            )
            mo_file = root / "test.mo"
            fake_msgfmt = root / "fake_msgfmt.exe"
            fake_msgfmt.touch()
            seen_tmp_paths: list[Path] = []

            def raise_error(*args: object, **kwargs: object) -> object:
                cmd = args[0] if args else []
                if isinstance(cmd, (list, tuple)) and "-o" in cmd:
                    out_idx = list(cmd).index("-o") + 1
                    tmp_file = Path(str(cmd[out_idx]))
                    tmp_file.touch()
                    seen_tmp_paths.append(tmp_file)
                raise OSError("Simulated subprocess failure")

            with mock.patch("subprocess.run", side_effect=raise_error):
                build_i18n._compile_mo_file(po_file, mo_file, {"Hi": "Chào"}, msgfmt_path=fake_msgfmt)

            self.assertEqual(1, len(seen_tmp_paths))
            self.assertFalse(seen_tmp_paths[0].is_file())
            self.assertEqual([], list(root.glob(f".tmp-{mo_file.name}*")))
            self.assertTrue(mo_file.is_file())

    def test_main_rejects_nonexistent_msgfmt_path(self) -> None:
        with (
            patched_i18n_cli(
                build_i18n,
                ["--check", "--msgfmt", "C:/nonexistent/msgfmt.exe"],
                capture_print=False,
                capture_stderr=True,
            ) as cli,
            self.assertRaises(SystemExit) as cm,
        ):
            build_i18n.main()
        self.assertEqual(2, cm.exception.code)
        self.assertIn("msgfmt", cli.stderr.getvalue())

    def test_main_rejects_nonexistent_msgmerge_path(self) -> None:
        with (
            patched_i18n_cli(
                build_i18n,
                ["--update-po", "-l", "vi", "--msgmerge", "C:/nonexistent/msgmerge.exe"],
                capture_print=False,
                capture_stderr=True,
            ) as cli,
            self.assertRaises(SystemExit) as cm,
        ):
            build_i18n.main()
        self.assertEqual(2, cm.exception.code)
        self.assertIn("msgmerge", cli.stderr.getvalue())

    def test_check_format_interpolations_whitespace_only_msgstr(self) -> None:
        alerts = build_i18n._check_format_interpolations("Hello {name}, count: %d", "   \t\n  ")
        self.assertEqual([], alerts)

    def test_check_html_tag_interpolations_whitespace_only_msgstr(self) -> None:
        alerts = build_i18n._check_html_tag_interpolations('Click <a href="#">here</a>', "   ")
        self.assertEqual([], alerts)

    def test_doc_html_extractor_and_rebuilder_nested_structural_containers(self) -> None:
        html_input = (
            "<dl>\n"
            "<dt>Term</dt>\n"
            "<dd>Text before\n"
            "<ul>\n"
            "<li>Item 1</li>\n"
            "<li>Item 2</li>\n"
            "</ul>\n"
            "Text after</dd>\n"
            "</dl>\n"
        )
        segments = build_i18n._extract_doc_segments(html_input)
        seg_texts = [s for _, s in segments]
        self.assertEqual(["Term", "Text before", "Item 1", "Item 2", "Text after"], seg_texts)

        catalog = {
            "Term": "Begriff",
            "Text before": "Text davor",
            "Item 1": "Punkt 1",
            "Item 2": "Punkt 2",
            "Text after": "Text danach",
        }
        rebuilder = build_i18n._DocHtmlRebuilder(catalog, target_lang="de", is_rtl=False)
        rebuilder.feed(html_input)
        rebuilder.close()
        rebuilt = "".join(rebuilder.output)

        self.assertIn("<dt>Begriff</dt>", rebuilt)
        self.assertIn("<dd>Text davor", rebuilt)
        self.assertIn("<li>Punkt 1</li>", rebuilt)
        self.assertIn("<li>Punkt 2</li>", rebuilt)
        self.assertIn("Text danach</dd>", rebuilt)

    def test_code_block_language_roundtrip(self) -> None:
        md_input = "```python\ndef greet():\n    return 'hello'\n```"
        html_body = build_i18n._fallback_markdown_to_html_body(md_input)
        self.assertIn('<pre><code class="language-python">', html_body)

        md_output = _html_to_markdown(html_body)
        self.assertIn("```python", md_output)
        self.assertIn("def greet():", md_output)

    def test_extract_po_from_doc_html_ignores_whitespace_segments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            en_html = root / "en.html"
            en_html.write_text("<p>Hello world</p>", encoding="utf-8")
            lang_html = root / "lang.html"
            lang_html.write_text("<p>   </p>", encoding="utf-8")
            out_po = root / "out.po"

            success = build_i18n._extract_po_from_doc_html(en_html, lang_html, "vi", out_po)
            self.assertTrue(success)
            self.assertTrue(out_po.is_file())
            content = out_po.read_text(encoding="utf-8")
            self.assertIn('msgid "Hello world"', content)
            self.assertIn('msgstr ""', content)

    def test_get_active_doc_markdown_extensions_caching(self) -> None:
        first_call = build_i18n._get_active_doc_markdown_extensions()
        second_call = build_i18n._get_active_doc_markdown_extensions()
        self.assertEqual(len(first_call), len(second_call))
        self.assertIsNot(first_call, second_call)
        if build_i18n._MARKDOWN_AVAILABLE:
            self.assertIsNotNone(build_i18n._RESOLVED_DOC_MARKDOWN_EXTENSIONS)
            self.assertEqual(
                build_i18n._RESOLVED_DOC_MARKDOWN_EXTENSIONS, [e for e in first_call if isinstance(e, str)]
            )
        else:
            self.assertEqual([], first_call)

    def test_check_po_with_msgfmt_passes_utf8_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_file = root / "test.po"
            po_file.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "a"\nmsgstr "b"\n',
                encoding="utf-8",
            )
            fake_msgfmt = root / "fake_msgfmt.exe"
            fake_msgfmt.touch()

            captured_kwargs: dict[str, object] = {}

            def fake_run(*args: object, **kwargs: object) -> object:
                captured_kwargs.update(kwargs)
                mock_res = mock.MagicMock()
                mock_res.returncode = 0
                mock_res.stderr = ""
                return mock_res

            with mock.patch("subprocess.run", side_effect=fake_run):
                errors = build_i18n._check_po_syntax_with_msgfmt(po_file, msgfmt_path=fake_msgfmt)
                self.assertEqual(errors, [])
                self.assertEqual(captured_kwargs.get("encoding"), "utf-8")
                self.assertEqual(captured_kwargs.get("errors"), "replace")
                self.assertTrue(captured_kwargs.get("text"))

    def test_check_html_tag_interpolations_ignores_numbers_and_math_comparisons(self) -> None:
        msgid = "Latency <100ms or score <50% required"
        msgstr = "延迟 <100ms 或分数 <50% 为必需条件"
        alerts = build_i18n._check_html_tag_interpolations(msgid, msgstr)
        self.assertEqual([], alerts)

    def test_prompt_checks_generic_recovers_from_invalid_input(self) -> None:
        # User enters '3' for Custom checks, then invalid checks 'invalid_check', gets error message, then enters 'fuzzy'
        with (
            mock.patch("builtins.input", side_effect=["3", "invalid_check", "fuzzy"]),
            mock.patch("builtins.print") as print_mock,
        ):
            checks = build_i18n._prompt_checks_generic(
                default_checks={"ui"},
                default_label="Default checks",
                numbered_checks=[(build_i18n.CHECK_FUZZY, "Fuzzy only")],
                available_checks_str="fuzzy, ui",
                allow_back=True,
            )
        self.assertEqual({build_i18n.CHECK_FUZZY}, checks)
        self.assertTrue(any("Error: unknown check 'invalid_check'" in str(c) for c in print_mock.call_args_list))


class BuildI18nEdgeCaseTests(unittest.TestCase):
    def test_po_missing_msgstr_plurals_msgctxt_and_compile_mo_charset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_msgstr_po = root / "missing_msgstr.po"
            missing_msgstr_po.write_text('msgid "Orphan"\n', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                build_i18n._parse_po(missing_msgstr_po)
            self.assertIn("missing msgstr", str(ctx.exception))

            plural_po = root / "plural.po"
            plural_po.write_text(
                'msgid "1 file"\nmsgid_plural "%d files"\nmsgstr[0] "1 tep"\nmsgstr[1] "%d tep"\n',
                encoding="utf-8",
            )
            self.assertEqual(build_i18n._parse_po(plural_po), {"1 file": "1 tep"})

            msgctxt_po = root / "ctx.po"
            msgctxt_po.write_text(
                'msgctxt "Menu"\nmsgid "Open"\nmsgstr "Mo menu"\n\n'
                'msgctxt "Dialog"\nmsgid "Open"\nmsgstr "Mo hop thoai"\n',
                encoding="utf-8",
            )
            self.assertEqual(build_i18n._check_po_syntax_fallback(msgctxt_po), [])

            mo_path = root / "out.mo"
            build_i18n._compile_mo({"Xin chao": "Xin chào"}, mo_path)
            translations = gettext.GNUTranslations(io.BytesIO(mo_path.read_bytes()))
            self.assertEqual(translations.gettext("Xin chao"), "Xin chào")

            hdr_po = root / "hdr.po"
            hdr_po.write_text('# Header comment\nmsgid\t""\nmsgstr\t""\n', encoding="utf-8")
            self.assertIn("# Header comment", build_i18n._extract_po_header_comments(hdr_po))

            single_nl_obsolete = 'msgid "Keep"\nmsgstr "Giu"\n#~ msgid "Old"\n#~ msgstr "Cu"\n'
            cleaned, removed = build_i18n._purge_obsolete_po_entries(single_nl_obsolete)
            self.assertEqual(removed, 1)
            self.assertIn('msgid "Keep"', cleaned)
            self.assertNotIn('#~ msgid "Old"', cleaned)

    def test_manifest_backslash_interpolations_and_target_dir_validation(self) -> None:
        raw_desc = 'C:\\NVDA\\"""test\\'
        with (
            temporary_manifest_file(
                build_i18n,
                'summary = "Sum"\ndescription = ' + build_i18n._format_multiline_manifest_value(raw_desc) + "\n",
            ),
            tempfile.TemporaryDirectory() as td,
        ):
            root = Path(td)
            parsed = build_i18n._manifest_values()
            self.assertEqual(parsed["description"], raw_desc)

            for bad_code in ("con", "NUL", "a b", "bad:lang"):
                targets, errs = build_i18n._resolve_target_directories([bad_code], root, "locale", "en")
                self.assertEqual(targets, [])
                self.assertTrue(errs, f"Expected error for {bad_code!r}")

            _targets, errs = build_i18n._resolve_target_directories(
                ["fr", "../bad"], root, "locale", "en", allow_create=True
            )
            self.assertTrue(errs)
            self.assertFalse((root / "fr").exists())

        self.assertEqual(
            build_i18n._get_interpolations("Val: {val:{width}.{prec}f} https://example.com/(a%20b)"),
            ([], set(), {"{val}", "{prec}", "{width}"}, 0),
        )

    def test_doc_segmentation_mathml_code_class_and_table_align(self) -> None:
        html_with_wrappers = (
            "<ul><li><div><p>Item one</p></div></li></ul><blockquote><div><p>Quoted</p></div></blockquote>"
        )
        segs = [seg for _line, seg in build_i18n._extract_doc_segments(html_with_wrappers)]
        self.assertFalse(any("<div" in seg or "</div>" in seg for seg in segs), segs)

        if build_i18n._MARKDOWN_AVAILABLE and build_i18n._NH3_AVAILABLE:
            md_doc = "| H1 | H2 |\n| :---: | ---: |\n| A | B |\n"
            rendered = build_i18n._generate_doc_html_body(md_doc)
            self.assertIn('align="center"', rendered)
            self.assertIn('align="right"', rendered)

            clean_code = build_i18n._generate_doc_html_body('<pre><code class="language-python">x = 1</code></pre>')
            self.assertIn('class="language-python"', clean_code)

            clean_mathml = build_i18n._generate_doc_html_body(
                "<math><msup><mi>x</mi><mn>2</mn></msup><msqrt><mi>y</mi></msqrt></math>"
            )
            self.assertIn("<msup>", clean_mathml)
            self.assertIn("<msqrt>", clean_mathml)

    def test_doc_html_to_md_optional_close_pre_entities_and_inline_edges(self) -> None:
        html_sample = (
            "<html><head><title>Title --&gt; Test</title></head><body>\n"
            '<ul><li>Intro<div><p>Inside</p></div><pre><code class="language-python">'
            "x = 1\n<b>bold</b>\n&lt;b&gt;lit&lt;/b&gt;</code></pre></li></ul>\n"
            "<p>First<p>Second</p>\n"
            "<table><tr><th style='text-align: center;'>H1<th>H2</tr>"
            "<tr><td><code>a | b</code><td>Use &lt;script&gt;</td></tr></table>\n"
            "<p>Inline <code>`tick`</code> and <code>a`b</code></p>\n"
            "</body></html>"
        )
        parser = build_i18n._DocHtmlToMarkdown()
        parser.feed(html_sample)
        parser.close()
        md = parser.get_markdown()
        self.assertEqual(md.splitlines()[0], "<!-- title: Title --&gt; Test -->")
        self.assertNotIn("<div>", md)
        self.assertIn("* Intro", md)
        self.assertIn("Inside", md)
        self.assertIn("```python", md)
        self.assertIn("<b>lit</b>", md)
        self.assertNotIn("**bold**", md)
        self.assertIn("| H1 | H2 |", md)
        self.assertIn("| :---: | --- |", md)
        self.assertIn("&lt;script&gt;", md)
        roundtrip_html = build_i18n._markdown_to_doc_html(md, language="en")
        self.assertIn("&lt;script&gt;", roundtrip_html)

        self.assertEqual(build_i18n._get_title_from_markdown("Use ```inline``` here\n\n# Real Heading"), "Real Heading")
        self.assertNotIn("href", build_i18n._fallback_markdown_to_html_body("<kbd>[Ctrl](url)</kbd>"))
        self.assertNotIn("<em>", build_i18n._fallback_markdown_to_html_body("3 * 4 * 5"))
        self.assertNotIn("<strong>", build_i18n._fallback_markdown_to_html_body("my__var__name"))
        self.assertIn("<hr>", build_i18n._fallback_markdown_to_html_body("----"))
        self.assertIn("<hr>", build_i18n._fallback_markdown_to_html_body("- - -"))
        if build_i18n._LXML_AVAILABLE:
            self.assertEqual(
                build_i18n._check_html_content_with_lxml(
                    build_i18n._fallback_markdown_to_html_body("***a** b*"),
                    "t.html",
                ),
                [],
            )
            self.assertEqual(
                build_i18n._check_html_content_with_lxml(
                    build_i18n._fallback_markdown_to_html_body("**Click [here** now](https://example.com)"),
                    "t.html",
                ),
                [],
            )

    def test_cli_doc_checks_bom_and_atomic_pot_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vi_dir = root / "vi"
            vi_dir.mkdir()
            (vi_dir / "languageSort.json").write_bytes(b'\xef\xbb\xbf{"letterOrder": ["a"]}')
            bom_errors = build_i18n._check_language_sort_file(vi_dir)
            self.assertTrue(any("BOM" in err for err in bom_errors), bom_errors)

            with temporary_doc_tree(
                build_i18n,
                en_html="<html><body><p>Hello</p></body></html>",
                lang="vi",
                patch_locale_dir=True,
            ) as env:
                missing_doc_errs = build_i18n._check_doc_language("vi", checks={build_i18n.CHECK_PLACEHOLDERS})
                self.assertTrue(any("missing documentation file" in err for err in missing_doc_errs), missing_doc_errs)

                env.po_file.write_text('msgid "Orphan"\n', encoding="utf-8")
                syntax_errs = build_i18n._check_doc_language("vi", msgfmt_path=None)
                self.assertEqual(len(syntax_errs), 1)
                self.assertIn("missing msgstr", syntax_errs[0])

                with (
                    patched_i18n_cli(
                        build_i18n, ["--check-docs", "--checks", "ui"], capture_print=False, capture_stderr=True
                    ),
                    self.assertRaises(SystemExit) as bad_check_exit,
                ):
                    build_i18n.main()
                self.assertEqual(bad_check_exit.exception.code, 2)

                with patched_i18n_cli(build_i18n, ["--md-to-html", "-l", "missing"]):
                    self.assertEqual(build_i18n.main(), 1)
                self.assertFalse((env.doc_root / "missing").exists())

                with (
                    mock.patch.object(build_i18n, "_write_doc_pot") as write_doc_pot_mock,
                    patched_i18n_cli(build_i18n, ["--build-docs", "-l", "missing"]),
                ):
                    self.assertEqual(build_i18n.main(), 1)
                write_doc_pot_mock.assert_not_called()

                with (
                    mock.patch.object(build_i18n, "_write_pot") as write_pot_mock,
                    patched_i18n_cli(build_i18n, ["--build-ui", "-l", "missing"]),
                ):
                    self.assertEqual(build_i18n.main(), 1)
                write_pot_mock.assert_not_called()

    def test_po_strict_parsing_header_merge_html_checks_and_language_codes(self) -> None:
        # Strict PO decoder rejects duplicate msgstr / duplicate header / non-C escapes.
        with (
            temporary_po_file('msgid "A"\nmsgstr "1"\nmsgstr "2"\n') as dup_msgstr,
            self.assertRaises(ValueError),
        ):
            build_i18n._parse_po(dup_msgstr)

        with temporary_po_file('msgid ""\nmsgstr ""\n\nmsgid ""\nmsgstr ""\n') as dup_hdr:
            errs = build_i18n._check_po_syntax_fallback(dup_hdr)
            self.assertTrue(any("duplicate message definition" in e for e in errs))

        # Obsolete entries with msgctxt count once and do not swallow trailing active entries.
        obsolete_sample = '#~ msgctxt "C"\n#~ msgid "Old"\n#~ msgstr "Cu"\nmsgid "Live"\nmsgstr "Song"\n'
        cleaned, removed = build_i18n._purge_obsolete_po_entries(obsolete_sample)
        self.assertEqual(1, removed)
        self.assertIn('msgid "Live"', cleaned)
        self.assertNotIn('#~ msgid "Old"', cleaned)

        # Case-insensitive header merge canonicalizes keys without duplicates.
        merged_lines = build_i18n._merge_po_header("content-type: text/plain; charset=UTF-8\n", language="vi")
        merged_text = "\n".join(merged_lines)
        self.assertEqual(1, merged_text.lower().count("content-type:"))

        # Malformed braces, prose --> arrows, and deduplicated disallowed tag errors.
        self.assertTrue(build_i18n._has_malformed_braces("Broken {name"))
        self.assertFalse(build_i18n._has_malformed_braces("Escaped {{literal}} and {name}"))
        self.assertEqual([], build_i18n._check_html_tag_interpolations("<p>A --> B</p>", "<p>X --> Y</p>"))
        script_errs = build_i18n._check_html_tag_interpolations("<p>Hi</p>", "<script>x()</script>")
        self.assertEqual(1, sum("disallowed HTML tag: <script>" in e for e in script_errs))

        # Script subtag normalization and Windows reserved dir with extension.
        self.assertEqual("sr_Latn", build_i18n._normalize_language_code("sr-latn"))
        self.assertEqual("zh_Hans_CN", build_i18n._normalize_language_code("zh-hans-cn"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            targets, errs = build_i18n._resolve_target_directories(["con.a"], root, "locale", "en")
            self.assertEqual([], targets)
            self.assertTrue(errs)

            # Multi-char letterOrder entry rejected in languageSort.json.
            lang_dir = root / "vi"
            lang_dir.mkdir()
            (lang_dir / "languageSort.json").write_text('{"letterOrder": ["a", "ch"]}', encoding="utf-8")
            sort_errs = build_i18n._check_language_sort_file(lang_dir)
            self.assertTrue(any("single character" in e for e in sort_errs), sort_errs)

            # Nested <a> and unclosed <code> followed by entity in _DocHtmlToMarkdown.
            md_nested = _html_to_markdown(
                '<p><a href="https://a.example">Outer <a href="https://b.example">Inner</a></a></p>'
            )
            self.assertIn("Inner", md_nested)
            md_code_entity = _html_to_markdown("<p><code>x</p><p>&amp;</p>")
            self.assertIn("&", md_code_entity)

    def test_po_flag_matching_plural_validation_and_header_detection(self) -> None:
        with temporary_po_file(
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            '#, no-fuzzy\nmsgid "Exact"\nmsgstr "Chinh xac"\n\n'
            '#, python-format, fuzzy\nmsgid "Approx %s"\nmsgstr "Gan %s"\n'
        ) as flags_po:
            self.assertEqual({"Approx %s"}, build_i18n._po_fuzzy_msgids(flags_po))

        for bad_content in (
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr[0] "a"\nmsgstr[1] "b"\nmsgstr[1] "c"\n',
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr "a"\nmsgstr[0] "b"\n',
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr[0] "a"\nmsgstr "b"\n',
        ):
            with temporary_po_file(bad_content) as bad_po, self.assertRaises(ValueError):
                build_i18n._parse_po(bad_po)

        with temporary_po_file('msgid""\nmsgstr""\n"Content-Type: text/plain; charset=UTF-8\\n"\n') as compact_po:
            self.assertTrue(build_i18n._po_has_charset(compact_po))

        with temporary_po_file(
            '# Entry comment, not file header\nmsgid ""\n"Line 1\\n"\n"Line 2"\nmsgstr "Dong 1\\nDong 2"\n'
        ) as multiline_entry_po:
            self.assertEqual([], build_i18n._extract_po_header_comments(multiline_entry_po))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_file = root / "test.po"
            po_file.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "a"\nmsgstr "b"\n',
                encoding="utf-8",
            )
            fake_msgfmt = root / "fake_msgfmt.exe"
            fake_msgfmt.touch()
            mock_res = mock.MagicMock(
                returncode=1,
                stderr="test.po:1: warning: header field missing\ntest.po:5: syntax error\n",
            )
            with mock.patch("subprocess.run", return_value=mock_res):
                errs = build_i18n._check_po_syntax_with_msgfmt(po_file, msgfmt_path=fake_msgfmt)
            self.assertEqual(["test.po: msgfmt syntax error: test.po:5: syntax error"], errs)

    def test_manifest_version_quote_and_same_line_source_dedup(self) -> None:
        with (
            temporary_manifest_file(build_i18n, "version = \nname = googleTtsForNvda\n"),
            self.assertRaisesRegex(ValueError, "empty"),
        ):
            build_i18n._manifest_version()

        with temporary_manifest_file(build_i18n, 'version = "1.1#rc1"\n'):
            self.assertEqual("1.1#rc1", build_i18n._manifest_version())

        self.assertEqual('"foo bar"', build_i18n._quote_manifest_value("foo\rbar"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "synthDrivers"
            src_dir.mkdir()
            (src_dir / "sample.py").write_text('x = _("Dup") + _("Dup")\n', encoding="utf-8")
            with (
                mock.patch.object(build_i18n, "ADDON_DIR", root),
                mock.patch.object(build_i18n, "TRANSLATABLE_SOURCE_DIRS", (src_dir,)),
                mock.patch.object(build_i18n, "_manifest_values", return_value={}),
            ):
                messages = build_i18n._translatable_source_messages()
            self.assertEqual(["synthDrivers/sample.py:1"], messages["Dup"])

    def test_html_comment_balance_rtl_root_and_markdown_edge_cases(self) -> None:
        reversed_errs = build_i18n._check_html_tag_interpolations("<p>Hi</p>", "<p>--> <!--</p>")
        self.assertTrue(any("unbalanced HTML comment" in err for err in reversed_errs))
        overlap_errs = build_i18n._check_html_tag_interpolations("<p>Hi</p>", "<p><!---></p>")
        self.assertTrue(any("unbalanced HTML comment" in err for err in overlap_errs))
        self.assertEqual([], build_i18n._check_html_tag_interpolations("<p>A --> B</p>", "<!-- ok --><p>X --> Y</p>"))
        self.assertEqual([], build_i18n._check_html_tag_interpolations("<p>A --> B</p>", "<p>A → B</p>"))

        with temporary_doc_tree(
            build_i18n,
            lang="ar",
            html_text="<HTML lang='ar' DIR='RTL'><body><p>Hi</p></body></HTML>",
        ):
            self.assertEqual([], build_i18n._check_doc_folder_health("ar", check_only=True))

        for bad_rtl_html in (
            '<!-- <html dir="rtl"> --><html lang="ar"><body><p>Hi</p></body></html>',
            '<html lang="ar"><body><p dir="rtl">Hi</p></body></html>',
        ):
            with temporary_doc_tree(build_i18n, lang="ar", html_text=bad_rtl_html):
                rtl_errs = build_i18n._check_doc_folder_health("ar", check_only=True)
                self.assertTrue(any('RTL documentation missing dir="rtl"' in err for err in rtl_errs), bad_rtl_html)

        md_ol = _html_to_markdown('<ol start="5"><li>Five</li><li>Six</li></ol>')
        self.assertIn("5. Five", md_ol)
        self.assertIn("6. Six", md_ol)

        md_indented_code = _html_to_markdown(
            "<html><head><title>Doc Title</title></head><body>"
            "<ul><li><pre><code># code comment\n\n\nx = 1</code></pre></li></ul>"
            "<h1>Doc Title</h1></body></html>"
        )
        self.assertNotIn("<!-- title:", md_indented_code)
        self.assertIn("\n\n\n  x = 1", md_indented_code)

        md_table_cr = _html_to_markdown("<table><tr><th>A\rB</th></tr><tr><td>C\rD</td></tr></table>")
        self.assertIn("| A B |", md_table_cr)
        self.assertIn("| C D |", md_table_cr)

        self.assertEqual("Real Title", build_i18n._get_title_from_markdown("#hashtag\n\n## Real Title ##\n"))
        self.assertEqual("C#", build_i18n._get_title_from_markdown("### C#\n"))
        fallback_heading = build_i18n._fallback_markdown_to_html_body("## Real Title ##\n\n### C#\n")
        self.assertIn("<h2>Real Title</h2>", fallback_heading)
        self.assertIn("<h3>C#</h3>", fallback_heading)

    def test_po_bom_charset_multiline_warnings_and_msgmerge_fallback(self) -> None:
        stderr = (
            'test.po: warning: Charset "CHARSET" is not a portable encoding name.\n'
            "                  Message conversion to user's charset might not work.\n"
            'msgfmt.exe: present charset "CHARSET" is not a portable encoding name\n'
        )
        self.assertEqual(
            ['msgfmt.exe: present charset "CHARSET" is not a portable encoding name'],
            build_i18n._filter_msgfmt_error_lines(stderr),
        )

        with (
            temporary_po_file('msgid "1"\nmsgid_plural "2"\nmsgid_plural "3"\nmsgstr[0] "a"\n') as dup_plural_po,
            self.assertRaises(ValueError),
        ):
            build_i18n._iter_po_full_records(dup_plural_po)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bom_po = root / "bom.po"
            bom_po.write_bytes(
                b'\xef\xbb\xbfmsgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                b'msgid "Hi"\nmsgstr "Chao"\n'
            )
            self.assertTrue(any("UTF-8 without BOM" in e for e in build_i18n._check_po_syntax_fallback(bom_po)))
            self.assertTrue(any("UTF-8 without BOM" in e for e in build_i18n._check_po_syntax(bom_po)))

            placeholder_po = root / "placeholder.po"
            placeholder_po.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=CHARSET\\n"\n\nmsgid "Hi"\nmsgstr "Chao"\n',
                encoding="utf-8",
            )
            fallback_errs = build_i18n._check_po_syntax_fallback(placeholder_po)
            self.assertTrue(any("CHARSET" in e for e in fallback_errs), fallback_errs)

            mo_path = root / "normalized.mo"
            build_i18n._compile_mo(
                {"": "Content-Type: text/plain; charset=CHARSET\n", "Hi": "Chào"},
                mo_path,
            )
            translations = gettext.GNUTranslations(io.BytesIO(mo_path.read_bytes()))
            self.assertEqual("Chào", translations.gettext("Hi"))

            # BOM PO merges through msgmerge without failing on BOM.
            pot_path = root / "nvda.pot"
            pot_path.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Hi"\nmsgstr ""\n',
                encoding="utf-8",
            )
            seen_inputs: list[bytes] = []

            def fake_msgmerge_bom(cmd: list[str], **_kwargs: object) -> mock.MagicMock:
                out_idx = cmd.index("--output-file") + 1
                in_path = Path(cmd[out_idx + 1])
                seen_inputs.append(in_path.read_bytes())
                Path(cmd[out_idx]).write_text(
                    'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Hi"\nmsgstr "Chao"\n',
                    encoding="utf-8",
                )
                return mock.MagicMock(returncode=0, stdout="", stderr="")

            with mock.patch("subprocess.run", side_effect=fake_msgmerge_bom):
                build_i18n._run_msgmerge(Path("msgmerge"), bom_po, pot_path, root / "merged.po", "vi")
            self.assertEqual(1, len(seen_inputs))
            self.assertFalse(seen_inputs[0].startswith(b"\xef\xbb\xbf"))

            # Missing-charset msgmerge failure falls back to internal merger.
            lang_dir = root / "locale" / "vi"
            (lang_dir / "LC_MESSAGES").mkdir(parents=True)
            nocs_po = lang_dir / "LC_MESSAGES" / "nvda.po"
            nocs_po.write_text('msgid "Hi"\nmsgstr "Chào"\n', encoding="utf-8")
            charset_fail = mock.MagicMock(
                returncode=1,
                stdout="",
                stderr="msgmerge.exe: input file doesn't contain a header entry with a charset specification\n",
            )
            with (
                mock.patch.object(build_i18n, "POT_PATH", pot_path),
                mock.patch("subprocess.run", return_value=charset_fail),
            ):
                preserved, added, removed = build_i18n._update_po_from_template(
                    lang_dir,
                    Path("msgmerge"),
                    {"Hi": ["a.py:1"]},
                )
            self.assertEqual((1, 0, 0), (preserved, added, removed))
            self.assertTrue(build_i18n._po_has_charset(nocs_po))

    def test_compile_mo_file_fallback_preserves_msgctxt_and_plurals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            po_path = root / "complex.po"
            po_path.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
                'msgctxt "Menu"\nmsgid "Open"\nmsgstr "Mở trình đơn"\n\n'
                'msgctxt "Dialog"\nmsgid "Open"\nmsgstr "Mở hộp thoại"\n\n'
                'msgid "%d file"\nmsgid_plural "%d files"\n'
                'msgstr[0] "%d tệp"\nmsgstr[1] "%d các tệp"\n',
                encoding="utf-8",
            )
            mo_path = root / "complex.mo"
            catalog = build_i18n._parse_po(po_path, include_fuzzy=False)
            with mock.patch.object(build_i18n, "_find_msgfmt", return_value=None):
                build_i18n._compile_mo_file(po_path, mo_path, catalog)
            translations = gettext.GNUTranslations(io.BytesIO(mo_path.read_bytes()))
            self.assertEqual("Mở trình đơn", translations.pgettext("Menu", "Open"))
            self.assertEqual("Mở hộp thoại", translations.pgettext("Dialog", "Open"))
            self.assertEqual("%d tệp", translations.ngettext("%d file", "%d files", 1))
            self.assertEqual("%d các tệp", translations.ngettext("%d file", "%d files", 2))

    def test_percent_prose_markdownlint_code_fence_anchors_and_sanitization(self) -> None:
        for prose in ("At 50% a day", "50% d'économie", "100% o menos", "50%+a"):
            self.assertEqual(([], set(), set(), 0), build_i18n._get_interpolations(prose), prose)
        self.assertEqual(["% d"], build_i18n._get_interpolations("Value: % d")[0])
        self.assertEqual(["%s"], build_i18n._get_interpolations("100%s")[0])

        md_lint = (
            "# Title <!-- markdownlint-disable-line MD041 -->\n"
            "Text <!-- markdownlint-disable-line MD013 --> <!-- keep -->\n"
            "```markdown\n"
            "Example <!-- markdownlint-disable MD011 -->\n"
            "```\n"
        )
        cleaned_md = build_i18n._preprocess_markdown_text(md_lint)
        self.assertNotIn("MD041", cleaned_md)
        self.assertNotIn("MD013", cleaned_md)
        self.assertIn("<!-- keep -->", cleaned_md)
        self.assertIn("Example <!-- markdownlint-disable MD011 -->", cleaned_md)

        self.assertEqual("User Guide", build_i18n._get_title_from_markdown("# User Guide {#Top}\n"))
        anchor_html = build_i18n._fallback_markdown_to_html_body("## Installation {#Install}\n")
        self.assertIn('<h2 id="Install">Installation</h2>', anchor_html)

        if build_i18n._NH3_AVAILABLE and build_i18n.nh3 is not None:
            sanitized_body = build_i18n._generate_doc_html_body("<title>Spoof</title><p>Safe</p>")
            self.assertNotIn("<title>", sanitized_body)
            self.assertIn("<p>Safe</p>", sanitized_body)
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src_html = root / "readme.html"
                dst_md = root / "readme.md"
                src_html.write_text(
                    '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
                    "<title>Custom Title</title></head><body><p>Body</p></body></html>",
                    encoding="utf-8",
                )
                ok, _msg = build_i18n._convert_html_file_to_md(src_html, dst_md)
                self.assertTrue(ok)
                self.assertIn("<!-- title: Custom Title -->", dst_md.read_text(encoding="utf-8"))

    def test_inline_markdown_attr_escaping_ignored_script_style_and_unsafe_src(self) -> None:
        self.assertEqual(
            '<img src="img.png" alt="Use foo">',
            build_i18n._format_inline_markdown("![Use `foo`](img.png)"),
        )
        self.assertEqual(
            '<img src="img.png" alt="Press Ctrl">',
            build_i18n._format_inline_markdown("![Press <kbd>Ctrl</kbd>](img.png)"),
        )
        self.assertEqual(
            '<a href="https://example.com" title="Say &quot;hi&quot;">Click</a>',
            build_i18n._format_inline_markdown('[Click](https://example.com "Say `"hi"`")'),
        )
        self.assertEqual(
            '<a href="https://example.com">Use <code>code</code></a>',
            build_i18n._format_inline_markdown("[Use `code`](https://example.com)"),
        )

        md_no_style = _html_to_markdown("<style>body { color: red; }</style><script>alert(1)</script><p>Hello</p>")
        self.assertEqual("Hello\n", md_no_style)

        unsafe_img = build_i18n._check_html_tag_interpolations(
            '<img src="ok.png" alt="A">',
            '<img src="javascript:alert(1)" alt="A">',
        )
        self.assertTrue(any("unsafe <img> src scheme" in e for e in unsafe_img), unsafe_img)

    def test_po_extra_plural_msgctxt_interpolations_whitespace_obsolete_and_menu_eof(self) -> None:
        with temporary_po_file(
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgctxt "Menu"\nmsgid "Open %s"\nmsgstr "Mở %d"\n\n'
            'msgctxt "Dialog"\nmsgid "Open %s"\nmsgstr "Mở %s"\n\n'
            'msgid "1 file"\nmsgid_plural "%d files"\n'
            'msgstr[0] "1 tệp"\nmsgstr[1] "%s tệp"\n'
        ) as extra_po:
            checked_catalog = build_i18n._parse_po(extra_po, include_untranslated=True)
            extra_errs = build_i18n._check_po_extra_interpolations(extra_po, "vi", checked_catalog)
        self.assertTrue(any("'Menu'" in e for e in extra_errs), extra_errs)
        self.assertTrue(any("[plural 1]" in e for e in extra_errs), extra_errs)

        ws_obs = 'msgid "Keep"\nmsgstr "Giữ"\n   \n#~ msgid "Old"\n#~ msgstr "Cũ"\n'
        cleaned, removed = build_i18n._purge_obsolete_po_entries(ws_obs)
        self.assertEqual(1, removed)
        self.assertEqual('msgid "Keep"\nmsgstr "Giữ"\n', cleaned)

        with (
            mock.patch.object(build_i18n, "_addon_languages", return_value=["vi"]),
            mock.patch.object(build_i18n, "_addon_doc_languages", return_value=["vi"]),
            mock.patch("builtins.input", side_effect=EOFError),
            mock.patch("builtins.print"),
        ):
            self.assertIsNone(build_i18n._interactive_options(set(build_i18n.DEFAULT_UI_CHECKS)))

    def test_html5_mathml_validation_fenced_code_classes_and_extension_cache_guard(self) -> None:
        if build_i18n._LXML_AVAILABLE:
            html5_math = (
                '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>T</title></head>'
                "<body><main><section><details><summary>More</summary><p>Text</p></details>"
                '<figure><img src="a.png" alt="A"><figcaption>Cap</figcaption></figure>'
                '<math display="block"><mrow><msup><mi>x</mi><mn>2</mn></msup>'
                "<mphantom><mi>z</mi></mphantom></mrow></math></section></main></body></html>"
            )
            self.assertEqual([], build_i18n._check_html_content_with_lxml(html5_math, "html5.html"))
            bogus_errs = build_i18n._check_html_content_with_lxml(
                "<!DOCTYPE html><html><body><p><bogustag>x</bogustag></p></body></html>", "bogus.html"
            )
            self.assertTrue(any("bogustag" in err for err in bogus_errs), bogus_errs)
            mismatch_errs = build_i18n._check_html_content_with_lxml(
                "<!DOCTYPE html><html><body><section><p>Hi</section></p></body></html>", "mismatch.html"
            )
            self.assertTrue(mismatch_errs)

        if build_i18n._MARKDOWN_AVAILABLE and build_i18n._NH3_AVAILABLE:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src_md = root / "readme.md"
                out_html = root / "readme.html"
                rt_md = root / "roundtrip.md"
                src_md.write_text(
                    "# Math and Code\n\nFormula $x^2 + y^2$.\n\n```python\ndef f():\n\treturn 1\n```\n",
                    encoding="utf-8",
                )
                ok_html, msg_html = build_i18n._convert_md_file_to_html(src_md, out_html, "en")
                self.assertTrue(ok_html, msg_html)
                rendered_html = out_html.read_text(encoding="utf-8")
                self.assertIn('class="language-python"', rendered_html)
                self.assertNotIn('<span class="n">', rendered_html)

                ok_md, msg_md = build_i18n._convert_html_file_to_md(out_html, rt_md)
                self.assertTrue(ok_md, msg_md)
                active_exts = build_i18n._get_active_doc_markdown_extensions()
                expected_indent = "\t" if "pymdownx.superfences" in active_exts else "    "
                self.assertIn(f"```python\ndef f():\n{expected_indent}return 1\n```", rt_md.read_text(encoding="utf-8"))

                # Also verify standard built-in markdown extensions without optional fence extensions.
                with mock.patch.object(
                    build_i18n,
                    "_RESOLVED_DOC_MARKDOWN_EXTENSIONS",
                    ["markdown.extensions.extra", "markdown.extensions.toc"],
                ):
                    ok_basic_html, msg_basic_html = build_i18n._convert_md_file_to_html(src_md, out_html, "en")
                    self.assertTrue(ok_basic_html, msg_basic_html)
                    self.assertIn('class="language-python"', out_html.read_text(encoding="utf-8"))
                    ok_basic_md, msg_basic_md = build_i18n._convert_html_file_to_md(out_html, rt_md)
                    self.assertTrue(ok_basic_md, msg_basic_md)
                    self.assertIn("```python\ndef f():\n    return 1\n```", rt_md.read_text(encoding="utf-8"))

        with (
            mock.patch.object(build_i18n, "_RESOLVED_DOC_MARKDOWN_EXTENSIONS", None),
            mock.patch.object(build_i18n, "_MARKDOWN_AVAILABLE", False),
        ):
            self.assertEqual([], build_i18n._get_active_doc_markdown_extensions())
            self.assertIsNone(build_i18n._RESOLVED_DOC_MARKDOWN_EXTENSIONS)

    def test_fallback_markdown_block_order_html_parser_eof_table_flush_manifest_and_relative_skip(self) -> None:
        # 1. Fallback markdown flushes preceding list/dl before subsequent paragraph + list/quote.
        body_list = build_i18n._fallback_markdown_to_html_body("* Item 1\nPara\n* Item 2\n")
        self.assertLess(body_list.index("</ul>"), body_list.index("<p>Para</p>"))
        body_dl = build_i18n._fallback_markdown_to_html_body("Term\n: Def\nPara\n> Quote\n")
        self.assertLess(body_dl.index("</dl>"), body_dl.index("<p>Para</p>"))
        self.assertLess(body_dl.index("<p>Para</p>"), body_dl.index("<blockquote>"))

        # 2. HTMLParser subclasses call super().close() before flushing so EOF buffered text is kept.
        segs = build_i18n._extract_doc_segments("<p>A &amp")
        self.assertTrue(any("A &amp" in seg for _, seg in segs), segs)
        rebuilder = build_i18n._DocHtmlRebuilder({}, "en", False)
        rebuilder.feed("<p>A &amp")
        rebuilder.close()
        self.assertIn("A &amp", "".join(rebuilder.output))
        self.assertIn("A &amp", _html_to_markdown("<p>A &amp"))

        # 3. _DocHtmlToMarkdown flushes text before a top-level <table>.
        table_md = _html_to_markdown(
            "<ul><li>Intro before table<table><tr><th>A</th></tr><tr><td>1</td></tr></table></li></ul>"
        )
        self.assertIn("Intro before table", table_md)
        self.assertIn("| A |", table_md)

        # 4. _extract_manifest_field skips keys inside triple-quoted multiline values.
        manifest_text = 'version = 1.1\nchangelog = """\nversion = "9.9"\n"""\n'
        self.assertEqual("1.1", build_i18n._extract_manifest_field(manifest_text, "version"))
        manifest_before = 'description = """\nversion = 9.9\n"""\nversion = 2.0\n'
        self.assertEqual("2.0", build_i18n._extract_manifest_field(manifest_before, "version"))

        # 5. _translatable_source_messages checks SKIPPED_SOURCE_PARTS relative to source_dir only.
        with tempfile.TemporaryDirectory() as td:
            parent_named_skipped = Path(td) / "WasmTtsEngine" / "src"
            parent_named_skipped.mkdir(parents=True)
            (parent_named_skipped / "demo.py").write_text('msg = _("Hello from nested clone")\n', encoding="utf-8")
            (parent_named_skipped / "WasmTtsEngine").mkdir()
            (parent_named_skipped / "WasmTtsEngine" / "ignored.py").write_text(
                'msg = _("Should be skipped")\n', encoding="utf-8"
            )
            with (
                mock.patch.object(build_i18n, "TRANSLATABLE_SOURCE_DIRS", [parent_named_skipped]),
                mock.patch.object(build_i18n, "_manifest_values", return_value={}),
            ):
                messages = build_i18n._translatable_source_messages()
            self.assertIn("Hello from nested clone", messages)
            self.assertNotIn("Should be skipped", messages)

    def test_utf8_byte_escapes_strict_plurals_shadowed_ctx_html_and_allowlists(self) -> None:
        # 1. Octal and hex UTF-8 multi-byte escapes decode as UTF-8 instead of Latin-1 mojibake.
        self.assertEqual("café", build_i18n._decode_po_string(r'"caf\303\251"'))
        self.assertEqual("café", build_i18n._decode_po_string(r'"caf\xc3\xa9"'))
        with self.assertRaises(ValueError):
            build_i18n._decode_po_string(r'"\377"')

        # 2. Strict plural syntax validation & invalid charset detection match msgfmt.
        invalid_pos = (
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr "singular"\n',
            'msgid "1 item"\nmsgstr[0] "one"\n',
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr[0] "one"\nmsgstr[2] "many"\n',
            'msgid "1 item"\nmsgstr "one"\nmsgid_plural "%d items"\n',
        )
        for bad_po in invalid_pos:
            with self.subTest(bad_po=bad_po), temporary_po_file(bad_po) as po_path:
                errs = build_i18n._check_po_syntax_fallback(po_path)
                self.assertTrue(errs, f"Expected syntax error for {bad_po!r}")

        with temporary_po_file('msgid ""\nmsgstr "Content-Type: text/plain; charset=NOT_A_CHARSET\\n"\n') as po_path:
            charset_errs = build_i18n._check_po_syntax_fallback(po_path)
            self.assertTrue(any("unknown PO header charset" in e for e in charset_errs), charset_errs)

        # 3. Plural entries are included iff msgstr[0] is non-empty.
        partial_plural_po = (
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr[0] "1 mục"\nmsgstr[1] ""\n\n'
            'msgid "1 box"\nmsgid_plural "%d boxes"\nmsgstr[0] ""\nmsgstr[1] "%d hộp"\n'
        )
        with temporary_po_file(partial_plural_po) as po_path:
            mo_catalog = build_i18n._build_mo_catalog_from_po(po_path)
            self.assertEqual("1 mục\x00", mo_catalog.get("1 item\x00%d items"))
            self.assertNotIn("1 box\x00%d boxes", mo_catalog)

        # 4. Contextual msgctxt entry must not overwrite an uncontextualized entry, and extra check catches both.
        shadowed_po = (
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgid "Open %s"\nmsgstr "Mở %s"\n\n'
            'msgctxt "menu"\nmsgid "Open %s"\nmsgstr "Mở %d"\n'
        )
        with temporary_po_file(shadowed_po) as po_path:
            all_entries, compiled_entries, _fuzzy = build_i18n._parse_po_details(po_path)
            self.assertEqual("Mở %s", all_entries["Open %s"])
            self.assertEqual("Mở %s", compiled_entries["Open %s"])
            self.assertEqual("Mở %s", build_i18n._parse_po(po_path)["Open %s"])
            extra_errs = build_i18n._check_po_extra_interpolations(po_path, "vi", all_entries)
            self.assertTrue(extra_errs)

        # 5. Omitted </li> / </p> end tags and table cell style="text-align: ..." survive HTML->Markdown conversion.
        list_md = _html_to_markdown("<ul><li>First<li>Second</ul>")
        self.assertIn("* First", list_md)
        self.assertIn("* Second", list_md)
        p_li_md = _html_to_markdown("<ul><li><p>Alpha<li><p>Beta</ul>")
        self.assertIn("Alpha", p_li_md)
        self.assertIn("Beta", p_li_md)
        with tempfile.TemporaryDirectory() as td:
            html_file = Path(td) / "align.html"
            md_file = Path(td) / "align.md"
            html_file.write_text(
                '<!DOCTYPE html><html><head><meta charset="UTF-8"><title>T</title></head>'
                '<body><table><tr><th style="text-align: right">Num</th></tr><tr><td>1</td></tr></table></body></html>',
                encoding="utf-8",
            )
            ok, msg = build_i18n._convert_html_file_to_md(html_file, md_file)
            self.assertTrue(ok, msg)
            self.assertIn("---:", md_file.read_text(encoding="utf-8"))

        # 6. HTML5/MathML allowlists include hgroup/rtc/menclose/mpadded/mstyle.
        for tag in ("hgroup", "rtc", "menclose", "mpadded", "mstyle"):
            self.assertIn(tag, build_i18n._LXML_ALLOWED_HTML5_AND_MATHML_TAGS)
        for mtag in ("menclose", "mpadded", "mstyle"):
            self.assertIn(mtag, build_i18n._DOC_MATHML_TAGS)

        # 7. Unsafe href schemes on non-<a> elements are rejected.
        alerts = build_i18n._check_html_tag_interpolations(
            '<area href="https://example.com">',
            '<area href="javascript:alert(1)">',
        )
        self.assertTrue(any("unsafe <area> href scheme" in a for a in alerts), alerts)

    def test_po_strict_grammar_msgmerge_revival_formats_markdown_and_rtl_guards(self) -> None:
        # 1. Bare PO keywords and comments inside incomplete entries raise ValueError; blank line preserves #, fuzzy.
        for bad_po in (
            'msgid\nmsgstr "x"\n',
            'msgid "A"\n# mid-entry comment\nmsgstr "B"\n',
            'msgctxt\nmsgid "A"\nmsgstr "B"\n',
        ):
            with self.subTest(bad_po=bad_po), temporary_po_file(bad_po) as po_path, self.assertRaises(ValueError):
                build_i18n._iter_po_full_records(po_path)

        with temporary_po_file('#, fuzzy\n\nmsgid "BlankFuzzy"\nmsgstr "Mo"\n') as fuzzy_blank_po:
            self.assertEqual({"BlankFuzzy"}, build_i18n._po_fuzzy_msgids(fuzzy_blank_po))

        # 2. Shadowed msgctxt fuzzy flag is captured and untranslated uncontextualized msgid clears prior msgctxt.
        ctx_po_text = (
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgctxt "menu"\nmsgid "Open"\nmsgstr "Mở menu"\n\n'
            'msgid "Open"\nmsgstr ""\n\n'
            'msgid "Close"\nmsgstr "Đóng"\n\n'
            '#, fuzzy\nmsgctxt "menu"\nmsgid "Close"\nmsgstr "Đóng menu"\n'
        )
        with temporary_po_file(ctx_po_text) as ctx_po:
            all_e, compiled_e, fuzzy_ids = build_i18n._parse_po_details(ctx_po)
            self.assertEqual("", all_e["Open"])
            self.assertNotIn("Open", compiled_e)
            self.assertIn("Close", fuzzy_ids)
            self.assertEqual("Đóng", compiled_e["Close"])

        # 3. _check_po_syntax_fallback validates newline parity and _compile_mo rewrites non-UTF-8 charset.
        with temporary_po_file(
            'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Hello\\n"\nmsgstr "Chào"\n'
        ) as nl_po:
            nl_errs = build_i18n._check_po_syntax_fallback(nl_po)
            self.assertTrue(any("trailing newline mismatch" in e for e in nl_errs), nl_errs)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            latin_mo = root / "latin.mo"
            build_i18n._compile_mo(
                {"": "Content-Type: text/plain; charset=ISO-8859-1\n", "Hi": "Chào"},
                latin_mo,
            )
            tr = gettext.GNUTranslations(io.BytesIO(latin_mo.read_bytes()))
            self.assertEqual("Chào", tr.gettext("Hi"))
            self.assertIn("charset=UTF-8", tr.gettext(""))

            # 4. _run_msgmerge pre-purges #~ entries so reviving a removed msgid never copies old #~ msgstr.
            po_in = root / "vi.po"
            pot_in = root / "nvda.pot"
            po_out = root / "out.po"
            po_in.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n#~ msgid "Revived"\n#~ msgstr "Cũ"\n',
                encoding="utf-8",
            )
            pot_in.write_text(
                'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Revived"\nmsgstr ""\n',
                encoding="utf-8",
            )
            seen_merge_input: list[str] = []

            def spy_msgmerge(cmd: list[str], **_kw: object) -> mock.MagicMock:
                out_idx = cmd.index("--output-file") + 1
                seen_merge_input.append(Path(cmd[out_idx + 1]).read_text(encoding="utf-8"))
                Path(cmd[out_idx]).write_text(pot_in.read_text(encoding="utf-8"), encoding="utf-8")
                return mock.MagicMock(returncode=0, stdout="", stderr="")

            with mock.patch("subprocess.run", side_effect=spy_msgmerge):
                removed = build_i18n._run_msgmerge(Path("msgmerge"), po_in, pot_in, po_out, "vi")
            self.assertEqual(1, removed)
            self.assertEqual(1, len(seen_merge_input))
            self.assertNotIn("#~", seen_merge_input[0])

            # 5. _resolve_target_directories rejects leading/trailing dots.
            for bad_dot in (".fr", "fr."):
                targets, errs = build_i18n._resolve_target_directories([bad_dot], root, "locale", "en")
                self.assertEqual([], targets)
                self.assertTrue(errs, bad_dot)

        # 6. Format interpolation checks: %dMB, stray %, invalid !x conversion, .attr mismatch, invalid format spec.
        self.assertEqual(["%d", "%d"], build_i18n._get_interpolations("Saved %dMB in %ds")[0])
        self.assertTrue(
            any("unescaped '%'" in a for a in build_i18n._check_format_interpolations("Progress: %d%%", "Tiến độ: %d%"))
        )
        self.assertTrue(
            any("malformed brace" in a for a in build_i18n._check_format_interpolations("Hi {name}", "Chào {name!x}"))
        )
        self.assertTrue(
            any(
                "missing brace" in a
                for a in build_i18n._check_format_interpolations("User {u.name}", "Người dùng {u.id}")
            )
        )
        self.assertTrue(
            any(
                "invalid brace format specifier" in a
                for a in build_i18n._check_format_interpolations("Val {n:02d}", "Giá trị {n:badspec}")
            )
        )

        # 7. _DocHtmlToMarkdown: <blockquote> inside <li> has single '>' after bullet; <a> inside <code> keeps link_stack.
        bq_li_md = _html_to_markdown("<ul><li><blockquote><p>Quoted</p></blockquote></li></ul>")
        self.assertIn("* > Quoted", bq_li_md)
        self.assertNotIn("> * >", bq_li_md)

        link_code_md = _html_to_markdown(
            '<p><a href="https://outer.example"><code><a href="https://inner.example">x</a></code></a></p>'
        )
        self.assertIn("https://outer.example", link_code_md)

        unsafe_md = _html_to_markdown('<p><a href="javascript:alert(1)">Bad</a><img alt="A" src="javascript:x"></p>')
        self.assertNotIn("javascript:", unsafe_md)

        # 8. Fallback Markdown->HTML preserves hard breaks (  \n) and dedents indented code blocks.
        hb_html = build_i18n._fallback_markdown_to_html_body("Line 1  \nLine 2\n")
        self.assertIn("<p>Line 1<br>Line 2</p>", hb_html)
        ind_code_html = build_i18n._fallback_markdown_to_html_body("* item\n\n  ```python\n  x = 1\n  ```\n")
        self.assertIn('<pre><code class="language-python">x = 1</code></pre>', ind_code_html)

        # 9. --build-ui --checks all still checks RTL dir="rtl" because UI build does not rebuild docs.
        with temporary_doc_tree(
            build_i18n,
            lang="ar",
            po_text='msgid ""\nmsgstr ""\n',
            html_text="<html><body><p>No RTL</p></body></html>",
            locale_po_text='msgid ""\nmsgstr ""\n',
            manifest_text="summary = Test\n",
            patch_en_path=False,
        ) as env:
            ui_build_errs = build_i18n._check_language_files(
                env.locale_lang_dir,
                checks={build_i18n.CHECK_DOCS},
                check_only=False,
            )
            self.assertTrue(any('missing dir="rtl"' in e for e in ui_build_errs), ui_build_errs)

    def test_po_security_plural_markdown_and_cli_regressions(self) -> None:
        # 1. Invalid UTF-8 bytes in PO do not crash _read_po_header_block and are reported by _check_po_syntax.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_utf8 = root / "bad_utf8.po"
            bad_utf8.write_bytes(b'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n\xff\xfe')
            self.assertIsNone(build_i18n._read_po_header_block(bad_utf8))
            utf8_errs = build_i18n._check_po_syntax(bad_utf8, msgfmt_path=None)
            self.assertTrue(any("not valid UTF-8" in e for e in utf8_errs), utf8_errs)

            # 2. Non-UTF-8 charset (latin-1) is rejected; Plural-Forms expression and count mismatch are caught.
            latin_po = root / "latin.po"
            latin_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=ISO-8859-1\\n"\n\nmsgid "Hi"\nmsgstr "Hola"\n',
                encoding="utf-8",
            )
            latin_errs = build_i18n._check_po_syntax(latin_po)
            self.assertTrue(any("expected UTF-8" in e for e in latin_errs), latin_errs)

            bad_plural_po = root / "bad_plural.po"
            bad_plural_po.write_text(
                'msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n\n'
                'msgid "1 item"\nmsgid_plural "%d items"\nmsgstr[0] "1 mục"\n',
                encoding="utf-8",
            )
            plural_errs = build_i18n._check_po_syntax_fallback(bad_plural_po)
            self.assertTrue(any("expected 2" in e for e in plural_errs), plural_errs)

            # 3. Same-line adjacent strings and spaced plural msgstr [ 0 ] parse cleanly.
            spaced_po = root / "spaced.po"
            spaced_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "one" " item"\nmsgid_plural "%d items"\nmsgstr [ 0 ] "1"\nmsgstr [ 1 ] "%d"\n',
                encoding="utf-8",
            )
            recs = build_i18n._iter_po_full_records(spaced_po)
            self.assertEqual("one item", recs[1].msgid)
            self.assertEqual(("1", "%d"), recs[1].plural_msgstrs)

            # 4. msgctxt with empty msgid does not clobber header and is tracked if fuzzy.
            ctx_empty_po = root / "ctx_empty.po"
            ctx_empty_po.write_text(
                'msgid ""\nmsgstr "Language: vi\\n"\n\n#, fuzzy\nmsgctxt "ctx"\nmsgid ""\nmsgstr "override"\n',
                encoding="utf-8",
            )
            all_e, _comp_e, fuzzy_e = build_i18n._parse_po_details(ctx_empty_po)
            self.assertEqual("Language: vi\n", all_e[""])
            self.assertIn("", fuzzy_e)

            # 5. _compile_mo_file does not swallow ValueError from malformed PO on fallback.
            malformed_po = root / "malformed.po"
            malformed_po.write_text('msgid "Only"\n', encoding="utf-8")
            with (
                mock.patch.object(build_i18n, "_find_msgfmt", return_value=None),
                self.assertRaises(ValueError),
            ):
                build_i18n._compile_mo_file(malformed_po, root / "out.mo", {})

        # 6. HTMLParser closes attribute-hidden comment bypass & abrupt comments; UI strings allow <language>.
        xss_alerts = build_i18n._check_html_tag_interpolations(
            "<span>Hi</span>",
            '<span title="<!--"><script>alert(1)</script><!--">',
        )
        self.assertTrue(any("<script>" in a for a in xss_alerts), xss_alerts)
        abrupt_alerts = build_i18n._check_html_tag_interpolations("<p>Hi</p>", "<p><!-- bad --!><script>x</script></p>")
        self.assertTrue(any("<script>" in a for a in abrupt_alerts), abrupt_alerts)
        self.assertEqual(
            [],
            build_i18n._check_string_interpolations("Choose <language>", "Chọn <language>", "ui", "vi"),
        )

        # 7. Brace format type mismatch & Python 3.14 post-precision grouping.
        self.assertEqual([], build_i18n._check_format_interpolations("{val:.6_f}", "{val:.6_f}"))
        self.assertTrue(
            any(
                "incompatible brace format specifier" in a
                for a in build_i18n._check_format_interpolations("Hello {name}", "Chào {name:d}")
            )
        )
        self.assertTrue(
            any(
                "incompatible brace format specifier" in a
                for a in build_i18n._check_format_interpolations("{pct:.1f}%", "{pct:d}%")
            )
        )

        # 8. _DocHtmlToMarkdown: <blockquote><ul><li><p> single '>', emphasis whitespace hoist, link <url>, pipe escape.
        bq_list_md = _html_to_markdown("<blockquote><ul><li><p>Item</p></li></ul></blockquote>")
        self.assertIn("> * Item", bq_list_md)
        self.assertNotIn("> >", bq_list_md)
        emph_md = _html_to_markdown("<p>a<strong> hello </strong>b</p>")
        self.assertIn("a **hello** b", emph_md)
        heading_md = _html_to_markdown("<h2>Line 1\nLine 2</h2>")
        self.assertIn("## Line 1 Line 2", heading_md)
        link_md = _html_to_markdown('<p><a href="https://example.com/a (1).html">Doc</a></p>')
        self.assertIn("[Doc](<https://example.com/a (1).html>)", link_md)
        self.assertEqual(r"a\\\|b", build_i18n._escape_table_cell_pipes(r"a\|b"))

        # 9. _get_title_from_markdown skips multi-line HTML comments; fallback renders nested blockquotes & escaped punctuation.
        self.assertEqual(
            "Real Title",
            build_i18n._get_title_from_markdown("<!--\n# Fake Title\n-->\n# Real Title\n"),
        )
        fb_html = build_i18n._fallback_markdown_to_html_body(
            "> * Quoted item\n\n\\*literal\\* and [link [1]](https://example.com)\n\nTerm\n\n:   Def\n"
        )
        self.assertIn("<blockquote>", fb_html)
        self.assertIn("<ul>", fb_html)
        self.assertIn("*literal*", fb_html)
        self.assertNotIn("<em>literal</em>", fb_html)
        self.assertIn('<a href="https://example.com">link [1]</a>', fb_html)
        self.assertIn("<dt>Term</dt>", fb_html)
        self.assertIn("<dd>Def</dd>", fb_html)

        # 10. _build_doc_from_po rejects disallowed <script> markup injected via PO.
        with temporary_doc_tree(
            build_i18n,
            en_html="<!DOCTYPE html><html><body><p>Hello</p></body></html>",
            lang="vi",
            po_text='msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgid "Hello"\nmsgstr "<script>alert(1)</script>"\n',
        ) as env:
            ok, msg = build_i18n._build_doc_from_po("vi", env.lang_dir / "readme.po", env.lang_dir / "readme.html")
            self.assertFalse(ok)
            self.assertIn("disallowed HTML markup", msg)

        # 11. Content-Type charset parsing, portable UTF-8 check, Plural-Forms runtime validation,
        #     indented/orphan obsolete purging, extra unsafe HTML attributes, and blockquote <pre>.
        self.assertEqual(
            "UTF-8",
            build_i18n._po_header_charset("X-Note: charset=latin-1\nContent-Type: text/plain; charset=UTF-8\n"),
        )
        self.assertIsNone(build_i18n._po_header_charset("X-Note: charset=UTF-8\n"))
        self.assertTrue(build_i18n._po_charset_is_utf8("UTF-8"))
        self.assertTrue(build_i18n._po_charset_is_utf8("utf-8"))
        self.assertFalse(build_i18n._po_charset_is_utf8("utf8"))
        self.assertFalse(build_i18n._po_charset_is_utf8("utf_8"))
        self.assertTrue(
            build_i18n._validate_po_header_charset(Path("x.po"), "Content-Type: text/plain; charset=utf8\n")
        )
        self.assertTrue(
            build_i18n._validate_po_plural_forms(Path("x.po"), "Plural-Forms: nplurals=2; plural=(n % 0);\n")[1]
        )
        self.assertTrue(build_i18n._validate_po_plural_forms(Path("x.po"), "Plural-Forms: nplurals=2; plural=2;\n")[1])
        cleaned_obs, obs_count = build_i18n._purge_obsolete_po_entries(
            'msgid "Keep"\nmsgstr "Giu"\n\n  #~ msgid "Old"\n  #~ msgstr "Cu"\n\n#~ "orphan"\n'
        )
        self.assertEqual(1, obs_count)
        self.assertNotIn("#~", cleaned_obs)
        self.assertTrue(build_i18n._check_html_security_alerts('<iframe srcdoc="<p>x</p>"></iframe>'))
        self.assertTrue(build_i18n._check_html_security_alerts('<svg><a xlink:href="javascript:alert(1)">x</a></svg>'))
        self.assertTrue(build_i18n._check_html_security_alerts('<video poster="javascript:alert(1)"></video>'))
        bq_pre = build_i18n._fallback_markdown_to_html_body("> ```\n> line1\n> line2\n> ```\n")
        self.assertIn("<pre><code>line1\nline2</code></pre>", bq_pre)
        merged_hdr = "\n".join(build_i18n._merge_po_header(": stray\nLanguage: vi\n", language="vi"))
        self.assertNotIn('": stray\\n"', merged_hdr)
        self.assertTrue(
            build_i18n._MSGMERGE_CHARSET_ERROR_RE.search("bộ ký tự hiện có “utf8” không phải tên bộ ký tự khả chuyển")
        )

    def test_full_doc_security_headers_plurals_manifest_and_markdown_hardening(self) -> None:
        # 1. Full-document HTML security catches <script>/<meta http-equiv>/body <meta> and unmatched segments,
        #    while permitting benign <meta charset>/<meta name="viewport"> in <head>.
        benign_doc = (
            '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Doc</title></head><body><p>Hello</p></body></html>"
        )
        self.assertEqual([], build_i18n._check_doc_html_security(benign_doc, "readme.html"))
        for bad_doc, marker in (
            (
                "<!DOCTYPE html><html><head><script>alert(1)</script></head><body><p>Hello</p></body></html>",
                "<script>",
            ),
            (
                '<!DOCTYPE html><html><head><meta http-equiv="refresh" content="0;url=https://evil"></head>'
                "<body><p>Hello</p></body></html>",
                "<meta>",
            ),
            (
                '<!DOCTYPE html><html><head><meta charset="UTF-8"></head>'
                '<body><meta charset="UTF-8"><p>Hello</p></body></html>',
                "<meta>",
            ),
        ):
            sec_errs = build_i18n._check_doc_html_security(bad_doc, "readme.html")
            self.assertTrue(any(marker in e for e in sec_errs), sec_errs)

        unmatched_errs = build_i18n._check_doc_segments(
            "vi",
            ["Hello"],
            ["Xin chào", "Extra <script>alert(1)</script>"],
            "readme.html",
            {build_i18n.CHECK_PLACEHOLDERS},
        )
        self.assertTrue(any("<script>" in e for e in unmatched_errs), unmatched_errs)

        # Even with --checks docs on build (check_only=False), <script> in readme.po is blocked.
        with temporary_doc_tree(
            build_i18n,
            en_html=benign_doc,
            lang="vi",
            po_text='msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
            'msgid "Doc"\nmsgstr "Doc"\n\nmsgid "Hello"\nmsgstr "Xin chào <script>alert(1)</script>"\n',
        ):
            build_errs = build_i18n._check_doc_language("vi", checks={build_i18n.CHECK_DOCS}, check_only=False)
            self.assertTrue(any("HTML security issue" in e for e in build_errs), build_errs)

        # 2. Duplicate Content-Type / Plural-Forms, trailing Content-Type params, and x-charset= boundary.
        self.assertTrue(
            any(
                "duplicate Content-Type" in e
                for e in build_i18n._validate_po_header_charset(
                    Path("x.po"),
                    "Content-Type: text/plain; charset=UTF-8\nContent-Type: text/plain; charset=latin-1\n",
                )
            )
        )
        self.assertTrue(
            any(
                "trailing parameter" in e
                for e in build_i18n._validate_po_header_charset(
                    Path("x.po"),
                    "Content-Type: text/plain; charset=UTF-8; extra=1\n",
                )
            )
        )
        self.assertTrue(
            any(
                "duplicate Plural-Forms" in e
                for e in build_i18n._validate_po_plural_forms(
                    Path("x.po"),
                    "Plural-Forms: nplurals=2; plural=(n != 1);\nPlural-Forms: nplurals=1; plural=0;\n",
                )[1]
            )
        )
        self.assertIsNone(build_i18n._po_header_charset("Content-Type: text/plain; x-charset=latin-1\n"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mo_path = root / "test.mo"
            build_i18n._compile_mo(
                {
                    "": (
                        "Content-Type: text/plain; x-charset=keep; charset=ISO-8859-1\n"
                        "Content-Type: text/plain; charset=ISO-8859-1\n"
                    ),
                    "Hi": "Chào",
                },
                mo_path,
            )
            mo_bytes = mo_path.read_bytes()
            self.assertIn(b"x-charset=keep; charset=UTF-8", mo_bytes)
            self.assertNotIn(b"ISO-8859-1", mo_bytes)

            # 3. Rollback in _merge_po_from_template deletes temp file before removing newly created dir.
            new_po_dir = root / "locale" / "zz" / "LC_MESSAGES"
            new_po = new_po_dir / "nvda.po"
            pot_path = root / "nvda.pot"
            pot_path.write_text('msgid ""\nmsgstr ""\n"Language: \\n"\n\nmsgid "Hi"\nmsgstr ""\n', encoding="utf-8")
            with (
                mock.patch.object(build_i18n, "_verify_merged_po", side_effect=RuntimeError("boom")),
                self.assertRaisesRegex(RuntimeError, "boom"),
            ):
                build_i18n._merge_po_from_template(
                    po_path=new_po,
                    pot_path=pot_path,
                    language="zz",
                    msgmerge_path=None,
                    ensure_pot=lambda: pot_path,
                    build_entries=lambda: [("Hi", [])],
                    default_comments=["# test"],
                    init_prefix=".init-",
                    update_prefix=".upd-",
                    category="UI",
                    string_type="strings",
                )
            self.assertFalse((root / "locale" / "zz").exists())

            # 4. Missing Plural-Forms header with plural entry rejected; plural entry before header checked in fallback.
            no_pf_po = root / "no_pf.po"
            no_pf_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "1 item"\nmsgid_plural "{count} items"\nmsgstr[0] "{count} mục"\n',
                encoding="utf-8",
            )
            self.assertTrue(
                any("requires a Plural-Forms header" in e for e in build_i18n._check_po_syntax_fallback(no_pf_po))
            )
            before_hdr_po = root / "before_hdr.po"
            before_hdr_po.write_text(
                'msgid "1 item"\nmsgid_plural "{count} items"\nmsgstr[0] "1"\nmsgstr[1] "2"\nmsgstr[2] "3"\n\n'
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n',
                encoding="utf-8",
            )
            self.assertTrue(
                any("has 3 forms, expected 2" in e for e in build_i18n._check_po_syntax_fallback(before_hdr_po))
            )

            # 5. nplurals=1 and Slavic msgstr[0] accept msgid_plural placeholders; empty msgstr[1] fails CHECK_UI.
            vi_plural_po = root / "vi_plural.po"
            vi_plural_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=1; plural=0;\\n"\n\n'
                'msgid "1 item"\nmsgid_plural "{count} items"\nmsgstr[0] "{count} mục"\n',
                encoding="utf-8",
            )
            vi_all, vi_comp, _ = build_i18n._parse_po_details(vi_plural_po)
            self.assertEqual(
                [],
                build_i18n._check_catalog(
                    Path("vi"),
                    vi_all,
                    {build_i18n.CHECK_UI, build_i18n.CHECK_PLACEHOLDERS},
                    required_messages={"1 item": ["a.py:1"]},
                    compiled_catalog=vi_comp,
                    po_path=vi_plural_po,
                ),
            )
            ru_empty_p1_po = root / "ru_plural.po"
            ru_empty_p1_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n'
                '"Plural-Forms: nplurals=2; plural=(n%10==1 && n%100!=11 ? 0 : 1);\\n"\n\n'
                'msgid "1 item"\nmsgid_plural "{count} items"\nmsgstr[0] "{count} элемент"\nmsgstr[1] ""\n',
                encoding="utf-8",
            )
            ru_all, ru_comp, _ = build_i18n._parse_po_details(ru_empty_p1_po)
            ru_errs = build_i18n._check_catalog(
                Path("ru"),
                ru_all,
                {build_i18n.CHECK_UI, build_i18n.CHECK_PLACEHOLDERS},
                required_messages={"1 item": ["a.py:1"]},
                compiled_catalog=ru_comp,
                po_path=ru_empty_p1_po,
            )
            self.assertTrue(any("missing plural translation msgstr[1]" in e for e in ru_errs), ru_errs)
            self.assertFalse(any("placeholder mismatch" in e for e in ru_errs), ru_errs)

            # 6. Fuzzy UI and doc entries fail CHECK_UI / CHECK_DOCS even when CHECK_FUZZY is disabled.
            fuzzy_po = root / "fuzzy.po"
            fuzzy_po.write_text(
                'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                '#, fuzzy\nmsgid "Hello"\nmsgstr "Xin chào"\n',
                encoding="utf-8",
            )
            f_all, f_comp, _ = build_i18n._parse_po_details(fuzzy_po)
            f_errs = build_i18n._check_catalog(
                Path("vi"),
                f_all,
                {build_i18n.CHECK_UI},
                required_messages={"Hello": ["a.py:1"]},
                compiled_catalog=f_comp,
                po_path=fuzzy_po,
            )
            self.assertTrue(any("missing translation for 'Hello'" in e for e in f_errs), f_errs)
            with temporary_doc_tree(
                build_i18n,
                en_html="<p>Hello</p>",
                lang="vi",
                po_text='msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                '#, fuzzy\nmsgid "Hello"\nmsgstr "Xin chào"\n',
            ):
                doc_fuzzy_errs = build_i18n._check_doc_language("vi", checks={build_i18n.CHECK_DOCS})
                self.assertTrue(any("untranslated documentation string" in e for e in doc_fuzzy_errs), doc_fuzzy_errs)

        # 7. _decode_po_string consumes all contiguous \x hex digits, rejects >0xFF, and rejects embedded NUL bytes.
        self.assertEqual("a\x0b", build_i18n._decode_po_string(r'"a\x00b"'))
        with self.assertRaisesRegex(ValueError, "hex escape out of range"):
            build_i18n._decode_po_string(r'"\x123"')
        with self.assertRaisesRegex(ValueError, "embedded NUL"):
            build_i18n._decode_po_string(r'"a\x00z"')
        with self.assertRaisesRegex(ValueError, "embedded NUL"):
            build_i18n._decode_po_string(r'"a\0z"')

        # 8. _extract_manifest_field handles inline comment quotes and stops at [section] headers.
        ini_text = 'summary = "Google TTS" # note about "quotes"\n[section]\nsummary = "shadow"\nother = "inside"\n'
        self.assertEqual("Google TTS", build_i18n._extract_manifest_field(ini_text, "summary"))
        self.assertIsNone(build_i18n._extract_manifest_field(ini_text, "other"))

        # 9. _quote_manifest_value handles """ + trailing ' cleanly and rejects both """ and '''.
        quoted_single_end = build_i18n._quote_manifest_value('uses """ and ends with \'')
        self.assertEqual(
            'uses """ and ends with \'\n', build_i18n._extract_manifest_field(f"k = {quoted_single_end}", "k")
        )
        with self.assertRaises(ValueError):
            build_i18n._quote_manifest_value("has \"\"\" and '''")

        # 10. Fallback Markdown: nested emphasis, blockquote trailing two-space <br>, and list fenced code block.
        self.assertEqual("<strong>foo <em>bar</em></strong>", build_i18n._format_plain_inline("**foo *bar***"))
        self.assertEqual("<strong><em>foo</em> bar</strong>", build_i18n._format_plain_inline("***foo* bar**"))
        self.assertEqual("<strong>foo <em>bar</em></strong>", build_i18n._format_plain_inline("__foo _bar___"))
        self.assertEqual("****", build_i18n._format_plain_inline("****"))
        bq_br = build_i18n._fallback_markdown_to_html_body("> line one  \n> line two\n")
        self.assertIn("<p>line one<br>line two</p>", bq_br)
        list_code = build_i18n._fallback_markdown_to_html_body("* First\n\n  ```python\n  x = 1\n  ```\n\n* Second\n")
        self.assertEqual(1, list_code.count("<ul>"))
        self.assertIn('<pre><code class="language-python">x = 1</code></pre>', list_code)

        # 11. _brace_presentation_family distinguishes numeric-only flags from string-valid fill+align.
        for num_spec in ("05", "+", " 5", ",", "_", "=5", "#"):
            self.assertEqual("num", build_i18n._brace_presentation_family(num_spec, None), num_spec)
        self.assertEqual("any", build_i18n._brace_presentation_family("0>5", None))
        self.assertEqual("invalid_str_conv", build_i18n._brace_presentation_family("05", "s"))
        self.assertEqual("str", build_i18n._brace_presentation_family("0>5", "s"))


if __name__ == "__main__":
    unittest.main()
