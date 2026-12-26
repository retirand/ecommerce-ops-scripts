#!/usr/bin/env python3
"""Build a Shopify URL redirects import CSV (Redirect from,Redirect to).

Uses only the Python standard library. See --help for usage and exit codes.
"""

import argparse
import csv
import io
import sys
from collections import OrderedDict, defaultdict
from urllib.parse import urlsplit

VERSION = "1.0.0"

OUTPUT_HEADERS = ["Redirect from", "Redirect to"]
REJECTED_HEADERS = ["line", "old_url", "new_url", "reason"]

# Paths Shopify reserves. A redirect cannot be created from these.
FIXED_EXACT = {"/products", "/collections", "/collections/all"}
FIXED_PREFIXES = ("/cart", "/checkout", "/admin", "/apps", "/orders")

OLD_CANDIDATES = ["old_url", "old", "from", "redirect from", "source", "legacy_url", "url"]
NEW_CANDIDATES = ["new_url", "new", "to", "redirect to", "target", "destination"]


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


def split_url(value):
    """Return (path_with_query, had_host). Adds a leading slash when missing."""
    v = value.strip()
    if v.startswith("//"):
        v = "https:" + v
    parts = urlsplit(v)
    had_host = bool(parts.scheme or parts.netloc)
    if had_host:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
    else:
        # Drop fragment from relative paths.
        path = v.split("#", 1)[0].strip()
    if path and not path.startswith("/"):
        path = "/" + path
    return path, had_host


def normalize_target(value):
    v = value.strip()
    if v.startswith("//"):
        v = "https:" + v
    parts = urlsplit(v)
    if parts.scheme in ("http", "https") and parts.netloc:
        return v
    if v.lower().startswith(("mailto:", "tel:")):
        return v
    path = v.split("#", 1)[0].strip()
    frag = v.split("#", 1)[1] if "#" in v else ""
    if path and not path.startswith("/"):
        path = "/" + path
    return path + ("#" + frag if frag else "")


def is_fixed_path(path):
    p = path.split("?", 1)[0].rstrip("/").lower() or "/"
    if p in FIXED_EXACT:
        return True
    for prefix in FIXED_PREFIXES:
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


def path_key(path):
    """Compare paths ignoring a trailing slash (except the root)."""
    base, sep, query = path.partition("?")
    if len(base) > 1:
        base = base.rstrip("/")
    return (base + sep + query).lower()


def pick_column(headers, requested, candidates, fallback_index, label):
    lower = {h.strip().lower(): h for h in headers}
    if requested:
        if requested in headers:
            return headers.index(requested)
        if requested.strip().lower() in lower:
            return headers.index(lower[requested.strip().lower()])
        raise InputError("Column '%s' (%s) not found. Columns: %s"
                         % (requested, label, ", ".join(headers)))
    for c in candidates:
        if c in lower:
            return headers.index(lower[c])
    if len(headers) > fallback_index:
        return fallback_index
    raise InputError("Could not find the %s column" % label)


EPILOG = """exit codes:
  0  finished; the redirects file was written (some rows may be rejected)
  1  finished, but no valid redirects were produced
  2  input could not be read or parsed, columns were not found, or output
     could not be written

Rejected rows are listed on the terminal and, with --rejected, written to a
CSV with columns: line, old_url, new_url, reason.
"""


def build_parser():
    p = argparse.ArgumentParser(
        prog="shopify_redirect_builder.py",
        description="Turn a list of old and new URLs into a Shopify URL redirects "
                    "import CSV with headers: Redirect from,Redirect to.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("input", help="CSV of old and new URLs")
    p.add_argument("-o", "--output", metavar="PATH", default="redirects.csv",
                   help="output CSV path (default: redirects.csv)")
    p.add_argument("--old-col", metavar="NAME", help="column holding old URLs")
    p.add_argument("--new-col", metavar="NAME", help="column holding new URLs")
    p.add_argument("--rejected", metavar="PATH",
                   help="write skipped or invalid rows with reasons to PATH")
    p.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        text = read_text(args.input)
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=detect_delimiter(text))
        records = []
        for rec in reader:
            records.append((reader.line_num, rec))
    except InputError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except csv.Error as exc:
        print("error: CSV parse error: %s" % exc, file=sys.stderr)
        return 2

    if not records:
        print("error: input file is empty", file=sys.stderr)
        return 2

    headers = [h.strip() for h in records[0][1]]
    try:
        old_i = pick_column(headers, args.old_col, OLD_CANDIDATES, 0, "old URL")
        new_i = pick_column(headers, args.new_col, NEW_CANDIDATES, 1, "new URL")
    except InputError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if old_i == new_i:
        print("error: old and new URL columns are the same column", file=sys.stderr)
        return 2

    rejected = []  # (line, old, new, reason)
    candidates = []  # dicts
    total = 0

    for line, rec in records[1:]:
        if not rec or all(c.strip() == "" for c in rec):
            continue
        total += 1
        old = rec[old_i].strip() if old_i < len(rec) else ""
        new = rec[new_i].strip() if new_i < len(rec) else ""
        try:
            if not old:
                rejected.append((line, old, new, "old URL is empty"))
                continue
            if not new:
                rejected.append((line, old, new, "new URL is empty"))
                continue
            src, _ = split_url(old)
            dst = normalize_target(new)
            if not src or src == "/":
                if src != "/":
                    rejected.append((line, old, new, "old URL has no path"))
                    continue
            if any(ch.isspace() for ch in src):
                rejected.append((line, old, new, "old URL contains spaces"))
                continue
            if is_fixed_path(src):
                rejected.append((line, old, new,
                                 "old path %s is reserved by Shopify and cannot be redirected" % src))
                continue
            if path_key(src) == path_key(dst.split("#", 1)[0]):
                rejected.append((line, old, new, "self-redirect: old and new path are the same"))
                continue
            candidates.append({"line": line, "old": old, "new": new, "src": src, "dst": dst})
        except Exception as exc:
            rejected.append((line, old, new, "could not parse row: %s" % exc))

    # Duplicate and conflicting sources.
    by_src = OrderedDict()
    for c in candidates:
        by_src.setdefault(path_key(c["src"]), []).append(c)
    kept = []
    duplicates = 0
    for key, group in by_src.items():
        targets = {path_key(g["dst"]) for g in group}
        if len(targets) > 1:
            for g in group:
                rejected.append((g["line"], g["old"], g["new"],
                                 "conflicting redirects: %s points to more than one target" % g["src"]))
            continue
        kept.append(group[0])
        for g in group[1:]:
            duplicates += 1
            rejected.append((g["line"], g["old"], g["new"],
                             "duplicate of line %d" % group[0]["line"]))

    # Loops: follow chains until a repeat or an exit.
    mapping = {path_key(k["src"]): path_key(k["dst"].split("#", 1)[0]) for k in kept}
    in_loop = set()
    for start in mapping:
        seen = []
        cur = start
        while cur in mapping:
            if cur in seen:
                cycle = seen[seen.index(cur):]
                in_loop.update(cycle)
                break
            seen.append(cur)
            cur = mapping[cur]
    final = []
    for k in kept:
        if path_key(k["src"]) in in_loop:
            rejected.append((k["line"], k["old"], k["new"],
                             "redirect loop: %s eventually redirects back to itself" % k["src"]))
        else:
            final.append(k)

    rejected.sort(key=lambda r: r[0])

    try:
        with open(args.output, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(OUTPUT_HEADERS)
            for k in final:
                w.writerow([k["src"], k["dst"]])
        if args.rejected:
            with open(args.rejected, "w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, lineterminator="\n")
                w.writerow(REJECTED_HEADERS)
                for r in rejected:
                    w.writerow(list(r))
    except OSError as exc:
        print("error: cannot write output: %s" % exc.strerror or exc, file=sys.stderr)
        return 2

    print("Input rows: %d" % total)
    print("Redirects written: %d" % len(final))
    print("Duplicate rows removed: %d" % duplicates)
    print("Rows rejected: %d" % (len(rejected) - duplicates))
    for line, old, new, reason in rejected:
        print("  line %d: %s -> %s: %s" % (line, old, new, reason))
    print("Output: %s" % args.output)
    if args.rejected:
        print("Rejected rows: %s" % args.rejected)
    return 0 if final else 1


if __name__ == "__main__":
    sys.exit(main())
