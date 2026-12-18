import pytest

from dryer.cli import run
from dryer.discover import language_of
from dryer.extract import entries_in_source
from dryer.scan import find_duplicates
from dryer.shape import jaccard


def entries(source):
    result, warning = entries_in_source("sql", source, "db/a.sql", "db/a.sql")
    assert warning is None
    return result


@pytest.mark.parametrize("ext", ["sql", "psql", "pgsql"])
def test_sql_discovery(ext):
    assert language_of("demo." + ext) == "sql"


def test_view_and_materialized_view_compare_their_queries():
    pair, = find_duplicates(entries("""-- Привет
CREATE VIEW reporting.totals AS
WITH t AS (SELECT id, cost FROM sales)
SELECT id, sum(cost) FROM t
WHERE cost > 5 GROUP BY id;

CREATE MATERIALIZED VIEW archive.amounts AS
WITH s AS (SELECT code, price FROM orders)
SELECT code, sum(price) FROM s
WHERE price > 100 GROUP BY code;
"""), 1.0)
    assert (pair.left.start_line, pair.left.end_line) == (2, 5)
    assert (pair.right.start_line, pair.right.end_line) == (7, 10)


def test_routines_compare_control_flow_and_sql_inside_dollar_quotes():
    source = """CREATE OR REPLACE FUNCTION s.compute(x int) RETURNS int AS $body$
DECLARE v integer := 42;
BEGIN
  v := abs(x) + 1;
  IF v > 5 THEN
    RETURN round(v);
  END IF;
  RETURN 0;
END;
$body$ LANGUAGE plpgsql;"""
    copy = source.replace("s.compute", "other.run").replace("42", "3").replace("v", "tmp")
    left, right = entries(source + "\n" + copy)
    assert left.fingerprints == right.fingerprints
    assert (left.start_line, left.end_line, right.start_line, right.end_line) == (1, 10, 11, 20)
    for old, new in [("abs", "ceil"), ("round", "floor"), (">", "<"), ("+", "-")]:
        changed, = entries(source.replace(old, new))
        assert changed.fingerprints != left.fingerprints


def test_do_procedure_trigger_and_sql_function_bodies():
    result = entries("""DO $$ BEGIN PERFORM check_it('a;b'); END $$;
CREATE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN PERFORM check_it('c'); END $$;
CREATE FUNCTION stamp() RETURNS trigger AS $$
BEGIN NEW.ts := now(); RETURN NEW; END $$ LANGUAGE plpgsql;
CREATE FUNCTION f(x int) RETURNS int LANGUAGE sql AS 'SELECT abs(x)';
CREATE FUNCTION g(y int) RETURNS int LANGUAGE sql AS $$ SELECT abs(y) $$;
CREATE FUNCTION h(x int) RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT x + 1; END;
CREATE FUNCTION i(x int) RETURNS int LANGUAGE sql RETURN x + 1;
CREATE TABLE t(id integer);
CREATE FUNCTION external() RETURNS int AS 'mod', 'sym' LANGUAGE c;""")
    assert len(result) == 7
    assert result[0].fingerprints == result[1].fingerprints
    assert result[3].fingerprints == result[4].fingerprints
    assert (result[5].start_line, result[5].end_line) == (7, 7)


@pytest.mark.parametrize(("before", "after"), [
    ("sum", "avg"), (">=", "<"), ("LEFT", "INNER"), ("AND", "OR"), ("DESC", "ASC"),
])
def test_query_operations_stay_in_fingerprints(before, after):
    sql = """SELECT sum(a.x) FROM a LEFT JOIN b ON a.id = b.id
             WHERE a.x >= 1 AND b.y IS NULL ORDER BY 1 DESC"""
    a, b = entries(sql + ";\n" + sql.replace(before, after))
    assert jaccard(a.fingerprints, b.fingerprints) < 1


def test_errors_preserve_other_statements_and_line_ranges():
    sql = """SELECT 'é;';
SELECT bad bad bad;
SELECT
  2;
DO $$ BEGIN THIS IS BROKEN; END $$;
SELECT 3;"""
    result, warning = entries_in_source("sql", sql, "q.sql", "q.sql")
    assert warning.startswith("2:") and "q.sql:5:" in warning
    assert [(e.start_line, e.end_line) for e in result] == [(1, 1), (3, 4), (6, 6)]


def test_mixed_cli_default_threshold_and_edn(tmp_path, capsys):
    for name in ("left", "right"):
        (tmp_path / (name + ".module")).write_text(f"""<?php
function {name}($x) {{
    $items = fetch_data($x);
    return array_filter($items);
}}
""")
        (tmp_path / (name + ".psql")).write_text(f"""SELECT id, sum(amount)
FROM {name}_invoices
WHERE amount > 0
GROUP BY id;
""")
    assert run(["--root", str(tmp_path), "--edn"]) == 0
    report = (tmp_path / ".metrics/dry.edn").read_text()
    assert report == capsys.readouterr().out
    assert report.count(':language "php"') == 1
    assert report.count(':language "sql"') == 1
    assert report.count(":score 1.0") == 2
