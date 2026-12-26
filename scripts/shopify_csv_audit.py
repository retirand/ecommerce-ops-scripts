#!/usr/bin/env python3
"""Audit and normalize Shopify product CSV files before import.

Uses only the Python standard library. See --help for usage and exit codes.
"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter, OrderedDict, defaultdict
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

VERSION = "1.0.0"

REQUIRED_HEADERS = ["Handle", "Title", "Variant Price"]

# Product-level columns. Shopify reads these from the first row of each
# product only, so repeating them on variant or image rows is unnecessary.
PRODUCT_LEVEL_FIELDS = [
    "Title",
    "Body (HTML)",
    "Vendor",
    "Product Category",
    "Type",
    "Tags",
    "Published",
    "Gift Card",
    "SEO Title",
    "SEO Description",
    "Status",
]

BOOLEAN_FIELDS = [
    "Published",
    "Gift Card",
    "Variant Requires Shipping",
    "Variant Taxable",
]

TRUE_WORDS = {"true", "yes", "y", "1", "t"}
FALSE_WORDS = {"false", "no", "n", "0", "f"}

VALID_STATUS = {"active", "draft", "archived"}
STATUS_ALIASES = {"published": "active", "unpublished": "draft", "hidden": "draft"}

VALID_POLICY = {"deny", "continue"}
POLICY_ALIASES = {"deny ": "deny"}

# Columns that describe a sellable variant. A row with none of these filled
# and an Image Src is treated as an extra image row.
VARIANT_SIGNAL_FIELDS = [
    "Option1 Value",
    "Option2 Value",
    "Option3 Value",
    "Variant SKU",
    "Variant Price",
    "Variant Grams",
    "Variant Barcode",
    "Variant Inventory Qty",
]

MOJIBAKE_RE = re.compile(
    "[\u00c2\u00c3][\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e"
    "\u0192\u02c6\u02dc\u2013-\u203a\u20ac\u2122]"
    "|\u00e2\u20ac[\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e"
    "\u0192\u02c6\u02dc\u2013-\u203a\u20ac\u2122]"
    "|\ufffd"
)
NBSP = "\u00a0"

GRAMS_PER = {
    "g": Decimal(1),
    "gram": Decimal(1),
    "grams": Decimal(1),
    "kg": Decimal(1000),
    "oz": Decimal("28.349523125"),
    "lb": Decimal("453.59237"),
    "lbs": Decimal("453.59237"),
}

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class Issue:
    __slots__ = ("row", "handle", "column", "severity", "code", "message", "fix")

    def __init__(self, row, handle, column, severity, code, message, fix=""):
        self.row = row
        self.handle = handle
        self.column = column
        self.severity = severity
        self.code = code
        self.message = message
        self.fix = fix

    def as_dict(self):
        return OrderedDict(
            [
                ("row", self.row),
                ("handle", self.handle),
                ("column", self.column),
                ("severity", self.severity),
                ("code", self.code),
                ("message", self.message),
                ("fix", self.fix),
            ]
        )


class InputError(Exception):
    pass


# ---------------------------------------------------------------- reading

def read_text(path):
    """Return (text, had_bom, source_encoding). Raises InputError."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise InputError("Cannot read %s: %s" % (path, exc.strerror or exc))
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    if had_bom:
        raw = raw[3:]
    try:
        return raw.decode("utf-8"), had_bom, "utf-8"
    except UnicodeDecodeError:
        pass
    for enc in ("cp1252", "latin-1"):
        try:
            return raw.decode(enc), had_bom, enc
        except UnicodeDecodeError:
            continue
    raise InputError("Cannot decode %s as UTF-8, Windows-1252, or Latin-1" % path)


def detect_delimiter(text):
    first = text.split("\n", 1)[0]
    counts = {d: first.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def parse_csv(text, delimiter):
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    records = []
    try:
        for rec in reader:
            records.append((reader.line_num, rec))
    except csv.Error as exc:
        raise InputError("CSV parse error near line %d: %s" % (reader.line_num, exc))
    return records


# ---------------------------------------------------------------- helpers

def slugify(value):
    value = value.strip().lower().replace("_", "-")
    value = re.sub(r"[\s]+", "-", value)
    value = re.sub(r"[^\w-]", "", value, flags=re.UNICODE)
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value


HANDLE_OK = re.compile(r"^[\w-]+$", re.UNICODE)


def handle_is_clean(value):
    return (
        value != ""
        and value == value.strip()
        and value == value.lower()
        and HANDLE_OK.match(value) is not None
        and "--" not in value
        and not value.startswith("-")
        and not value.endswith("-")
    )


def fix_mojibake(value):
    """Repair common double-encoded UTF-8 text. Returns (value, changed)."""
    if not MOJIBAKE_RE.search(value):
        return value, False
    current = value
    for _ in range(3):
        if not MOJIBAKE_RE.search(current):
            break
        repaired = None
        for enc in ("cp1252", "latin-1"):
            try:
                candidate = current.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            if candidate != current:
                repaired = candidate
                break
        if repaired is None:
            break
        current = repaired
    if "\ufffd" in current:
        return value, False
    return current, current != value


def clean_number(value):
    """Parse a price-like string. Returns (Decimal or None, had_formatting)."""
    s = value.strip().replace(NBSP, "").replace(" ", "")
    formatted = s != value or bool(re.search(r"[^0-9.\-]", s))
    s = re.sub(r"(?i)^[a-z]{3}", "", s)
    s = re.sub(r"(?i)[a-z]{3}$", "", s)
    s = re.sub(r"[$\u20ac\u00a3\u00a5]", "", s)
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = parts[0] + "." + parts[1]
        else:
            s = s.replace(",", "")
    if s == "" or not re.fullmatch(r"-?\d*(\.\d*)?", s) or s in ("-", ".", "-."):
        return None, formatted
    try:
        return Decimal(s), formatted
    except InvalidOperation:
        return None, formatted


def money(d):
    return "%.2f" % d


def parse_grams(value):
    """Return (grams_text or None, unit or None, had_unit)."""
    s = value.strip().lower().replace(NBSP, " ")
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([a-z]*)", s)
    if not m:
        return None, None, False
    num = Decimal(m.group(1).replace(",", "."))
    unit = m.group(2)
    if unit == "":
        return format_grams(num), None, False
    if unit not in GRAMS_PER:
        return None, unit, True
    return format_grams(num * GRAMS_PER[unit]), unit, True


def format_grams(d):
    d = d.quantize(Decimal("0.1")) if d != d.to_integral_value() else d
    if d == d.to_integral_value():
        return str(int(d))
    return str(d.normalize())


class TagBalance(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.problems = []

    def handle_starttag(self, tag, attrs):
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if tag in self.stack:
            while self.stack:
                top = self.stack.pop()
                if top == tag:
                    break
                self.problems.append("unclosed <%s>" % top)
        else:
            self.problems.append("stray </%s>" % tag)


def html_problems(value):
    p = TagBalance()
    try:
        p.feed(value)
        p.close()
    except Exception:
        return ["unparseable HTML"], []
    problems = list(p.problems)
    unclosed = list(reversed(p.stack))
    problems.extend("unclosed <%s>" % t for t in unclosed)
    return problems, unclosed


def split_tags(value):
    parts = re.split(r"[;,]", value)
    return [p.strip() for p in parts]


def normalize_tags(value):
    seen = set()
    out = []
    for t in split_tags(value):
        if not t:
            continue
        key = t.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return ", ".join(out)


# ---------------------------------------------------------------- audit

class Audit:
    def __init__(self):
        self.issues = []
        self.headers = []
        self.rows = []  # list of dicts (mutable working copy)
        self.line_numbers = []
        self.stats = OrderedDict()

    def add(self, row, handle, column, severity, code, message, fix=""):
        self.issues.append(Issue(row, handle, column, severity, code, message, fix))


def load(path, audit):
    text, had_bom, encoding = read_text(path)
    crlf = text.count("\r\n")
    if had_bom:
        audit.add(1, "", "", "warning", "utf8_bom",
                  "File starts with a UTF-8 byte order mark (BOM).",
                  "BOM removed")
    if encoding != "utf-8":
        audit.add(1, "", "", "warning", "non_utf8_encoding",
                  "File is not valid UTF-8; decoded as %s." % encoding,
                  "Re-encoded as UTF-8")
    if crlf:
        audit.add(1, "", "", "info", "crlf_line_endings",
                  "File uses CRLF line endings (%d)." % crlf,
                  "Converted to LF")
    delimiter = detect_delimiter(text)
    if delimiter != ",":
        audit.add(1, "", "", "warning", "non_comma_delimiter",
                  "Delimiter appears to be %s, not a comma." % repr(delimiter),
                  "Rewritten with comma delimiters")
    records = parse_csv(text, delimiter)
    if not records:
        raise InputError("File is empty")
    header_line, raw_headers = records[0]
    headers = [h.replace(NBSP, " ").strip() for h in raw_headers]
    if headers != raw_headers:
        audit.add(1, "", "", "warning", "header_whitespace",
                  "Header row has leading or trailing whitespace.",
                  "Header whitespace trimmed")
    audit.headers = headers
    audit.stats["bom"] = had_bom
    audit.stats["source_encoding"] = encoding
    audit.stats["crlf"] = crlf

    missing = [h for h in REQUIRED_HEADERS if h not in headers]
    for h in missing:
        audit.add(1, "", h, "blocker", "missing_required_header",
                  "Required column '%s' is missing. Shopify reports: "
                  "Invalid CSV header: missing headers %s." % (h, h.lower()))
    dupes = [h for h, c in Counter(headers).items() if c > 1 and h]
    for h in dupes:
        audit.add(1, "", h, "blocker", "duplicate_header",
                  "Column '%s' appears more than once." % h)
    if missing or dupes:
        return False

    for line_no, rec in records[1:]:
        if not rec or all(c.strip() == "" for c in rec):
            audit.add(line_no, "", "", "warning", "blank_row",
                      "Blank row.", "Blank row removed")
            continue
        if len(rec) != len(headers):
            audit.add(line_no, "", "", "blocker", "column_count_mismatch",
                      "Row has %d fields but the header has %d." % (len(rec), len(headers)))
            rec = (rec + [""] * len(headers))[: len(headers)]
        audit.rows.append(OrderedDict(zip(headers, rec)))
        audit.line_numbers.append(line_no)
    return True


def is_image_only(row):
    if "Image Src" not in row or not row.get("Image Src", "").strip():
        return False
    return not any(row.get(f, "").strip() for f in VARIANT_SIGNAL_FIELDS if f in row)


def audit_cells(audit):
    """Cell-level checks and fixes that do not depend on product grouping."""
    headers = audit.headers
    for idx, row in enumerate(audit.rows):
        line = audit.line_numbers[idx]
        handle = row.get("Handle", "").strip()

        # Whitespace, NBSP, mojibake in every cell.
        for col in headers:
            val = row[col]
            if val != val.strip() and col != "Body (HTML)":
                audit.add(line, handle, col, "warning", "surrounding_whitespace",
                          "Cell has leading or trailing whitespace.", "Whitespace trimmed")
                row[col] = val.strip()
                val = row[col]
            if NBSP in val:
                audit.add(line, handle, col, "warning", "non_breaking_space",
                          "Cell contains a non-breaking space.",
                          "Non-breaking spaces replaced with regular spaces")
                row[col] = val.replace(NBSP, " ")
                val = row[col]
            if MOJIBAKE_RE.search(val):
                fixed, changed = fix_mojibake(val)
                if changed:
                    audit.add(line, handle, col, "warning", "mojibake",
                              "Text looks double-encoded (mojibake), for example "
                              "'%s'." % MOJIBAKE_RE.search(val).group(0),
                              "Repaired to: %s" % fixed[:60])
                    row[col] = fixed
                else:
                    audit.add(line, handle, col, "warning", "mojibake",
                              "Text contains broken characters that could not be "
                              "repaired automatically. Fix the source text by hand.")

        # Handle
        raw_handle = row.get("Handle", "")
        if raw_handle == "":
            audit.add(line, "", "Handle", "blocker", "missing_handle",
                      "Handle is empty. Every row needs the product handle.")
        elif not handle_is_clean(raw_handle):
            new = slugify(raw_handle)
            if new:
                audit.add(line, raw_handle, "Handle", "warning", "invalid_handle",
                          "Handle '%s' is not a clean lowercase hyphenated handle." % raw_handle,
                          "Changed to '%s'" % new)
                row["Handle"] = new
            else:
                audit.add(line, raw_handle, "Handle", "blocker", "invalid_handle",
                          "Handle '%s' has no usable characters." % raw_handle)

        # Prices
        if "Variant Price" in row:
            v = row["Variant Price"]
            if v.strip() == "":
                if not is_image_only(row):
                    audit.add(line, row["Handle"], "Variant Price", "warning", "missing_price",
                              "Variant Price is empty on a variant row.")
            else:
                num, formatted = clean_number(v)
                if num is None:
                    audit.add(line, row["Handle"], "Variant Price", "blocker", "invalid_price",
                              "Variant Price '%s' is not a number." % v)
                elif num < 0:
                    audit.add(line, row["Handle"], "Variant Price", "blocker", "negative_price",
                              "Variant Price '%s' is negative." % v)
                else:
                    new = money(num)
                    if new != v:
                        code = "price_formatting" if formatted else "price_format"
                        audit.add(line, row["Handle"], "Variant Price", "warning", code,
                                  "Variant Price '%s' is not in plain 0.00 format." % v,
                                  "Changed to '%s'" % new)
                        row["Variant Price"] = new

        if "Variant Compare At Price" in row:
            v = row["Variant Compare At Price"]
            if v.strip() != "":
                num, formatted = clean_number(v)
                if num is None:
                    audit.add(line, row["Handle"], "Variant Compare At Price", "blocker",
                              "invalid_compare_at_price",
                              "Variant Compare At Price '%s' is not a number." % v)
                else:
                    new = money(num)
                    if new != v:
                        audit.add(line, row["Handle"], "Variant Compare At Price", "warning",
                                  "compare_at_formatting",
                                  "Variant Compare At Price '%s' is not in plain 0.00 format." % v,
                                  "Changed to '%s'" % new)
                        row["Variant Compare At Price"] = new
                    price_num, _ = clean_number(row.get("Variant Price", ""))
                    if price_num is not None and num <= price_num:
                        audit.add(line, row["Handle"], "Variant Compare At Price", "warning",
                                  "compare_at_not_above_price",
                                  "Compare At Price %s is not higher than Price %s, so no "
                                  "sale price is shown." % (money(num), money(price_num)),
                                  "Compare At Price cleared")
                        row["Variant Compare At Price"] = ""

        # Grams
        if "Variant Grams" in row:
            v = row["Variant Grams"]
            if v.strip() != "":
                grams, unit, had_unit = parse_grams(v)
                if grams is None:
                    audit.add(line, row["Handle"], "Variant Grams", "blocker", "invalid_grams",
                              "Variant Grams '%s' is not a plain gram value." % v)
                elif had_unit or grams != v:
                    if unit and unit not in ("g", "gram", "grams"):
                        msg = "Variant Grams '%s' uses %s. Shopify stores this column in grams." % (v, unit)
                    else:
                        msg = "Variant Grams '%s' should be a plain number of grams." % v
                    audit.add(line, row["Handle"], "Variant Grams", "warning", "grams_units",
                              msg, "Changed to '%s'" % grams)
                    row["Variant Grams"] = grams

        # Booleans
        for col in BOOLEAN_FIELDS:
            if col not in row:
                continue
            v = row[col]
            if v in ("TRUE", "FALSE") or v == "":
                continue
            low = v.strip().lower()
            if low in TRUE_WORDS or low in FALSE_WORDS:
                new = "TRUE" if low in TRUE_WORDS else "FALSE"
                audit.add(line, row["Handle"], col, "warning", "invalid_boolean",
                          "%s is '%s'. Shopify expects TRUE or FALSE." % (col, v),
                          "Changed to '%s'" % new)
                row[col] = new
            else:
                audit.add(line, row["Handle"], col, "blocker", "invalid_boolean",
                          "%s is '%s', which cannot be read as TRUE or FALSE." % (col, v))

        # Status
        if "Status" in row:
            v = row["Status"]
            if v != "" and v not in VALID_STATUS:
                low = v.strip().lower()
                new = low if low in VALID_STATUS else STATUS_ALIASES.get(low)
                if new:
                    audit.add(line, row["Handle"], "Status", "warning", "invalid_status",
                              "Status '%s' should be lowercase active, draft, or archived." % v,
                              "Changed to '%s'" % new)
                    row["Status"] = new
                else:
                    audit.add(line, row["Handle"], "Status", "blocker", "invalid_status",
                              "Status '%s' is not active, draft, or archived." % v)

        # Inventory policy
        if "Variant Inventory Policy" in row:
            v = row["Variant Inventory Policy"]
            if v != "" and v not in VALID_POLICY:
                low = v.strip().lower()
                if low in VALID_POLICY:
                    audit.add(line, row["Handle"], "Variant Inventory Policy", "warning",
                              "invalid_inventory_policy",
                              "Variant Inventory Policy '%s' should be lowercase deny or continue." % v,
                              "Changed to '%s'" % low)
                    row["Variant Inventory Policy"] = low
                else:
                    audit.add(line, row["Handle"], "Variant Inventory Policy", "blocker",
                              "invalid_inventory_policy",
                              "Variant Inventory Policy '%s' is not deny or continue." % v)

        # Tags
        if "Tags" in row:
            v = row["Tags"]
            if v.strip() != "":
                new = normalize_tags(v)
                if new != v:
                    reasons = []
                    if ";" in v:
                        reasons.append("semicolons")
                    parts = [p.lower() for p in split_tags(v) if p]
                    if len(parts) != len(set(parts)):
                        reasons.append("duplicate tags")
                    if not reasons:
                        reasons.append("spacing or empty entries")
                    audit.add(line, row["Handle"], "Tags", "warning", "tag_formatting",
                              "Tags contain %s." % " and ".join(reasons),
                              "Changed to '%s'" % new)
                    row["Tags"] = new

        # HTML
        if "Body (HTML)" in row:
            v = row["Body (HTML)"]
            if "<" in v:
                problems, unclosed = html_problems(v)
                if problems:
                    fix = ""
                    if unclosed and all(p.startswith("unclosed") for p in problems):
                        row["Body (HTML)"] = v + "".join("</%s>" % t for t in unclosed)
                        fix = "Closed: %s" % ", ".join("</%s>" % t for t in unclosed)
                    audit.add(line, row["Handle"], "Body (HTML)", "warning", "html_unbalanced",
                              "Body (HTML) has unbalanced tags: %s." % "; ".join(problems),
                              fix or "Review and fix the HTML by hand")

        # Image position
        if "Image Position" in row:
            v = row["Image Position"].strip()
            if v and not v.isdigit():
                audit.add(line, row["Handle"], "Image Position", "blocker",
                          "invalid_image_position",
                          "Image Position '%s' is not a whole number." % v)


def audit_groups(audit):
    """Product grouping checks: split handles, duplicates, parents and children."""
    headers = audit.headers
    groups = OrderedDict()
    for idx, row in enumerate(audit.rows):
        h = row.get("Handle", "")
        if h == "":
            continue
        groups.setdefault(h, []).append(idx)

    # Split handles: different raw spellings that normalize to one handle are
    # already merged by slugify. Detect groups whose rows were not contiguous.
    for h, idxs in groups.items():
        if idxs[-1] - idxs[0] + 1 != len(idxs):
            audit.add(audit.line_numbers[idxs[0]], h, "Handle", "warning", "split_handle",
                      "Rows for handle '%s' are not contiguous (lines %s). Shopify groups "
                      "them by handle, but split blocks are easy to edit incorrectly."
                      % (h, ", ".join(str(audit.line_numbers[i]) for i in idxs)),
                      "Rows regrouped so each product is contiguous")

    # Exact duplicate rows
    seen_rows = {}
    drop = set()
    for idx, row in enumerate(audit.rows):
        key = tuple(row[c] for c in headers)
        if key in seen_rows:
            audit.add(audit.line_numbers[idx], row.get("Handle", ""), "", "warning",
                      "duplicate_row",
                      "Row is an exact duplicate of line %d." % audit.line_numbers[seen_rows[key]],
                      "Duplicate row removed")
            drop.add(idx)
        else:
            seen_rows[key] = idx

    # Duplicate SKUs
    if "Variant SKU" in headers:
        sku_lines = defaultdict(list)
        for idx, row in enumerate(audit.rows):
            if idx in drop:
                continue
            sku = row.get("Variant SKU", "").strip()
            if sku:
                sku_lines[sku].append(idx)
        for sku, idxs in sku_lines.items():
            if len(idxs) > 1:
                for idx in idxs[1:]:
                    audit.add(audit.line_numbers[idx], audit.rows[idx].get("Handle", ""),
                              "Variant SKU", "blocker", "duplicate_sku",
                              "SKU '%s' is also used on line %d. SKUs should be unique."
                              % (sku, audit.line_numbers[idxs[0]]))

    # Parent / child rows
    for h, idxs in groups.items():
        parent = audit.rows[idxs[0]]
        if parent.get("Title", "").strip() == "" and "Title" in headers:
            audit.add(audit.line_numbers[idxs[0]], h, "Title", "blocker", "missing_title",
                      "First row for handle '%s' has no Title. New products need a title." % h)
        combos = {}
        for pos, idx in enumerate(idxs):
            row = audit.rows[idx]
            line = audit.line_numbers[idx]
            if pos > 0:
                repeated = [f for f in PRODUCT_LEVEL_FIELDS
                            if f in row and row[f].strip() != "" and f != "Title"]
                if row.get("Title", "").strip() != "":
                    repeated.insert(0, "Title")
                if repeated:
                    audit.add(line, h, repeated[0], "info", "child_repeats_product_fields",
                              "Variant or image row repeats product-level fields: %s."
                              % ", ".join(repeated),
                              "Product-level fields cleared on this row")
                    for f in repeated:
                        row[f] = ""
                for f in ("Option1 Name", "Option2 Name", "Option3 Name"):
                    if f in row and row[f].strip() != "":
                        row[f] = ""
            if is_image_only(row):
                continue
            if "Option1 Value" in row and row["Option1 Value"].strip() == "":
                has_options = any(parent.get(f, "").strip() for f in
                                  ("Option1 Name", "Option2 Name", "Option3 Name"))
                variant_count = sum(1 for i in idxs if not is_image_only(audit.rows[i]))
                if not has_options and variant_count == 1:
                    audit.add(line, h, "Option1 Value", "warning", "missing_option1_value",
                              "Option1 Value is empty.", "Changed to 'Default Title'")
                    row["Option1 Value"] = "Default Title"
                    if "Option1 Name" in row and pos == 0 and row["Option1 Name"].strip() == "":
                        row["Option1 Name"] = "Title"
                else:
                    audit.add(line, h, "Option1 Value", "blocker", "missing_option1_value",
                              "Option1 Value is empty on a variant row.")
            combo = tuple(row.get(f, "").strip().lower() for f in
                          ("Option1 Value", "Option2 Value", "Option3 Value") if f in row)
            if any(combo):
                if combo in combos:
                    audit.add(line, h, "Option1 Value", "blocker", "duplicate_variant",
                              "Variant options %s repeat line %d. Shopify reports: "
                              "Validation failed: The variant '%s' already exists."
                              % (" / ".join(c for c in combo if c),
                                 audit.line_numbers[combos[combo]],
                                 " / ".join(c for c in combo if c)))
                else:
                    combos[combo] = idx

    # Exact duplicate rows are removed by --fix, so leave them out of image checks.
    groups = OrderedDict((h, [i for i in idxs if i not in drop]) for h, idxs in groups.items())

    # Image positions
    if "Image Position" in headers and "Image Src" in headers:
        for h, idxs in groups.items():
            positions = []
            for idx in idxs:
                row = audit.rows[idx]
                if row.get("Image Src", "").strip() and row.get("Image Position", "").strip().isdigit():
                    positions.append((int(row["Image Position"]), idx))
            if not positions:
                continue
            nums = sorted(p for p, _ in positions)
            if nums != list(range(1, len(nums) + 1)):
                audit.add(audit.line_numbers[positions[0][1]], h, "Image Position", "warning",
                          "image_position_sequence",
                          "Image positions for '%s' are %s, not 1 to %d."
                          % (h, ", ".join(str(n) for n in nums), len(nums)),
                          "Image positions renumbered")
                order = sorted(positions, key=lambda t: (t[0], t[1]))
                for new_pos, (_, idx) in enumerate(order, start=1):
                    audit.rows[idx]["Image Position"] = str(new_pos)

    return drop


def regroup(audit, drop):
    order = []
    groups = OrderedDict()
    loose = []
    for idx in range(len(audit.rows)):
        if idx in drop:
            continue
        h = audit.rows[idx].get("Handle", "")
        if h == "":
            loose.append(idx)
            groups.setdefault(("__blank__", idx), []).append(idx)
            order.append(("__blank__", idx))
            continue
        if h not in groups:
            groups[h] = []
            order.append(h)
        groups[h].append(idx)
    out = []
    for key in order:
        out.extend(groups[key])
    return out


def write_csv(path, headers, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(headers)
        for row in rows:
            w.writerow([row.get(h, "") for h in headers])


# ---------------------------------------------------------------- CLI

EPILOG = """exit codes:
  0  no blockers found (warnings may still be listed)
  1  one or more blockers found; with --fix, blockers remain after normalization
  2  input could not be read or parsed, or output could not be written

With --fix, issues that were corrected are still listed in the report, marked
as fixed. The exit code reflects blockers that remain in the output file.
"""


def build_parser():
    p = argparse.ArgumentParser(
        prog="shopify_csv_audit.py",
        description="Audit a Shopify product CSV for common import blockers and "
                    "warnings, and optionally write a normalized copy.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("input", help="Shopify product CSV to audit")
    p.add_argument("--report-json", metavar="PATH",
                   help="write a structured JSON report to PATH")
    p.add_argument("--fix", metavar="OUTPUT_CSV",
                   help="write a normalized UTF-8 (no BOM, LF) CSV to OUTPUT_CSV")
    p.add_argument("--quiet", action="store_true",
                   help="print only the summary line")
    p.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    audit = Audit()
    try:
        ok = load(args.input, audit)
    except InputError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    drop = set()
    if ok:
        try:
            audit_cells(audit)
            drop = audit_groups(audit)
        except Exception as exc:  # keep going with a clear message
            print("error: audit failed: %s" % exc, file=sys.stderr)
            return 2

    structural_blockers = [i for i in audit.issues if i.severity == "blocker"]

    fixed_written = False
    remaining_blockers = list(structural_blockers)
    if args.fix and ok:
        order = regroup(audit, drop)
        out_rows = [audit.rows[i] for i in order]
        try:
            write_csv(args.fix, audit.headers, out_rows)
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.fix, exc.strerror or exc), file=sys.stderr)
            return 2
        fixed_written = True
        # Re-audit the output to find blockers that remain.
        check = Audit()
        try:
            load(args.fix, check)
            audit_cells(check)
            audit_groups(check)
        except InputError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        remaining_blockers = [i for i in check.issues if i.severity == "blocker"]
    elif args.fix and not ok:
        print("error: --fix skipped because required headers are missing or duplicated",
              file=sys.stderr)

    counts = Counter(i.severity for i in audit.issues)
    code_counts = Counter(i.code for i in audit.issues)

    if not args.quiet:
        order_sev = {"blocker": 0, "warning": 1, "info": 2}
        for i in sorted(audit.issues, key=lambda i: (i.row, order_sev.get(i.severity, 3))):
            loc = "line %d" % i.row
            col = " [%s]" % i.column if i.column else ""
            tail = ""
            if args.fix and i.fix:
                tail = " | fix: %s" % i.fix
            print("%-7s %s%s %s: %s%s" % (i.severity.upper(), loc, col, i.code, i.message, tail))
        if audit.issues:
            print("")

    print("Rows checked: %d" % len(audit.rows))
    print("Blockers: %d  Warnings: %d  Info: %d"
          % (counts.get("blocker", 0), counts.get("warning", 0), counts.get("info", 0)))
    if fixed_written:
        print("Normalized CSV written to %s" % args.fix)
        print("Blockers remaining after fix: %d" % len(remaining_blockers))

    if args.report_json:
        report = OrderedDict(
            [
                ("input", args.input),
                ("tool", "shopify_csv_audit.py"),
                ("version", VERSION),
                ("rows_checked", len(audit.rows)),
                ("summary", OrderedDict(
                    [
                        ("blockers", counts.get("blocker", 0)),
                        ("warnings", counts.get("warning", 0)),
                        ("info", counts.get("info", 0)),
                    ]
                )),
                ("issue_counts", OrderedDict(sorted(code_counts.items()))),
                ("fixed_output", args.fix if fixed_written else None),
                ("blockers_remaining", len(remaining_blockers)),
                ("issues", [i.as_dict() for i in sorted(audit.issues, key=lambda i: i.row)]),
            ]
        )
        try:
            with open(args.report_json, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(report, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
        except OSError as exc:
            print("error: cannot write %s: %s" % (args.report_json, exc.strerror or exc),
                  file=sys.stderr)
            return 2
        if not args.quiet:
            print("JSON report written to %s" % args.report_json)

    return 1 if remaining_blockers else 0


if __name__ == "__main__":
    sys.exit(main())
