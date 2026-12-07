#!/usr/bin/env python3
"""Regenerates the tabular sample data (CSV + table definitions) and prints the
reference answers used in questions.json.

All content is invented for this test: the companies, customers, suppliers,
products and figures do not describe any real organisation or person.

Usage: python3 generate.py            (rewrites glue-en/, glue-zh/, jdbc-postgres/seed.sql)
       python3 generate.py --answers  (only prints the reference answers)
"""

from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------- English (Glue)
EN_CUSTOMERS = [  # customer_id, customer_name, city, segment, signup_date
    ("C001", "Stonebridge Outdoor Co-op", "Portland", "Wholesale", "2024-01-15"),
    ("C002", "Vale Street Climbing Gym", "Denver", "Wholesale", "2024-02-03"),
    ("C003", "Marsh Hollow Scout Troop", "Austin", "Retail", "2024-02-20"),
    ("C004", "Quill and Compass Books", "Portland", "Retail", "2024-03-11"),
    ("C005", "Pike Ridge Hiking Club", "Denver", "Retail", "2024-04-02"),
    ("C006", "Wren Lake Summer Camp", "Austin", "Wholesale", "2024-04-18"),
    ("C007", "Harlow Bay Kayak Rentals", "Seattle", "Wholesale", "2024-05-06"),
    ("C008", "Linden Court School", "Seattle", "Retail", "2024-05-22"),
]
EN_PRODUCTS = [  # product_id, product_name, category, unit_price
    ("P100", "Trail Backpack 40L", "Bags", "129.00"),
    ("P101", "Canvas Duffel", "Bags", "89.50"),
    ("P200", "Alpine Tent 2P", "Shelter", "349.00"),
    ("P201", "Ultralight Tarp", "Shelter", "119.00"),
    ("P300", "Insulated Bottle 1L", "Accessories", "32.00"),
    ("P301", "Headlamp Pro", "Accessories", "54.50"),
]
EN_ORDERS = [  # order_id, customer_id, product_id, order_date, quantity, status
    (5001, "C001", "P100", "2025-01-08", 10, "PAID"),
    (5002, "C001", "P200", "2025-01-21", 4, "PAID"),
    (5003, "C002", "P301", "2025-01-30", 20, "PAID"),
    (5004, "C003", "P300", "2025-02-04", 6, "PAID"),
    (5005, "C004", "P101", "2025-02-11", 2, "CANCELLED"),
    (5006, "C005", "P201", "2025-02-17", 3, "PAID"),
    (5007, "C006", "P200", "2025-02-25", 8, "PAID"),
    (5008, "C007", "P100", "2025-03-03", 15, "PAID"),
    (5009, "C008", "P300", "2025-03-09", 12, "PENDING"),
    (5010, "C002", "P101", "2025-03-14", 10, "PAID"),
    (5011, "C003", "P301", "2025-03-20", 2, "PAID"),
    (5012, "C004", "P300", "2025-03-27", 5, "PAID"),
    (5013, "C005", "P100", "2025-04-02", 1, "PAID"),
    (5014, "C006", "P201", "2025-04-10", 10, "PENDING"),
    (5015, "C007", "P200", "2025-04-16", 5, "PAID"),
    (5016, "C008", "P101", "2025-04-23", 3, "PAID"),
    (5017, "C001", "P301", "2025-05-05", 12, "PAID"),
    (5018, "C002", "P200", "2025-05-12", 2, "CANCELLED"),
    (5019, "C006", "P100", "2025-05-19", 6, "PAID"),
    (5020, "C007", "P300", "2025-05-28", 30, "PAID"),
]

# ---------------------------------------------------------------- Chinese (Glue)
ZH_CUSTOMERS = [  # 客户编号, 客户名称, 城市, 客户类型, 注册日期
    ("K001", "云岭茶馆", "银川", "批发", "2024-01-10"),
    ("K002", "望江书店", "成都", "零售", "2024-02-14"),
    ("K003", "青石巷民宿", "杭州", "零售", "2024-03-05"),
    ("K004", "贺兰山房餐厅", "银川", "批发", "2024-03-22"),
    ("K005", "长安驿站酒店", "西安", "批发", "2024-04-09"),
    ("K006", "锦里手作店", "成都", "零售", "2024-05-01"),
]
ZH_PRODUCTS = [  # 产品编号, 产品名称, 品类, 单价
    ("T100", "明前龙井", "绿茶", "320.00"),
    ("T101", "碧螺春", "绿茶", "260.00"),
    ("T200", "正山小种", "红茶", "180.00"),
    ("T201", "滇红金芽", "红茶", "150.00"),
    ("T300", "八宝茶礼盒", "花草茶", "98.00"),
]
ZH_ORDERS = [  # 订单编号, 客户编号, 产品编号, 下单日期, 数量, 状态
    (8001, "K001", "T100", "2025-01-06", 10, "已支付"),
    (8002, "K001", "T300", "2025-01-18", 40, "已支付"),
    (8003, "K002", "T101", "2025-01-25", 2, "已支付"),
    (8004, "K003", "T200", "2025-02-08", 5, "已支付"),
    (8005, "K004", "T300", "2025-02-15", 60, "已支付"),
    (8006, "K005", "T201", "2025-02-27", 20, "待支付"),
    (8007, "K006", "T100", "2025-03-04", 1, "已取消"),
    (8008, "K004", "T200", "2025-03-12", 12, "已支付"),
    (8009, "K005", "T100", "2025-03-21", 8, "已支付"),
    (8010, "K002", "T300", "2025-04-02", 6, "已支付"),
    (8011, "K003", "T101", "2025-04-11", 3, "待支付"),
    (8012, "K001", "T201", "2025-04-20", 15, "已支付"),
    (8013, "K005", "T300", "2025-05-08", 30, "已支付"),
    (8014, "K006", "T200", "2025-05-17", 2, "已支付"),
]

# ------------------------------------------------------------ PostgreSQL (JDBC)
PG_SUPPLIERS = [  # supplier_id, supplier_name, country, city, rating
    (1, "Cedar Peak Textiles", "Canada", "Calgary", 4),
    (2, "Northlight Alloys", "Norway", "Bergen", 5),
    (3, "贺兰纺织厂", "China", "银川", 4),
    (4, "西岭户外用品厂", "China", "成都", 3),
    (5, "Blue Heron Plastics", "USA", "Tacoma", 2),
]
PG_WAREHOUSES = [  # warehouse_id, warehouse_name, city, capacity_units
    (10, "Portland Central", "Portland", 5000),
    (11, "Denver Foothills", "Denver", 3200),
    (12, "银川西夏仓", "银川", 2400),
]
PG_SHIPMENTS = [  # shipment_id, supplier_id, warehouse_id, product_id, shipped_on, units, unit_cost, status, remark
    (9001, 1, 10, "P100", "2025-01-03", 200, "61.00", "DELIVERED", "on time"),
    (9002, 1, 11, "P101", "2025-01-17", 150, "40.50", "DELIVERED", "on time"),
    (9003, 2, 10, "P200", "2025-01-29", 60, "171.00", "DELIVERED", "two days late"),
    (9004, 3, 12, "P201", "2025-02-06", 120, "52.00", "DELIVERED", "按时到货"),
    (9005, 3, 10, "P100", "2025-02-19", 180, "58.50", "DELIVERED", "外箱轻微破损"),
    (9006, 4, 12, "P301", "2025-03-02", 300, "22.00", "DELIVERED", "按时到货"),
    (9007, 5, 11, "P300", "2025-03-15", 500, "11.20", "DELIVERED", "on time"),
    (9008, 2, 11, "P200", "2025-03-28", 40, "175.00", "IN_TRANSIT", "customs hold"),
    (9009, 4, 12, "P301", "2025-04-09", 250, "21.50", "DELIVERED", "延迟三天"),
    (9010, 5, 10, "P300", "2025-04-22", 400, "11.00", "DELAYED", "carrier strike"),
    (9011, 1, 10, "P100", "2025-05-06", 220, "60.00", "DELIVERED", "on time"),
    (9012, 3, 12, "P201", "2025-05-20", 90, "53.00", "IN_TRANSIT", "运输中"),
]


def money(x: Decimal) -> str:
    return f"{x:.2f}"


def build_orders(orders, products):
    price = {p[0]: Decimal(p[3]) for p in products}
    return [(o[0], o[1], o[2], o[3], o[4], money(price[o[2]] * o[4]), o[5]) for o in orders]


def write_csv(path: Path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


# These tables get no description and no column comments in the catalog, so the AI
# enrichment has to write the business description itself (acceptance item 4); for the
# others the catalog text is authoritative and enrichment only adds synonyms and terms.
NO_CATALOG_TEXT = {"products", "产品", "chanpin"}


def table_def(name, cols, comment):
    """Glue TableInput minus the S3 location (filled in by tools/fixtures.py)."""
    if name in NO_CATALOG_TEXT:
        comment, cols = "", [(n, t, "") for n, t, _c in cols]
    return {
        "Name": name,
        **({"Description": comment} if comment else {}),
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "csv", "skip.header.line.count": "1", "EXTERNAL": "TRUE"},
        "StorageDescriptor": {
            "Columns": [{"Name": n, "Type": t, **({"Comment": c} if c else {})} for n, t, c in cols],
            "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
            "SerdeInfo": {
                "SerializationLibrary": "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe",
                "Parameters": {"field.delim": ",", "serialization.format": ","},
            },
        },
    }


def ddl(db, tables):
    out = [f"-- Athena DDL. Replace <DATA_BUCKET> and <PREFIX>.\nCREATE DATABASE IF NOT EXISTS `{db}`;\n"]
    for folder, t in tables:
        cols = ",\n".join(
            f"  `{c['Name']}` {c['Type']}" + (f" COMMENT '{c['Comment']}'" if c.get("Comment") else "")
            for c in t["StorageDescriptor"]["Columns"]
        )
        out.append(
            f"CREATE EXTERNAL TABLE IF NOT EXISTS `{db}`.`{t['Name']}` (\n{cols}\n)\n"
            + (f"COMMENT '{t['Description']}'\n" if t.get("Description") else "")
            + "ROW FORMAT DELIMITED FIELDS TERMINATED BY ','\n"
            "STORED AS TEXTFILE\n"
            f"LOCATION 's3://<DATA_BUCKET>/<PREFIX>/{folder}/'\n"
            "TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');\n"
        )
    return "\n".join(out)


def generate():
    en_orders = build_orders(EN_ORDERS, EN_PRODUCTS)
    zh_orders = build_orders(ZH_ORDERS, ZH_PRODUCTS)

    # ---- English
    d = HERE / "glue-en"
    write_csv(
        d / "customers/customers.csv", ["customer_id", "customer_name", "city", "segment", "signup_date"], EN_CUSTOMERS
    )
    write_csv(d / "products/products.csv", ["product_id", "product_name", "category", "unit_price"], EN_PRODUCTS)
    write_csv(
        d / "orders/orders.csv",
        ["order_id", "customer_id", "product_id", "order_date", "quantity", "amount", "status"],
        en_orders,
    )
    en_tables = [
        (
            "customers",
            table_def(
                "customers",
                [
                    ("customer_id", "string", "Customer key, C001.."),
                    ("customer_name", "string", "Name of the buying organisation"),
                    ("city", "string", "City of the customer"),
                    ("segment", "string", "Wholesale or Retail"),
                    ("signup_date", "date", "Date the account was opened"),
                ],
                "Customers of Harbor Lane Outfitters (invented test data)",
            ),
        ),
        (
            "products",
            table_def(
                "products",
                [
                    ("product_id", "string", "Product key, P100.."),
                    ("product_name", "string", "Product name"),
                    ("category", "string", "Bags, Shelter or Accessories"),
                    ("unit_price", "decimal(10,2)", "List price in USD"),
                ],
                "Product catalogue (invented test data)",
            ),
        ),
        (
            "orders",
            table_def(
                "orders",
                [
                    ("order_id", "int", "Order key"),
                    ("customer_id", "string", "References customers.customer_id"),
                    ("product_id", "string", "References products.product_id"),
                    ("order_date", "date", "Date the order was placed"),
                    ("quantity", "int", "Units ordered"),
                    ("amount", "decimal(10,2)", "Order value in USD = quantity x unit_price"),
                    ("status", "string", "PAID, PENDING or CANCELLED"),
                ],
                "Sales orders, one product per order (invented test data)",
            ),
        ),
    ]
    (d / "tables.json").write_text(
        json.dumps(
            {
                "database_description": "Harbor Lane Outfitters sales (invented E2E test data)",
                "tables": [{"folder": f, "table": t} for f, t in en_tables],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (d / "ddl.sql").write_text(ddl("<DATABASE>", en_tables), encoding="utf-8")

    # ---- Chinese: one set of CSV files, two sets of table definitions
    d = HERE / "glue-zh"
    write_csv(d / "customers/customers.csv", ["客户编号", "客户名称", "城市", "客户类型", "注册日期"], ZH_CUSTOMERS)
    write_csv(d / "products/products.csv", ["产品编号", "产品名称", "品类", "单价"], ZH_PRODUCTS)
    write_csv(
        d / "orders/orders.csv", ["订单编号", "客户编号", "产品编号", "下单日期", "数量", "金额", "状态"], zh_orders
    )
    zh_native = [
        (
            "customers",
            table_def(
                "客户",
                [
                    ("客户编号", "string", "客户主键，K001 起"),
                    ("客户名称", "string", "采购单位名称"),
                    ("城市", "string", "客户所在城市"),
                    ("客户类型", "string", "批发或零售"),
                    ("注册日期", "date", "开户日期"),
                ],
                "青禾茶业的客户（虚构测试数据）",
            ),
        ),
        (
            "products",
            table_def(
                "产品",
                [
                    ("产品编号", "string", "产品主键，T100 起"),
                    ("产品名称", "string", "产品名称"),
                    ("品类", "string", "绿茶、红茶或花草茶"),
                    ("单价", "decimal(10,2)", "标价，人民币元"),
                ],
                "产品目录（虚构测试数据）",
            ),
        ),
        (
            "orders",
            table_def(
                "订单",
                [
                    ("订单编号", "int", "订单主键"),
                    ("客户编号", "string", "关联 客户.客户编号"),
                    ("产品编号", "string", "关联 产品.产品编号"),
                    ("下单日期", "date", "下单日期"),
                    ("数量", "int", "购买数量"),
                    ("金额", "decimal(10,2)", "订单金额（元）= 数量 × 单价"),
                    ("状态", "string", "已支付、待支付或已取消"),
                ],
                "销售订单，每单一种产品（虚构测试数据）",
            ),
        ),
    ]
    zh_ascii = [
        (
            "customers",
            table_def(
                "kehu",
                [
                    ("kehu_bianhao", "string", "客户编号，主键，K001 起"),
                    ("kehu_mingcheng", "string", "客户名称（采购单位名称）"),
                    ("chengshi", "string", "客户所在城市"),
                    ("kehu_leixing", "string", "客户类型：批发或零售"),
                    ("zhuce_riqi", "date", "注册日期（开户日期）"),
                ],
                "客户表：青禾茶业的客户（虚构测试数据）",
            ),
        ),
        (
            "products",
            table_def(
                "chanpin",
                [
                    ("chanpin_bianhao", "string", "产品编号，主键，T100 起"),
                    ("chanpin_mingcheng", "string", "产品名称"),
                    ("pinlei", "string", "品类：绿茶、红茶或花草茶"),
                    ("danjia", "decimal(10,2)", "单价，人民币元"),
                ],
                "产品表：产品目录（虚构测试数据）",
            ),
        ),
        (
            "orders",
            table_def(
                "dingdan",
                [
                    ("dingdan_bianhao", "int", "订单编号，主键"),
                    ("kehu_bianhao", "string", "客户编号，关联 kehu.kehu_bianhao"),
                    ("chanpin_bianhao", "string", "产品编号，关联 chanpin.chanpin_bianhao"),
                    ("xiadan_riqi", "date", "下单日期"),
                    ("shuliang", "int", "数量"),
                    ("jine", "decimal(10,2)", "金额（元）= 数量 × 单价"),
                    ("zhuangtai", "string", "状态：已支付、待支付或已取消"),
                ],
                "订单表：销售订单，每单一种产品（虚构测试数据）",
            ),
        ),
    ]
    for fname, tables, note in (
        ("tables.zh-names.json", zh_native, "中文表名与列名"),
        ("tables.ascii-names.json", zh_ascii, "拼音表名与列名，中文注释与中文取值"),
    ):
        (d / fname).write_text(
            json.dumps(
                {
                    "database_description": f"青禾茶业销售数据（虚构的端到端测试数据；{note}）",
                    "tables": [{"folder": f, "table": t} for f, t in tables],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
    (d / "ddl.zh-names.sql").write_text(ddl("<DATABASE>", zh_native), encoding="utf-8")
    (d / "ddl.ascii-names.sql").write_text(ddl("<DATABASE>", zh_ascii), encoding="utf-8")

    # ---- PostgreSQL seed
    def q(v):
        return str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"

    lines = [
        "-- Seed data for e2e_supply (invented test data). Run after schema.sql.",
        "BEGIN;",
        "SET search_path TO e2e_supply;",
        "TRUNCATE shipments, warehouses, suppliers;",
    ]
    for name, cols, rows in (
        ("suppliers", "supplier_id, supplier_name, country, city, rating", PG_SUPPLIERS),
        ("warehouses", "warehouse_id, warehouse_name, city, capacity_units", PG_WAREHOUSES),
        (
            "shipments",
            "shipment_id, supplier_id, warehouse_id, product_id, shipped_on, units, unit_cost, status, remark",
            PG_SHIPMENTS,
        ),
    ):
        lines.append(f"INSERT INTO {name} ({cols}) VALUES")
        lines.append(",\n".join("  (" + ", ".join(q(v) for v in r) + ")" for r in rows) + ";")
    lines.append("COMMIT;")
    (HERE / "jdbc-postgres/seed.sql").parent.mkdir(exist_ok=True)
    (HERE / "jdbc-postgres/seed.sql").write_text("\n".join(lines) + "\n", encoding="utf-8")


def answers():
    out = {}
    for tag, customers, products, orders, paid in (
        ("en", EN_CUSTOMERS, EN_PRODUCTS, EN_ORDERS, "PAID"),
        ("zh", ZH_CUSTOMERS, ZH_PRODUCTS, ZH_ORDERS, "已支付"),
    ):
        rows = build_orders(orders, products)
        cust = {c[0]: c for c in customers}
        prod = {p[0]: p for p in products}
        paid_rows = [r for r in rows if r[6] == paid]
        by_city, by_cat, by_cust, by_prod_units = (
            defaultdict(Decimal),
            defaultdict(Decimal),
            defaultdict(Decimal),
            defaultdict(int),
        )
        for r in paid_rows:
            by_city[cust[r[1]][2]] += Decimal(r[5])
            by_cat[prod[r[2]][2]] += Decimal(r[5])
            by_cust[cust[r[1]][1]] += Decimal(r[5])
            by_prod_units[prod[r[2]][1]] += r[4]
        status = defaultdict(int)
        for r in rows:
            status[r[6]] += 1
        out[tag] = {
            "orders_total": len(rows),
            "orders_by_status": dict(status),
            "paid_revenue_total": money(sum(Decimal(r[5]) for r in paid_rows)),
            "paid_revenue_by_city": {k: money(v) for k, v in sorted(by_city.items(), key=lambda kv: -kv[1])},
            "paid_revenue_by_category": {k: money(v) for k, v in sorted(by_cat.items(), key=lambda kv: -kv[1])},
            "paid_revenue_by_customer": {k: money(v) for k, v in sorted(by_cust.items(), key=lambda kv: -kv[1])},
            "paid_units_by_product": dict(sorted(by_prod_units.items(), key=lambda kv: -kv[1])),
            "customers_by_city": {c: sum(1 for x in customers if x[2] == c) for c in sorted({x[2] for x in customers})},
        }
    sup = {s[0]: s for s in PG_SUPPLIERS}
    wh = {w[0]: w for w in PG_WAREHOUSES}
    units_by_sup, cost_by_sup, units_by_wh, st = (
        defaultdict(int),
        defaultdict(Decimal),
        defaultdict(int),
        defaultdict(int),
    )
    for s in PG_SHIPMENTS:
        st[s[7]] += 1
        if s[7] == "DELIVERED":
            units_by_sup[sup[s[1]][1]] += s[5]
            cost_by_sup[sup[s[1]][1]] += Decimal(s[6]) * s[5]
            units_by_wh[wh[s[2]][1]] += s[5]
    out["pg"] = {
        "shipments_total": len(PG_SHIPMENTS),
        "shipments_by_status": dict(st),
        "delivered_units_by_supplier": dict(sorted(units_by_sup.items(), key=lambda kv: -kv[1])),
        "delivered_cost_by_supplier": {k: money(v) for k, v in sorted(cost_by_sup.items(), key=lambda kv: -kv[1])},
        "delivered_units_by_warehouse": dict(sorted(units_by_wh.items(), key=lambda kv: -kv[1])),
        "delivered_units_total": sum(units_by_sup.values()),
        "suppliers_in_china": [s[1] for s in PG_SUPPLIERS if s[2] == "China"],
        "suppliers_rating_ge_4": [s[1] for s in PG_SUPPLIERS if s[4] >= 4],
    }
    return out


if __name__ == "__main__":
    if "--answers" not in sys.argv:
        generate()
    print(json.dumps(answers(), indent=2, ensure_ascii=False))
