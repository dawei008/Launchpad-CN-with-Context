# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# ruff: noqa: E501 - one statement a line, as a writer gives it

"""Statements of the kind the writers produce for ordinary questions, none of which reads a denied column.

The measure of what a restricted caller loses when a statement runs as it is
written out from the judged tree (``coa_serve.tier2.judged_statement``): every
statement here is one such a caller is allowed, over ``orders``, ``customers``
and ``products`` with ``customers.ssn`` denied. Read by
``test_what_runs_is_what_was_judged.py`` and by ``coa/scripts/firewall_text_and_tree.py``.

Grouped by shape, so a refusal can be named by its kind.
"""

ORDINARY: dict[str, list[str]] = {
    "plain reads and filters": [
        "SELECT id, amount, status FROM orders WHERE status = 'paid'",
        "SELECT name, region FROM customers WHERE region IN ('east', 'west') ORDER BY name",
        "SELECT * FROM orders WHERE amount > 100 AND created_at >= DATE '2026-01-01' LIMIT 20",
        "SELECT id FROM orders WHERE note IS NOT NULL AND note <> ''",
        "SELECT DISTINCT region FROM customers",
        "SELECT id, amount FROM orders WHERE amount BETWEEN 10 AND 20",
        "SELECT name FROM customers WHERE name LIKE 'A%' OR lower(name) LIKE '%son'",
        "SELECT name FROM customers WHERE NOT (region = 'east') ORDER BY name DESC LIMIT 10 OFFSET 5",
        'SELECT "Order Id", "amount" FROM orders WHERE "Order Id" > 5',
        "SELECT o.id AS order_id, o.amount * 1.1 AS with_tax, -o.amount AS refund, o.amount % 7 FROM orders o",
        "SELECT id FROM orders WHERE status != 'void' -- only live orders",
    ],
    "aggregates and groups": [
        "SELECT count(*) FROM orders",
        "SELECT status, count(*) AS n, sum(amount) AS total, avg(amount), min(amount), max(amount) FROM orders GROUP BY status",
        "SELECT region, count(DISTINCT id) FROM customers GROUP BY region HAVING count(*) > 10 ORDER BY 2 DESC",
        "SELECT status, sum(amount) FROM orders GROUP BY 1 ORDER BY sum(amount) DESC LIMIT 5",
        "SELECT count(*) FILTER (WHERE status = 'paid'), count_if(amount > 100) FROM orders",
        "SELECT approx_distinct(customer_id), approx_percentile(amount, 0.5) FROM orders",
        "SELECT status, array_agg(id), max_by(id, amount), min_by(id, amount) FROM orders GROUP BY status",
        "SELECT region, stddev(credit), variance(credit), corr(credit, age) FROM customers GROUP BY region",
        "SELECT coalesce(region, 'unknown') AS region, sum(CASE WHEN age >= 18 THEN 1 ELSE 0 END) FROM customers GROUP BY 1",
        "SELECT status, listagg(note, ', ') WITHIN GROUP (ORDER BY id) FROM orders GROUP BY status",
        "SELECT status, region, sum(amount) FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY ROLLUP (status, region)",
    ],
    "joins": [
        "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id",
        "SELECT c.name, sum(o.amount) FROM customers c LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.name",
        "SELECT o.id, p.title FROM orders o INNER JOIN products p ON p.id = o.product_id WHERE p.price > 10",
        "SELECT c.name FROM customers c LEFT OUTER JOIN orders o ON o.customer_id = c.id WHERE o.id IS NULL",
        "SELECT a.id, b.id FROM orders a CROSS JOIN products b LIMIT 10",
        "SELECT o.id, c.name, p.title FROM orders o JOIN customers c ON c.id = o.customer_id JOIN products p ON p.id = o.product_id",
        "SELECT c.name, o.amount FROM customers c FULL OUTER JOIN orders o ON o.customer_id = c.id",
        "SELECT o.id FROM orders o JOIN customers c USING (region)",
    ],
    "subqueries, CTEs and set operations": [
        "SELECT name FROM customers WHERE id IN (SELECT customer_id FROM orders WHERE amount > 100)",
        "SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
        "SELECT name FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
        "SELECT id, (SELECT max(amount) FROM orders) AS top FROM orders",
        "SELECT t.status, t.n FROM (SELECT status, count(*) AS n FROM orders GROUP BY status) t WHERE t.n > 1",
        "WITH paid AS (SELECT * FROM orders WHERE status = 'paid') SELECT count(*) FROM paid",
        "WITH a AS (SELECT customer_id, sum(amount) AS s FROM orders GROUP BY customer_id), "
        "b AS (SELECT id, name FROM customers) SELECT b.name, a.s FROM a JOIN b ON b.id = a.customer_id ORDER BY a.s DESC",
        "SELECT id FROM orders WHERE status = 'paid' UNION ALL SELECT id FROM orders WHERE status = 'open'",
        "SELECT region FROM customers UNION SELECT status FROM orders",
        "SELECT customer_id FROM orders INTERSECT SELECT id FROM customers",
        "SELECT id FROM customers EXCEPT SELECT customer_id FROM orders",
        "SELECT amount FROM orders WHERE amount > (SELECT avg(amount) FROM orders)",
    ],
    "windows": [
        "SELECT id, row_number() OVER (PARTITION BY customer_id ORDER BY created_at DESC) AS rn FROM orders",
        "SELECT id, sum(amount) OVER (PARTITION BY customer_id) AS total, rank() OVER (ORDER BY amount DESC) FROM orders",
        "SELECT id, lag(amount) OVER (ORDER BY created_at), lead(amount, 1) OVER (ORDER BY created_at) FROM orders",
        "SELECT id, sum(amount) OVER (ORDER BY created_at ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM orders",
        "SELECT id, avg(amount) OVER (ORDER BY created_at ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) FROM orders",
        "SELECT id, dense_rank() OVER (ORDER BY amount), ntile(4) OVER (ORDER BY amount), "
        "first_value(id) OVER (PARTITION BY status ORDER BY amount) FROM orders",
        "SELECT * FROM (SELECT id, row_number() OVER (PARTITION BY status ORDER BY amount DESC) AS rn FROM orders) t WHERE rn <= 3",
    ],
    "dates and times": [
        "SELECT date_trunc('month', created_at) AS m, sum(amount) FROM orders GROUP BY 1 ORDER BY 1",
        "SELECT date_trunc('day', created_at), count(*) FROM orders GROUP BY date_trunc('day', created_at)",
        "SELECT id FROM orders WHERE created_at >= current_date - INTERVAL '7' DAY",
        "SELECT id FROM orders WHERE created_at > current_timestamp - INTERVAL '1' HOUR",
        "SELECT extract(year FROM created_at), extract(month FROM created_at), count(*) FROM orders GROUP BY 1, 2",
        "SELECT year(created_at), month(created_at), day(created_at), quarter(created_at) FROM orders",
        "SELECT date_diff('day', created_at, shipped_at), date_add('month', 1, created_at) FROM orders",
        "SELECT date_format(created_at, '%Y-%m'), format_datetime(created_at, 'yyyy-MM-dd') FROM orders",
        "SELECT id FROM orders WHERE created_at BETWEEN TIMESTAMP '2026-01-01 00:00:00' AND TIMESTAMP '2026-02-01 00:00:00'",
        "SELECT CAST(created_at AS date), date(created_at), day_of_week(created_at) FROM orders",
        "SELECT created_at AT TIME ZONE 'Asia/Shanghai', from_unixtime(epoch), to_unixtime(created_at) FROM orders",
        "SELECT date_parse(day_text, '%Y-%m-%d'), from_iso8601_timestamp(ts_text) FROM orders",
    ],
    "strings, numbers and conversions": [
        "SELECT upper(name), lower(name), length(name), trim(name), concat(name, ' ', region) FROM customers",
        "SELECT substr(name, 1, 3), substring(name, 2), replace(name, 'a', 'b'), name || '-' || region FROM customers",
        "SELECT round(amount, 2), ceil(amount), floor(amount), abs(amount), amount / 3, power(amount, 2), sqrt(amount) FROM orders",
        "SELECT CAST(amount AS varchar), CAST(id AS bigint), CAST(amount AS decimal(10, 2)), TRY_CAST(note AS integer), "
        "CAST(amount AS double) FROM orders",
        "SELECT regexp_like(name, '^A'), regexp_replace(name, '[0-9]', ''), regexp_extract(name, '(\\w+)', 1), split_part(name, ' ', 1) FROM customers",
        "SELECT CASE WHEN amount > 100 THEN 'big' WHEN amount > 10 THEN 'mid' ELSE 'small' END AS size, count(*) FROM orders GROUP BY 1",
        "SELECT if(amount > 100, 'big', 'small'), nullif(note, ''), coalesce(note, 'n/a'), greatest(amount, 0), least(amount, 100) FROM orders",
        "SELECT strpos(name, 'a'), lpad(CAST(id AS varchar), 8, '0'), reverse(name), starts_with(name, 'A') FROM customers",
        "SELECT amount * 100.0 / sum(amount) OVER () AS share FROM orders",
        "SELECT name FROM customers WHERE name LIKE '%\\%%' ESCAPE '\\'",
        "SELECT name FROM customers WHERE name = 'O''Brien' OR name = '张三'",
    ],
    "arrays, maps and JSON": [
        "SELECT json_extract_scalar(payload, '$.customer.name'), json_extract(payload, '$.items[0]') FROM orders",
        "SELECT cardinality(tags), element_at(tags, 1), contains(tags, 'vip'), array_join(tags, ',') FROM customers",
        "SELECT tag, count(*) FROM customers CROSS JOIN UNNEST(tags) AS t(tag) GROUP BY tag",
        "SELECT transform(tags, x -> upper(x)), filter(tags, x -> x <> ''), any_match(tags, x -> x = 'vip') FROM customers",
        "SELECT map_keys(attrs), attrs['tier'], tags[1] FROM customers",
        "SELECT json_format(CAST(attrs AS json)), json_array_length(payload) FROM orders o JOIN customers c ON c.id = o.customer_id",
    ],
}


def ordinary_statements() -> list[tuple[str, str]]:
    """``(kind, statement)`` for every statement above."""
    return [(kind, sql) for kind, statements in ORDINARY.items() for sql in statements]
