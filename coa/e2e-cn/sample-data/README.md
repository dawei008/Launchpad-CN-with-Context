# Sample data for the acceptance run

Everything here is invented for testing. "Harbor Lane Outfitters" and "青禾茶业" are not
real companies; customers and suppliers are fictional organisations, and no personal data
is included.

| Path | What | Used by item |
|---|---|---|
| `glue-en/` | 3 CSV tables (customers 8, products 6, orders 20), `tables.json` (Glue table definitions), `ddl.sql` (Athena DDL, same tables) | 4a, 5, 6 |
| `glue-zh/` | 3 CSV tables with Chinese values (客户 6, 产品 5, 订单 14). Two interchangeable sets of definitions over the same files: `tables.zh-names.json` / `ddl.zh-names.sql` (Chinese table and column names) and `tables.ascii-names.json` / `ddl.ascii-names.sql` (pinyin names, Chinese comments) | 12 |
| `jdbc-postgres/` | `schema.sql` (schema `e2e_supply`: suppliers 5, warehouses 3, shipments 12; primary and foreign keys; comments), `seed.sql` | 4b, 6 |
| `docs-en/`, `docs-zh/` | 3 short documents each (`.md`, `.txt`) | 8, 12 |
| `questions.json` | Playground questions, expected tier, and what a correct answer must contain; metric definitions for the Tier 1 questions | 6, 8, 12 |
| `generate.py` | regenerates the CSV files, table definitions and `seed.sql`, and prints the reference figures | — |

Notes
- `products` (`产品`, `chanpin`) and the PostgreSQL table `warehouses` have no description and no column
  comments in the catalog on purpose: a description already in the catalog is kept as authoritative by COA
  (shown as "Source catalog"), so only an uncommented table shows an "AI-generated" business description.
- CSV files have a header line (`skip.header.line.count=1`), comma separator, no quoting
  (no value contains a comma), UTF-8, dates as `yyyy-MM-dd`.
- The S3 bucket holding Glue data must be named `<resource-prefix>-…`: the serve role may
  read non-Lake-Formation data only from such buckets (`serve-stack.ts`, "data source buckets").
- The Glue database must carry the tag `<resource-prefix>:namespace = <namespaceId>` (or `ALL`),
  and the JDBC credential secret the same tag, before the source is registered.
- `shipments.product_id` uses the same keys as `glue-en` `products.product_id`, so an ontology
  over both sources can relate them.
- Loading: `tools/fixtures.py create` (bucket, Glue databases, the PostgreSQL test database and its
  loader function; `RUNBOOK.md` §2). The runner adds the tag entries for the namespaces of its run.
