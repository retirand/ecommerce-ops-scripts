#!/usr/bin/env python3
"""Unit and CLI tests for the Shopify ops scripts. Standard library only."""

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
EXAMPLES = os.path.join(ROOT, "examples")

AUDIT = os.path.join(SCRIPTS, "shopify_csv_audit.py")
REDIRECT = os.path.join(SCRIPTS, "shopify_redirect_builder.py")
RECONCILE = os.path.join(SCRIPTS, "sku_inventory_reconcile.py")

PRODUCT_HEADERS = [
    "Handle", "Title", "Body (HTML)", "Vendor", "Tags", "Published",
    "Option1 Name", "Option1 Value", "Variant SKU", "Variant Grams",
    "Variant Inventory Qty", "Variant Inventory Policy", "Variant Price",
    "Variant Compare At Price", "Variant Requires Shipping", "Variant Taxable",
    "Image Src", "Image Position", "Status",
]


def run(script, *args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, script] + list(args),
        capture_output=True, text=True, encoding="utf-8", env=env,
    )


def read_rows(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def write_text(path, text, encoding="utf-8"):
    with open(path, "w", encoding=encoding, newline="") as fh:
        fh.write(text)


def product_csv(rows, headers=None):
    headers = headers or PRODUCT_HEADERS
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(headers)
    for r in rows:
        w.writerow([r.get(h, "") for h in headers])
    return buf.getvalue()


class TempDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def path(self, name):
        return os.path.join(self.tmp, name)


class HelpTests(unittest.TestCase):
    def test_help_exits_zero_and_documents_exit_codes(self):
        for script in (AUDIT, REDIRECT, RECONCILE):
            with self.subTest(script=os.path.basename(script)):
                res = run(script, "--help")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("exit codes:", res.stdout)
                self.assertIn("usage:", res.stdout)

    def test_scripts_have_shebang_and_are_executable(self):
        for script in (AUDIT, REDIRECT, RECONCILE):
            with open(script, encoding="utf-8") as fh:
                self.assertEqual(fh.readline().strip(), "#!/usr/bin/env python3")
            self.assertTrue(os.access(script, os.X_OK))


class AuditTests(TempDirMixin, unittest.TestCase):
    sample = os.path.join(EXAMPLES, "sample-messy-products.csv")

    def test_sample_reports_expected_blockers(self):
        report = self.path("report.json")
        res = run(AUDIT, self.sample, "--report-json", report)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        with open(report, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["rows_checked"], 14)
        self.assertEqual(data["summary"]["blockers"], 5)
        codes = {i["code"] for i in data["issues"]}
        for code in (
            "utf8_bom", "mojibake", "invalid_handle", "split_handle",
            "duplicate_sku", "missing_option1_value", "price_formatting",
            "compare_at_not_above_price", "grams_units", "invalid_boolean",
            "invalid_status", "tag_formatting", "html_unbalanced",
            "child_repeats_product_fields", "duplicate_row", "missing_handle",
            "crlf_line_endings",
        ):
            self.assertIn(code, codes)
        self.assertEqual(data["blockers_remaining"], 5)

    def test_fix_writes_clean_utf8_lf_csv(self):
        out = self.path("fixed.csv")
        report = self.path("report.json")
        res = run(AUDIT, self.sample, "--fix", out, "--report-json", report)
        self.assertEqual(res.returncode, 1)  # 4 blockers need a human decision
        with open(out, "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        self.assertNotIn("\u00c2", text)
        self.assertNotIn("\u00c3", text)
        self.assertIn("20\u00b0F", text)
        self.assertIn("trail\u2019s", text)
        rows = read_rows(out)
        self.assertEqual(len(rows), 13)  # exact duplicate row removed
        with open(out, encoding="utf-8", newline="") as fh:
            self.assertEqual(next(csv.reader(fh)), list(rows[0].keys()))
        handles = [r["Handle"] for r in rows]
        self.assertEqual(handles[:4], ["cascade-trail-jacket"] * 4)
        self.assertEqual(handles[4:7], ["summit-merino-beanie"] * 3)
        jacket = rows[0]
        self.assertEqual(jacket["Variant Price"], "129.00")
        self.assertEqual(jacket["Variant Grams"], "680")
        self.assertEqual(jacket["Published"], "TRUE")
        self.assertEqual(jacket["Status"], "active")
        self.assertEqual(jacket["Tags"], "Jackets, Outerwear, waterproof")
        self.assertTrue(jacket["Body (HTML)"].endswith("</p>"))
        self.assertEqual(rows[1]["Title"], "")
        self.assertEqual(rows[1]["Option1 Name"], "")
        self.assertEqual(rows[1]["Variant Compare At Price"], "")
        positions = [r["Image Position"] for r in rows[:4]]
        self.assertEqual(positions, ["1", "2", "3", "4"])
        socks = [r for r in rows if r["Handle"] == "ridge-line-hiking-socks"]
        self.assertEqual(socks[0]["Variant Grams"], "56.7")
        with open(report, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["blockers_remaining"], 4)

    def test_clean_file_exits_zero(self):
        src = self.path("clean.csv")
        write_text(src, product_csv([
            {"Handle": "mug", "Title": "Mug", "Body (HTML)": "<p>Mug</p>",
             "Published": "TRUE", "Option1 Name": "Title", "Option1 Value": "Default Title",
             "Variant SKU": "MUG-1", "Variant Grams": "300", "Variant Price": "12.00",
             "Variant Compare At Price": "15.00", "Variant Requires Shipping": "TRUE",
             "Variant Taxable": "TRUE", "Status": "active"},
        ]))
        res = run(AUDIT, src)
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn("Blockers: 0", res.stdout)

    def test_fix_clean_exit_zero_when_all_blockers_fixable(self):
        src = self.path("dirty.csv")
        out = self.path("out.csv")
        write_text(src, product_csv([
            {"Handle": "Camp Mug", "Title": "Camp Mug", "Published": "yes",
             "Option1 Name": "Title", "Option1 Value": "Default Title",
             "Variant SKU": "MUG-1", "Variant Grams": "300g", "Variant Price": "$12",
             "Status": "Active"},
        ]))
        self.assertEqual(run(AUDIT, src).returncode, 0)  # only warnings
        res = run(AUDIT, src, "--fix", out)
        self.assertEqual(res.returncode, 0, res.stdout)
        row = read_rows(out)[0]
        self.assertEqual(row["Handle"], "camp-mug")
        self.assertEqual(row["Variant Price"], "12.00")
        self.assertEqual(row["Variant Grams"], "300")

    def test_missing_required_header_is_blocker(self):
        src = self.path("noheader.csv")
        headers = [h for h in PRODUCT_HEADERS if h != "Variant Price"]
        write_text(src, product_csv([{"Handle": "a", "Title": "A"}], headers))
        report = self.path("r.json")
        res = run(AUDIT, src, "--report-json", report, "--fix", self.path("x.csv"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("--fix skipped", res.stderr)
        with open(report, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["issue_counts"]["missing_required_header"], 1)
        self.assertFalse(os.path.exists(self.path("x.csv")))

    def test_missing_header_without_fix_exits_one(self):
        src = self.path("noheader.csv")
        write_text(src, "Handle,Title\na,A\n")
        res = run(AUDIT, src)
        self.assertEqual(res.returncode, 1)
        self.assertIn("missing_required_header", res.stdout)

    def test_semicolon_tags_and_duplicate_tags(self):
        src = self.path("tags.csv")
        out = self.path("tags-out.csv")
        write_text(src, product_csv([
            {"Handle": "a", "Title": "A", "Tags": "Sale; sale; New",
             "Option1 Value": "Default Title", "Variant SKU": "A1", "Variant Price": "1.00"},
        ]))
        res = run(AUDIT, src, "--fix", out)
        self.assertEqual(res.returncode, 0)
        self.assertIn("tag_formatting", res.stdout)
        self.assertEqual(read_rows(out)[0]["Tags"], "Sale, New")

    def test_windows_1252_input(self):
        src = self.path("cp.csv")
        with open(src, "wb") as fh:
            fh.write(product_csv([
                {"Handle": "cafe", "Title": "Caf\u00e9 Mug", "Option1 Value": "Default Title",
                 "Variant SKU": "C1", "Variant Price": "9.00"},
            ]).encode("cp1252"))
        out = self.path("cp-out.csv")
        res = run(AUDIT, src, "--fix", out)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("non_utf8_encoding", res.stdout)
        self.assertEqual(read_rows(out)[0]["Title"], "Caf\u00e9 Mug")

    def test_unreadable_input_exits_two(self):
        res = run(AUDIT, self.path("does-not-exist.csv"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("error:", res.stderr)

    def test_empty_file_exits_two(self):
        src = self.path("empty.csv")
        write_text(src, "")
        self.assertEqual(run(AUDIT, src).returncode, 2)

    def test_column_count_mismatch_is_blocker(self):
        src = self.path("ragged.csv")
        write_text(src, "Handle,Title,Variant Price\na,A,1.00,extra\n")
        res = run(AUDIT, src)
        self.assertEqual(res.returncode, 1)
        self.assertIn("column_count_mismatch", res.stdout)


class RedirectTests(TempDirMixin, unittest.TestCase):
    sample = os.path.join(EXAMPLES, "sample-legacy-urls.csv")

    def test_sample_output(self):
        out = self.path("redirects.csv")
        rej = self.path("rejected.csv")
        res = run(REDIRECT, self.sample, "-o", out, "--rejected", rej)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        with open(out, encoding="utf-8", newline="") as fh:
            rows = list(csv.reader(fh))
        self.assertEqual(rows[0], ["Redirect from", "Redirect to"])
        self.assertEqual(rows[1:], [
            ["/shop/cascade-trail-jacket", "/products/cascade-trail-jacket"],
            ["/beanie", "/products/summit-merino-beanie"],
            ["/old-socks/", "/products/ridge-line-hiking-socks"],
            ["/dup-same", "/products/ridge-line-hiking-socks"],
            ["/products/alpine-tent?ref=old", "/products/alpine-tent"],
            ["/blog/old-trail-guide", "https://example.com/pages/trail-guide"],
        ])
        with open(out, "rb") as fh:
            self.assertNotIn(b"\r", fh.read())
        rejected = read_rows(rej)
        self.assertEqual(list(rejected[0].keys()), ["line", "old_url", "new_url", "reason"])
        reasons = {r["line"]: r["reason"] for r in rejected}
        self.assertEqual(len(rejected), 12)
        for line in ("5", "6", "7", "8", "9"):
            self.assertIn("reserved by Shopify", reasons[line])
        self.assertIn("self-redirect", reasons["10"])
        self.assertIn("redirect loop", reasons["11"])
        self.assertIn("redirect loop", reasons["12"])
        self.assertIn("conflicting", reasons["13"])
        self.assertIn("conflicting", reasons["14"])
        self.assertIn("duplicate of line 15", reasons["16"])
        self.assertIn("new URL is empty", reasons["19"])
        self.assertIn("Redirects written: 6", res.stdout)

    def test_custom_columns(self):
        src = self.path("custom.csv")
        write_text(src, "note,Source URL,Target URL\nx,https://old.example.com/a#frag,/products/a\n")
        out = self.path("o.csv")
        res = run(REDIRECT, src, "--old-col", "Source URL", "--new-col", "target url", "-o", out)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(read_rows(out), [{"Redirect from": "/a", "Redirect to": "/products/a"}])

    def test_unknown_column_exits_two(self):
        res = run(REDIRECT, self.sample, "--old-col", "nope", "-o", self.path("o.csv"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("not found", res.stderr)

    def test_longer_loop_and_chain(self):
        src = self.path("loop.csv")
        write_text(src, "old,new\n/a,/b\n/b,/c\n/c,/a\n/x,/y\n/y,/z\n")
        out = self.path("o.csv")
        rej = self.path("r.csv")
        res = run(REDIRECT, src, "-o", out, "--rejected", rej)
        self.assertEqual(res.returncode, 0)
        self.assertEqual([r["Redirect from"] for r in read_rows(out)], ["/x", "/y"])
        self.assertEqual(len(read_rows(rej)), 3)

    def test_no_valid_redirects_exits_one(self):
        src = self.path("none.csv")
        write_text(src, "old,new\n/cart,/\n/same,/same\n")
        res = run(REDIRECT, src, "-o", self.path("o.csv"))
        self.assertEqual(res.returncode, 1)

    def test_missing_input_exits_two(self):
        res = run(REDIRECT, self.path("missing.csv"), "-o", self.path("o.csv"))
        self.assertEqual(res.returncode, 2)

    def test_product_paths_under_products_are_allowed(self):
        src = self.path("p.csv")
        write_text(src, "old,new\n/products/old-handle,/products/new-handle\n/collections/old,/collections/new\n")
        out = self.path("o.csv")
        res = run(REDIRECT, src, "-o", out)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(read_rows(out)), 2)


class ReconcileTests(TempDirMixin, unittest.TestCase):
    shop = os.path.join(EXAMPLES, "sample-shopify-inventory.csv")
    wh = os.path.join(EXAMPLES, "sample-warehouse-stock.csv")

    def issues(self, path):
        return sorted((r["sku"], r["issue"]) for r in read_rows(path))

    def test_sample_discrepancies(self):
        out = self.path("d.csv")
        res = run(RECONCILE, self.shop, self.wh, "--out", out)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual(self.issues(out), sorted([
            ("", "blank_sku_shopify"),
            ("", "blank_sku_warehouse"),
            ("CPD-BTL-18", "missing_in_shopify"),
            ("CPD-BTL-24", "non_numeric_qty_shopify"),
            ("CPD-GLV-001", "negative_qty_warehouse"),
            ("CPD-GLV-001", "missing_in_shopify"),
            ("CPD-HAT-001", "missing_in_shopify"),
            ("CPD-JKT-BLK-M", "quantity_mismatch"),
            ("CPD-PCK-SLT", "duplicate_sku_shopify"),
            ("CPD-SCK-L", "negative_qty_shopify"),
            ("CPD-SCK-M", "quantity_mismatch"),
        ]))
        rows = {r["sku"]: r for r in read_rows(out) if r["issue"] == "quantity_mismatch"}
        self.assertEqual(rows["CPD-JKT-BLK-M"]["difference"], "-3")
        self.assertEqual(rows["CPD-SCK-M"]["difference"], "2")
        self.assertIn("Discrepancies: 11", res.stdout)

    def test_threshold_hides_small_mismatches(self):
        out = self.path("d.csv")
        res = run(RECONCILE, self.shop, self.wh, "--out", out, "--threshold", "3")
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("quantity_mismatch", [i for _, i in self.issues(out)])

    def test_matching_files_exit_zero(self):
        a = self.path("a.csv")
        b = self.path("b.csv")
        write_text(a, "Variant SKU,Variant Inventory Qty\nA-1,5\nA-2,0\n")
        write_text(b, "\ufeffSKU,Quantity\na-1,5\nA-2,0\n")
        out = self.path("d.csv")
        res = run(RECONCILE, a, b, "--out", out)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(read_rows(out), [])

    def test_case_sensitive_and_custom_columns(self):
        a = self.path("a.csv")
        b = self.path("b.csv")
        write_text(a, "Item Code,Stock\nA-1,5\n")
        write_text(b, "Code,Units\na-1,5\n")
        out = self.path("d.csv")
        res = run(RECONCILE, a, b, "--out", out, "--shopify-sku", "Item Code",
                  "--shopify-qty", "Stock", "--warehouse-sku", "Code",
                  "--warehouse-qty", "Units", "--case-sensitive")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.issues(out), [("A-1", "missing_in_warehouse"),
                                            ("a-1", "missing_in_shopify")])

    def test_missing_column_exits_two(self):
        a = self.path("a.csv")
        write_text(a, "Foo,Bar\n1,2\n")
        res = run(RECONCILE, a, self.wh, "--out", self.path("d.csv"))
        self.assertEqual(res.returncode, 2)
        self.assertIn("Could not find", res.stderr)

    def test_missing_file_exits_two(self):
        res = run(RECONCILE, self.path("nope.csv"), self.wh, "--out", self.path("d.csv"))
        self.assertEqual(res.returncode, 2)

    def test_negative_threshold_exits_two(self):
        res = run(RECONCILE, self.shop, self.wh, "--threshold", "-1", "--out", self.path("d.csv"))
        self.assertEqual(res.returncode, 2)


if __name__ == "__main__":
    unittest.main()
