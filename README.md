# ecommerce-ops-scripts

Three small command-line tools for Shopify store operations:

| Script | What it does |
| --- | --- |
| `scripts/shopify_csv_audit.py` | Audits a Shopify product CSV for common import blockers and warnings, and can write a normalized copy. |
| `scripts/shopify_redirect_builder.py` | Turns a list of old and new URLs into a Shopify URL redirects import CSV (`Redirect from,Redirect to`). |
| `scripts/sku_inventory_reconcile.py` | Compares a Shopify inventory export with a warehouse, 3PL, or supplier stock file and lists SKU and quantity mismatches. |

## Checking a Shopify CSV prepared with AI

If AI helped turn a supplier spreadsheet into a Shopify CSV, check the output for duplicate variants. Our [free Shopify CSV checker](https://saturn-csv.marinecacao512.chatgpt.site/?from=script) runs locally in your browser. Compare prices and SKUs with the supplier file yourself. The checker can flag a formatting problem, but it can’t tell whether a valid-looking price is the right one.

## Requirements

- Python 3.9 or newer
- No external packages. Everything uses the Python standard library.

Clone or download the repository, then run the scripts from the repository root. On macOS or Linux you can also run them directly, for example `./scripts/shopify_csv_audit.py --help`.

All sample files in `examples/` are synthetic demo data for a fictional store, Cascade Peak Demo Co.

## 1. Shopify product CSV audit

```bash
python3 scripts/shopify_csv_audit.py examples/sample-messy-products.csv
```

Checks include:

- Missing required headers (`Handle`, `Title`, `Variant Price`), duplicate headers, and rows with the wrong number of columns
- Empty handles, handles that are not lowercase and hyphenated, and product rows that are split into non-contiguous blocks
- Duplicate SKUs, duplicate variants, and exact duplicate rows
- Variant rows with an empty `Option1 Value`
- Variant or image rows that repeat product-level fields such as `Title`, `Tags`, or `Status`
- Price and compare-at price formatting (`$`, currency codes, thousands separators) and compare-at prices that are not higher than the price
- `Variant Grams` values with units such as `g`, `oz`, `kg`, or `lb`
- Boolean columns that are not `TRUE` or `FALSE` (`Published`, `Gift Card`, `Variant Requires Shipping`, `Variant Taxable`)
- `Status` values other than `active`, `draft`, or `archived`, and `Variant Inventory Policy` values other than `deny` or `continue`
- Tags separated by semicolons, duplicate tags, and stray spaces
- UTF-8 BOM, non-UTF-8 encodings, CRLF line endings, non-breaking spaces, and mojibake (double-encoded text)
- Unbalanced HTML tags in `Body (HTML)`
- Image positions that are not numbered 1, 2, 3, and so on

Each finding is labeled `BLOCKER` (likely to fail the import or create wrong products), `WARNING` (imports, but the data is messy or displays incorrectly), or `INFO` (cleanup suggestion).

Options:

- `--report-json PATH` writes a structured JSON report with a summary, counts per issue code, and every issue with its line number.
- `--fix OUTPUT.csv` writes a normalized copy: UTF-8 without BOM, LF line endings, comma delimited, clean handles, plain `0.00` prices, grams as numbers, `TRUE`/`FALSE` booleans, lowercase status values, comma-separated unique tags, repaired mojibake, closed simple HTML tags, product-level fields cleared on child rows, contiguous product rows, exact duplicate rows removed, and sequential image positions.
- `--quiet` prints only the summary.

`--fix` does not guess when a change needs a decision. Duplicate SKUs, missing option values, unknown status values, and rows without a handle stay in the output and are reported as remaining blockers.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | No blockers found. With `--fix`, no blockers remain in the output file. |
| 1 | One or more blockers found. With `--fix`, blockers remain after normalization. |
| 2 | The input could not be read or parsed, or an output file could not be written. |

Sample summary for the demo file:

```text
$ python3 scripts/shopify_csv_audit.py examples/sample-messy-products.csv --quiet
Rows checked: 14
Blockers: 5  Warnings: 62  Info: 8
```

With `--fix`:

```text
$ python3 scripts/shopify_csv_audit.py examples/sample-messy-products.csv --fix clean-products.csv --report-json audit-report.json
...
Rows checked: 14
Blockers: 5  Warnings: 62  Info: 8
Normalized CSV written to clean-products.csv
Blockers remaining after fix: 4
JSON report written to audit-report.json
```

If required headers are missing or duplicated, `--fix` does not write an output file and the exit code is 1.

The four remaining blockers in the demo file are a duplicate SKU (`CPD-JKT-BLK-S`), a beanie variant with no `Option1 Value`, a `Status` of `live`, and a row with an empty handle. The exact duplicate row is removed, so its duplicate-variant blocker goes away.

## 2. Bulk URL redirect builder

```bash
python3 scripts/shopify_redirect_builder.py examples/sample-legacy-urls.csv -o redirects.csv --rejected rejected.csv
```

The input is a CSV with old and new URLs. By default the script looks for columns named `old_url` and `new_url` (also `old`/`new`, `from`/`to`, or `Redirect from`/`Redirect to`), and otherwise uses the first two columns. Use `--old-col` and `--new-col` to name other columns.

Rules applied:

- `Redirect from` is reduced to a path: scheme, domain, and `#fragment` are removed, and a leading `/` is added when missing.
- Paths reserved by Shopify are rejected: `/products`, `/collections`, `/collections/all`, and `/cart`, `/checkout`, `/admin`, `/apps`, and `/orders` (including paths under them). Product and collection URLs such as `/products/old-handle` are allowed.
- Self-redirects (old and new path are the same) are rejected.
- Redirect loops, such as `A -> B -> A` or longer cycles, are rejected.
- Repeated `Redirect from` rows with the same target keep the first row. If the same `Redirect from` points to different targets, all of those rows are rejected as conflicting.
- `Redirect to` keeps full `http` or `https` URLs, so redirects to another domain still work. Relative targets get a leading `/`.

The output file is UTF-8 with LF line endings and the exact headers `Redirect from,Redirect to`, ready for Online Store > Navigation > URL Redirects > Import.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Finished and the redirects file was written. Some rows may be rejected. |
| 1 | Finished, but no valid redirects were produced. |
| 2 | The input could not be read or parsed, a column was not found, or an output file could not be written. |

Sample output:

```text
Input rows: 18
Redirects written: 6
Duplicate rows removed: 1
Rows rejected: 11
  line 5: /cart -> /collections/all: old path /cart is reserved by Shopify and cannot be redirected
  line 6: /collections -> /collections/outdoor-gear: old path /collections is reserved by Shopify and cannot be redirected
  line 7: /products -> /collections/all: old path /products is reserved by Shopify and cannot be redirected
  line 8: /admin/products -> /products/timber-enamel-mug: old path /admin/products is reserved by Shopify and cannot be redirected
  line 9: https://legacy-store.example.com/checkout -> /cart: old path /checkout is reserved by Shopify and cannot be redirected
  line 10: /sale-page -> /sale-page: self-redirect: old and new path are the same
  line 11: /loop-a -> /loop-b: redirect loop: /loop-a eventually redirects back to itself
  line 12: /loop-b -> /loop-a: redirect loop: /loop-b eventually redirects back to itself
  line 13: /dup-item -> /products/alpine-daypack-22l: conflicting redirects: /dup-item points to more than one target
  line 14: /dup-item -> /products/alpine-daypack-22l-moss: conflicting redirects: /dup-item points to more than one target
  line 16: /dup-same -> /products/ridge-line-hiking-socks: duplicate of line 15
  line 19: /missing-target -> : new URL is empty
Output: redirects.csv
Rejected rows: rejected.csv
```

```text
$ cat redirects.csv
Redirect from,Redirect to
/shop/cascade-trail-jacket,/products/cascade-trail-jacket
/beanie,/products/summit-merino-beanie
/old-socks/,/products/ridge-line-hiking-socks
/dup-same,/products/ridge-line-hiking-socks
/products/alpine-tent?ref=old,/products/alpine-tent
/blog/old-trail-guide,https://example.com/pages/trail-guide
```

## 3. SKU and inventory reconciliation

```bash
python3 scripts/sku_inventory_reconcile.py examples/sample-shopify-inventory.csv examples/sample-warehouse-stock.csv --out discrepancies.csv
```

Options:

| Option | Default |
| --- | --- |
| `--shopify-sku COL` | `Variant SKU`, then `SKU` |
| `--shopify-qty COL` | `Variant Inventory Qty`, then `Available`, `On hand`, `Quantity` |
| `--warehouse-sku COL` | `SKU`, then `Variant SKU`, `Item` |
| `--warehouse-qty COL` | `Quantity`, then `Qty`, `Stock`, `Available` |
| `--threshold N` | `0`. Differences up to N units are ignored. |
| `--case-sensitive` | Off. By default SKUs match regardless of letter case. |
| `--out PATH` | `discrepancies.csv` |

Detected issues:

- `missing_in_shopify`: SKU is in the warehouse file but not in Shopify
- `missing_in_warehouse`: SKU is in Shopify but not in the warehouse file
- `duplicate_sku_shopify` and `duplicate_sku_warehouse`
- `negative_qty_*`, `non_numeric_qty_*`, and `missing_qty_*`
- `blank_sku_shopify` and `blank_sku_warehouse`
- `quantity_mismatch`: absolute difference is greater than `--threshold`

When a SKU appears more than once on one side, its quantities are added together before comparison. `difference` is Shopify quantity minus warehouse quantity.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | No discrepancies found. |
| 1 | One or more discrepancies found. |
| 2 | An input could not be read or parsed, a column was not found, or the output could not be written. |

Sample output:

```text
Shopify SKUs: 13
Warehouse SKUs: 16
Threshold: 0
Discrepancies: 11
  blank_sku_shopify: 1
  blank_sku_warehouse: 1
  duplicate_sku_shopify: 1
  missing_in_shopify: 3
  negative_qty_shopify: 1
  negative_qty_warehouse: 1
  non_numeric_qty_shopify: 1
  quantity_mismatch: 2

SKU                ISSUE                       SHOPIFY  WAREHOUSE   DIFF
-                  blank_sku_shopify                 -          -      -
-                  blank_sku_warehouse               -          -      -
CPD-BTL-18         missing_in_shopify                -         22      -
CPD-BTL-24         non_numeric_qty_shopify           -          -      -
CPD-GLV-001        negative_qty_warehouse            -          -      -
CPD-GLV-001        missing_in_shopify                -         -2      -
CPD-HAT-001        missing_in_shopify                -         17      -
CPD-JKT-BLK-M      quantity_mismatch                 8         11     -3
CPD-PCK-SLT        duplicate_sku_shopify             -          -      -
CPD-SCK-L          negative_qty_shopify              -          -      -
CPD-SCK-M          quantity_mismatch                40         38      2

Report: discrepancies.csv
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## More

Custom catalog cleanup and store operations automation: [ops portfolio](https://ops-portfolio-5.apps.grok.bot).

## License

MIT License. See [LICENSE](LICENSE). Copyright (c) 2026 retirand.
