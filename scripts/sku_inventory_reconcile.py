#!/usr/bin/env python3
"""Compare Shopify inventory against a warehouse, 3PL, or supplier stock file.

Uses only the Python standard library. See --help for usage and exit codes.
"""

import argparse
import csv
import io
import sys
from collections import OrderedDict, defaultdict
from decimal import Decimal, InvalidOperation

VERSION = "1.0.0"

OUT_HEADERS = [
    "sku",
    "issue",
    "shopify_qty",
    "warehouse_qty",
    "difference",
    "shopify_lines",
    "warehouse_lines",
    "detail",
]

SHOPIFY_SKU_CANDIDATES = ["Variant SKU", "SKU", "sku", "Sku"]
SHOPIFY_QTY_CANDIDATES = [
    "Variant Inventory Qty", "Available", "On hand", "Quantity", "Qty", "Inventory",
]
WAREHOUSE_SKU_CANDIDATES = ["SKU", "sku", "Sku", "Variant SKU", "Item", "Item SKU"]
WAREHOUSE_QTY_CANDIDATES = [
    "Quantity", "Qty", "Stock", "Available", "On Hand", "quantity", "qty",
]


class InputError(Exception):
    pass


def read_text(path):
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise InputError("Cannot read %s: %s" % (path, exc.strerror or exc))
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("latin-1")


def detect_delimiter(text):
    first = text.split("\n", 1)[0]
    counts = {d: first.count(d) for d in (",", ";", "\t")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def load_table(path):
    text = read_text(path)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=detect_delimiter(text))
    try:
        rows = []
        for rec in reader:
            rows.append((reader.line_num, rec))
    except csv.Error as exc:
        raise InputError("CSV parse error in %s: %s" % (path, exc))
    headers = [h.strip() for h in (reader.fieldnames or [])]
    if not headers:
        raise InputError("%s has no header row" % path)
    cleaned = []
    for line, rec in rows:
        cleaned.append((line, {(k.strip() if k else k): (v if v is not None else "")
                               for k, v in rec.items() if k is not None}))
    return headers, cleaned


def resolve_column(headers, requested, candidates, label, path):
    lower = {h.lower(): h for h in headers}
    if requested:
        if requested in headers:
            return requested
        if requested.lower() in lower:
            return lower[requested.lower()]
        raise InputError("Column '%s' (%s) not found in %s. Columns: %s"
                         % (requested, label, path, ", ".join(headers)))
    for c in candidates:
        if c in headers:
            return c
        if c.lower() in lower:
            return lower[c.lower()]
    raise InputError("Could not find the %s column in %s. Use a column flag. Columns: %s"
                     % (label, path, ", ".join(headers)))


def parse_qty(value):
    s = (value or "").strip().replace(",", "").replace("\u00a0", "")
    if s == "":
        return None, "empty"
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None, "non-numeric"
    if not d.is_finite():
        return None, "non-numeric"
    return d, None


def fmt(d):
    if d is None:
        return ""
    if d == d.to_integral_value():
        return str(int(d))
    return str(d.normalize())


def collect(rows, sku_col, qty_col, case_sensitive, side):
    """Group rows by SKU. Returns (groups, problems, blank_sku_lines)."""
    groups = OrderedDict()
    problems = []
    blank = []
    for line, rec in rows:
        if all((v or "").strip() == "" for v in rec.values()):
            continue
        sku = (rec.get(sku_col) or "").strip()
        if not sku:
            # Shopify image-only rows have no SKU and no quantity; skip quietly.
            qty_raw = (rec.get(qty_col) or "").strip()
            if side == "shopify" and not qty_raw:
                continue
            blank.append(line)
            continue
        key = sku if case_sensitive else sku.upper()
        qty, err = parse_qty(rec.get(qty_col))
        g = groups.setdefault(key, {"sku": sku, "lines": [], "qtys": [], "bad": []})
        g["lines"].append(line)
        if err:
            g["bad"].append((line, (rec.get(qty_col) or "").strip(), err))
        else:
            g["qtys"].append(qty)
            if qty < 0:
                g["bad"].append((line, (rec.get(qty_col) or "").strip(), "negative"))
    return groups, problems, blank


EPILOG = """exit codes:
  0  no discrepancies found
  1  one or more discrepancies found
  2  input could not be read or parsed, a column was not found, or output
     could not be written

difference = shopify_qty - warehouse_qty. A mismatch is reported when the
absolute difference is greater than --threshold.
"""


def build_parser():
    p = argparse.ArgumentParser(
        prog="sku_inventory_reconcile.py",
        description="Find SKU and quantity mismatches between a Shopify inventory "
                    "export and a warehouse, 3PL, or supplier stock file.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("shopify", help="Shopify product or inventory CSV")
    p.add_argument("warehouse", help="warehouse, 3PL, or supplier stock CSV")
    p.add_argument("--shopify-sku", metavar="COL", help="Shopify SKU column (default: Variant SKU, then SKU)")
    p.add_argument("--shopify-qty", metavar="COL",
                   help="Shopify quantity column (default: Variant Inventory Qty, then Available)")
    p.add_argument("--warehouse-sku", metavar="COL", help="warehouse SKU column (default: SKU)")
    p.add_argument("--warehouse-qty", metavar="COL",
                   help="warehouse quantity column (default: Quantity, Qty, or Stock)")
    p.add_argument("--threshold", type=Decimal, default=Decimal(0), metavar="N",
                   help="ignore quantity differences up to N units (default: 0)")
    p.add_argument("--case-sensitive", action="store_true",
                   help="match SKUs exactly instead of ignoring letter case")
    p.add_argument("--out", metavar="PATH", default="discrepancies.csv",
                   help="discrepancy CSV path (default: discrepancies.csv)")
    p.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.threshold < 0:
        print("error: --threshold cannot be negative", file=sys.stderr)
        return 2
    try:
        s_headers, s_rows = load_table(args.shopify)
        w_headers, w_rows = load_table(args.warehouse)
        s_sku = resolve_column(s_headers, args.shopify_sku, SHOPIFY_SKU_CANDIDATES, "Shopify SKU", args.shopify)
        s_qty = resolve_column(s_headers, args.shopify_qty, SHOPIFY_QTY_CANDIDATES, "Shopify quantity", args.shopify)
        w_sku = resolve_column(w_headers, args.warehouse_sku, WAREHOUSE_SKU_CANDIDATES, "warehouse SKU", args.warehouse)
        w_qty = resolve_column(w_headers, args.warehouse_qty, WAREHOUSE_QTY_CANDIDATES, "warehouse quantity", args.warehouse)
    except InputError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    s_groups, _, s_blank = collect(s_rows, s_sku, s_qty, args.case_sensitive, "shopify")
    w_groups, _, w_blank = collect(w_rows, w_sku, w_qty, args.case_sensitive, "warehouse")

    out = []

    def add(sku, issue, sq, wq, s_lines, w_lines, detail):
        diff = ""
        if sq is not None and wq is not None:
            diff = fmt(sq - wq)
        out.append(OrderedDict(zip(OUT_HEADERS, [
            sku, issue, fmt(sq), fmt(wq), diff,
            " ".join(str(x) for x in s_lines),
            " ".join(str(x) for x in w_lines),
            detail,
        ])))

    for line in s_blank:
        add("", "blank_sku_shopify", None, None, [line], [], "Shopify row has no SKU")
    for line in w_blank:
        add("", "blank_sku_warehouse", None, None, [], [line], "Warehouse row has no SKU")

    all_keys = list(s_groups.keys()) + [k for k in w_groups.keys() if k not in s_groups]
    for key in sorted(all_keys):
        s = s_groups.get(key)
        w = w_groups.get(key)
        sku = s["sku"] if s else w["sku"]

        for side, g in (("shopify", s), ("warehouse", w)):
            if g and len(g["lines"]) > 1:
                add(sku, "duplicate_sku_" + side, None, None,
                    g["lines"] if side == "shopify" else [],
                    g["lines"] if side == "warehouse" else [],
                    "SKU appears %d times in the %s file" % (len(g["lines"]), side))
            if g:
                for line, raw, err in g["bad"]:
                    if err == "negative":
                        issue = "negative_qty_" + side
                        detail = "%s quantity is negative (%s)" % (side.capitalize(), raw)
                    elif err == "empty":
                        issue = "missing_qty_" + side
                        detail = "%s quantity is empty" % side.capitalize()
                    else:
                        issue = "non_numeric_qty_" + side
                        detail = "%s quantity '%s' is not a number" % (side.capitalize(), raw)
                    add(sku, issue, None, None,
                        [line] if side == "shopify" else [],
                        [line] if side == "warehouse" else [],
                        detail)

        if s and not w:
            sq = sum(s["qtys"], Decimal(0)) if s["qtys"] else None
            add(sku, "missing_in_warehouse", sq, None, s["lines"], [],
                "SKU is in Shopify but not in the warehouse file")
            continue
        if w and not s:
            wq = sum(w["qtys"], Decimal(0)) if w["qtys"] else None
            add(sku, "missing_in_shopify", None, wq, [], w["lines"],
                "SKU is in the warehouse file but not in Shopify")
            continue

        if s["bad"] or w["bad"]:
            continue
        sq = sum(s["qtys"], Decimal(0))
        wq = sum(w["qtys"], Decimal(0))
        if abs(sq - wq) > args.threshold:
            add(sku, "quantity_mismatch", sq, wq, s["lines"], w["lines"],
                "Shopify has %s, warehouse has %s" % (fmt(sq), fmt(wq)))

    try:
        with open(args.out, "w", encoding="utf-8", newline="") as fh:
            wr = csv.writer(fh, lineterminator="\n")
            wr.writerow(OUT_HEADERS)
            for r in out:
                wr.writerow([r[h] for h in OUT_HEADERS])
    except OSError as exc:
        print("error: cannot write %s: %s" % (args.out, exc.strerror or exc), file=sys.stderr)
        return 2

    counts = defaultdict(int)
    for r in out:
        counts[r["issue"]] += 1

    print("Shopify SKUs: %d" % len(s_groups))
    print("Warehouse SKUs: %d" % len(w_groups))
    print("Threshold: %s" % fmt(args.threshold))
    print("Discrepancies: %d" % len(out))
    for issue in sorted(counts):
        print("  %s: %d" % (issue, counts[issue]))
    if out:
        print("")
        print("%-18s %-26s %8s %10s %6s" % ("SKU", "ISSUE", "SHOPIFY", "WAREHOUSE", "DIFF"))
        for r in out:
            print("%-18s %-26s %8s %10s %6s" % (
                r["sku"] or "-", r["issue"], r["shopify_qty"] or "-",
                r["warehouse_qty"] or "-", r["difference"] or "-"))
    print("")
    print("Report: %s" % args.out)
    return 1 if out else 0


if __name__ == "__main__":
    sys.exit(main())
