import time
import unittest

from matrix_markdown import render


class MatrixMarkdownTests(unittest.TestCase):
    def assertRender(self, source, body, formatted):
        self.assertEqual(render(source), (body, formatted))

    def test_plain_text_is_byte_preserving_and_has_no_formatted_body(self):
        for source in (
            "обычный текст\nбез разметки",
            "не **закрыто и `код тоже",
            "snake_case_name остаётся snake_case_name",
            "<b>raw HTML</b> сам по себе не Markdown",
            "a  b\r\nсохрани CRLF в обычном fallback",
        ):
            with self.subTest(source=source):
                self.assertEqual(render(source), (source, None))

    def test_inline_markup_and_readable_fallback(self):
        self.assertRender(
            "**жирный** *курсив* ~~старая~~ `x < y`",
            "жирный курсив старая x < y",
            "<p><strong>жирный</strong> <em>курсив</em> <del>старая</del> "
            "<code>x &lt; y</code></p>",
        )

    def test_nested_inline_markup(self):
        self.assertRender(
            "**жирный и *курсивный***",
            "жирный и курсивный",
            "<p><strong>жирный и <em>курсивный</em></strong></p>",
        )
        self.assertRender(
            "*italic **bold** more*",
            "italic bold more",
            "<p><em>italic <strong>bold</strong> more</em></p>",
        )
        self.assertRender(
            "*italic **bold***",
            "italic bold",
            "<p><em>italic <strong>bold</strong></em></p>",
        )

    def test_terminal_runs_without_nested_opener_leave_extra_markers_literal(self):
        self.assertRender("**a***", "a*", "<p><strong>a</strong>*</p>")
        self.assertRender("*a***", "a**", "<p><em>a</em>**</p>")

    def test_triple_markers_nest_emphasis_inside_strong(self):
        for marker in ("*", "_"):
            with self.subTest(marker=marker):
                self.assertRender(
                    marker * 3 + "both" + marker * 3,
                    "both",
                    "<p><strong><em>both</em></strong></p>",
                )

    def test_even_long_runs_nest_strong_pairs(self):
        for marker in ("*", "_"):
            for pairs in (2, 3):
                with self.subTest(marker=marker, pairs=pairs):
                    self.assertRender(
                        marker * (pairs * 2) + "both" + marker * (pairs * 2),
                        "both",
                        "<p>" + "<strong>" * pairs + "both"
                        + "</strong>" * pairs + "</p>",
                    )

    def test_code_span_paired_marker_cannot_close_outer_emphasis(self):
        self.assertRender(
            "**a `**`***",
            "a ***",
            "<p><strong>a <code>**</code></strong>*</p>",
        )

    def test_link_paired_markers_cannot_close_outer_emphasis(self):
        self.assertRender(
            "**a [x](https://e/**)***",
            "a x (https://e/**)*",
            '<p><strong>a <a href="https://e/**">x</a></strong>*</p>',
        )
        self.assertRender(
            "**a [**](https://e/)***",
            "a ** (https://e/)*",
            '<p><strong>a <a href="https://e/">**</a></strong>*</p>',
        )

    def test_backslash_escape_removes_markup_power(self):
        self.assertRender(r"\*\*не жирный\*\*", "**не жирный**", "<p>**не жирный**</p>")

    def test_inline_code_does_not_parse_inner_markup(self):
        self.assertRender(
            "`**code**` и **text**",
            "**code** и text",
            "<p><code>**code**</code> и <strong>text</strong></p>",
        )

    def test_code_span_marker_does_not_change_odd_run_closing(self):
        self.assertRender(
            "**a `*`***",
            "a **",
            "<p><strong>a <code>*</code></strong>*</p>",
        )

    def test_link_markers_do_not_change_outer_odd_run_closing(self):
        for label, destination in (
            ("*", "https://example.org"),
            ("x", "https://example.org/*"),
        ):
            with self.subTest(label=label, destination=destination):
                body, formatted = render(f"**a [{label}]({destination})***")
                self.assertTrue(formatted.endswith("</strong>*</p>"))
                self.assertEqual(formatted.count("<strong>"), 1)
                self.assertIn(f'href="{destination}"', formatted)
                self.assertTrue(body.endswith("*"))

    def test_fenced_code_escapes_html_and_preserves_language(self):
        self.assertRender(
            '```python\nprint("<x>&")\n```',
            'print("<x>&")',
            '<pre><code class="language-python">print(&quot;&lt;x&gt;&amp;&quot;)</code></pre>',
        )

    def test_fence_language_cannot_inject_an_attribute(self):
        body, formatted = render('```python" onmouseover="x\n<code>\n```')
        self.assertEqual(body, "<code>")
        self.assertEqual(formatted, "<pre><code>&lt;code&gt;</code></pre>")

    def test_unclosed_fence_still_forms_a_code_block(self):
        self.assertRender("```\n<x>", "<x>", "<pre><code>&lt;x&gt;</code></pre>")

    def test_headings_and_horizontal_rule(self):
        self.assertRender(
            "## Точный заголовок ##\n\n---",
            "Точный заголовок\n\n———",
            "<h2>Точный заголовок</h2>\n<hr />",
        )

    def test_lists_have_html_structure_and_plain_markers(self):
        self.assertRender(
            "- один\n- **два**\n\n3. третий\n4. четвёртый",
            "• один\n• два\n\n3. третий\n4. четвёртый",
            "<ul><li>один</li><li><strong>два</strong></li></ul>\n"
            '<ol start="3"><li>третий</li><li>четвёртый</li></ol>',
        )

    def test_blockquote_can_contain_markup(self):
        self.assertRender(
            "> **важно**\n> продолжение",
            "важно\nпродолжение",
            "<blockquote><p><strong>важно</strong><br />\nпродолжение</p></blockquote>",
        )

    def test_paragraph_line_breaks_survive_formatted_fallback(self):
        self.assertRender(
            "первая\n**вторая**",
            "первая\nвторая",
            "<p>первая<br />\n<strong>вторая</strong></p>",
        )

    def test_safe_link_has_anchor_and_url_in_plain_fallback(self):
        self.assertRender(
            "[сайт](https://example.org/a_(b)?x=1&y=2)",
            "сайт (https://example.org/a_(b)?x=1&y=2)",
            '<p><a href="https://example.org/a_(b)?x=1&amp;y=2">сайт</a></p>',
        )

    def test_parentheses_in_link_label_do_not_corrupt_destination(self):
        self.assertRender(
            "[a (x)](https://example.org)",
            "a (x) (https://example.org)",
            '<p><a href="https://example.org">a (x)</a></p>',
        )

    def test_allowed_matrix_schemes(self):
        for url in (
            "http://example.org", "https://example.org", "ftp://example.org/file",
            "mailto:user@example.org", "magnet:?xt=urn:btih:abc",
        ):
            with self.subTest(url=url):
                body, formatted = render(f"[link]({url})")
                self.assertIn(f'href="{url.replace("&", "&amp;")}"', formatted)
                self.assertIn(url, body)

    def test_unsafe_or_malformed_urls_never_become_anchors(self):
        for url in (
            "javascript:alert(1)", "data:text/html,hello", "file:///etc/passwd",
            "matrix:roomid/abc", "/relative/path", "https://example.org:bad/", "https://example.org:99999/",
        ):
            with self.subTest(url=url):
                body, formatted = render(f"[click]({url})")
                self.assertNotIn("<a ", formatted)
                self.assertNotIn("javascript:", formatted.split(">", 1)[0])
                self.assertIn(url, body)
                self.assertIn(url, formatted)

    def test_raw_html_is_escaped_inside_formatted_message(self):
        self.assertRender(
            '<img src=x onerror="alert(1)"> **безопасно**',
            '<img src=x onerror="alert(1)"> безопасно',
            "<p>&lt;img src=x onerror=&quot;alert(1)&quot;&gt; "
            "<strong>безопасно</strong></p>",
        )

    def test_link_label_cannot_create_nested_anchor(self):
        body, formatted = render("[outer [inner](https://inner.example)](https://outer.example)")
        self.assertEqual(body, "outer [inner](https://inner.example) (https://outer.example)")
        self.assertEqual(formatted.count("<a "), 1)
        self.assertIn('href="https://outer.example"', formatted)

    def test_unmatched_backtick_run_stays_literal(self):
        self.assertEqual(render("``code`"), ("``code`", None))

    def test_escaped_backtick_does_not_pair_as_code_delimiter(self):
        self.assertRender(
            r"\`foo`bar`",
            "`foobar",
            "<p>`foo<code>bar</code></p>",
        )

    def test_backtick_run_inside_code_span_is_inert(self):
        self.assertRender(
            "`` ` `` `foo`",
            "` foo",
            "<p><code>`</code> <code>foo</code></p>",
        )

    def test_backslash_is_inert_inside_code_span(self):
        self.assertRender("`\\`", "\\", "<p><code>\\</code></p>")

    def test_brackets_inside_code_span_do_not_break_link(self):
        self.assertRender(
            "[a `]` b](https://e)",
            "a ] b (https://e)",
            '<p><a href="https://e">a <code>]</code> b</a></p>',
        )

    def test_unmatched_increasing_backtick_runs_stay_linear(self):
        source = "".join("`" * size + "a" for size in range(1, 201))
        started = time.perf_counter()
        self.assertEqual(render(source), (source, None))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_unmatched_open_brackets_do_not_take_quadratic_time(self):
        started = time.perf_counter()
        self.assertEqual(render("[" * 20000), ("[" * 20000, None))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_unmatched_open_emphasis_does_not_take_quadratic_time(self):
        source = " *a" * 20000
        started = time.perf_counter()
        self.assertEqual(render(source), (source, None))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_unmatched_odd_emphasis_runs_do_not_take_quadratic_time(self):
        source = "*a" + " ***" * 20000
        started = time.perf_counter()
        self.assertEqual(render(source), (source, None))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_many_code_spans_stay_linear(self):
        source = "`**` " * 20000
        started = time.perf_counter()
        body, formatted = render(source)
        self.assertEqual(body, "** " * 20000)
        self.assertEqual(formatted.count("<code>**</code>"), 20000)
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_only_crlf_normalisation_does_not_force_formatted_body(self):
        self.assertEqual(render("a\r\nb"), ("a\r\nb", None))
        self.assertEqual(render("a\r\n**b**"), ("a\nb", "<p>a<br />\n<strong>b</strong></p>"))


if __name__ == "__main__":
    unittest.main()
