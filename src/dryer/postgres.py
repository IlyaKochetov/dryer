"""Structural fingerprints for PostgreSQL and PL/pgSQL, without a server."""

from bisect import bisect_right
from enum import Enum

from pglast import ast, enums, parse_plpgsql, parse_sql, scan, split
from pglast.parser import ParseError

from dryer.model import Entry
from dryer.shape import K, fingerprints, node_count

_QUERIES = (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)
_IGNORE = {
    "location", "stmt_location", "stmt_len", "rexpr_list_start", "rexpr_list_end",
    "lineno", "dno", "varno", "retvarno", "refname", "label", "parseMode",
}
_DEFAULTS = {"SETOP_NONE", "LIMIT_OPTION_DEFAULT", "SORTBY_DEFAULT", "SORTBY_NULLS_DEFAULT"}


def _sql_node(node):
    """Keep operations and clause boundaries. Names in value position disappear."""
    if isinstance(node, ast.A_Const):
        return K("literal")
    if isinstance(node, (ast.String, ast.ParamRef)):
        return K("symbol")
    if isinstance(node, ast.RawStmt):
        return _sql_node(node.stmt)
    parts = [K(type(node).__name__)]
    for key in node:
        value = getattr(node, key)
        if key in _IGNORE or value is None or value is False:
            continue
        if isinstance(value, Enum) and value.name in _DEFAULTS:
            continue
        if key in {"funcname", "useOp", "operName"} or (
            key == "name" and isinstance(node, ast.A_Expr)
        ):
            parts.append([K(key), *(part.sval for part in value)])
        else:
            parts.append([K(key), _normalize(value)])
    return parts


def _normalize(value):
    if isinstance(value, ast.Node):
        return _sql_node(value)
    if isinstance(value, (tuple, list)):
        return [K("list"), *(_normalize(item) for item in value)]
    if isinstance(value, dict):
        return _pl_node(value)
    if isinstance(value, Enum):
        return K(value.name)
    if isinstance(value, bool):
        return K(str(value))
    return K("symbol")


def _expression(expr):
    """Parse SQL inside PL/pgSQL. Assignments and procedural syntax need the lexer."""
    query = expr.get("query", "")
    mode = expr.get("parseMode", 0)
    try:
        if mode == 2:
            return _normalize(parse_sql("SELECT " + query)[0].stmt.targetList)
        if mode == 0:
            return _normalize(parse_sql(query))
    except ParseError:
        pass
    return _expression_tokens(query)


def _expression_tokens(query):
    tokens = [t for t in scan(query) if t.name not in {"SQL_COMMENT", "C_COMMENT"}]
    result = [K("expression")]
    for index, token in enumerate(tokens):
        spelling = query[token.start:token.end + 1]
        if token.name == "IDENT" or token.kind == "UNRESERVED_KEYWORD":
            if index + 1 < len(tokens) and tokens[index + 1].name == "ASCII_40":
                result.append([K("call"), spelling if spelling.startswith('"') else spelling.lower()])
            else:
                result.append(K("symbol"))
        elif token.name.endswith("CONST") or token.name in {"TRUE_P", "FALSE_P", "NULL_P"}:
            result.append(K("literal"))
        elif token.name == "Op":
            result.append([K("operator"), spelling])
        else:
            result.append(K(token.name))
    return result


def _pl_node(node):
    if "PLpgSQL_expr" in node:
        return _expression(node["PLpgSQL_expr"])
    parts = [K("plpgsql")]
    for key, value in node.items():
        if key in _IGNORE:
            continue
        if key == "condname":
            parts.append([K(key), value])
        else:
            parts.append([K(key), _normalize(value)])
    return parts


def _pl_body(text):
    function = parse_plpgsql(text)[0]["PLpgSQL_function"]
    defaults = []
    for datum in function.get("datums", []):
        for variable in datum.values():
            if "default_val" in variable:
                defaults.append(_normalize(variable["default_val"]))
    return [K("plpgsql-body"), *defaults, _normalize(function["action"])]


def _routine(stmt, text):
    options = {o.defname: o.arg for o in stmt.options or ()}
    language = getattr(options.get("language"), "sval", "").lower()
    if language == "plpgsql":
        return _pl_body(text)
    if stmt.sql_body is not None:
        return _normalize(stmt.sql_body)
    if language == "sql" and options.get("as"):
        return _normalize(parse_sql(options["as"][0].sval))
    return None


def _candidate(stmt, text):
    if isinstance(stmt, ast.CreateFunctionStmt):
        return _routine(stmt, text)
    if isinstance(stmt, ast.DoStmt):
        language = next((o.arg.sval for o in stmt.args if o.defname == "language"), "plpgsql")
        return _pl_body(text) if language.lower() == "plpgsql" else None
    if isinstance(stmt, ast.ViewStmt):
        return _normalize(stmt.query)
    if isinstance(stmt, ast.CreateTableAsStmt) and stmt.objtype == enums.ObjectType.OBJECT_MATVIEW:
        return _normalize(stmt.query)
    if isinstance(stmt, _QUERIES):
        return _normalize(stmt)
    return None


def _statements(source, warn):
    # The parser understands BEGIN ATOMIC and quoted semicolons. Recover from
    # a syntax error by scanning statement boundaries and parsing each section.
    try:
        parsed = parse_sql(source)
    except ParseError:
        try:
            sections = split(source, with_parser=False, only_slices=True)
        except ParseError as error:
            warn(0, error)
            return
        for section in sections:
            try:
                for raw in parse_sql(source[section]):
                    yield section.start, section.stop, raw
            except ParseError as error:
                warn(section.start, error)
        return
    for raw in parsed:
        yield 0, len(source), raw


def sql_entries(source: str, file: str) -> tuple[list[Entry], str | None]:
    newlines = [index for index, char in enumerate(source) if char == "\n"]
    entries = []
    warnings = []

    def line(offset):
        return 1 + bisect_right(newlines, offset)

    def warn(offset, error):
        warnings.append(f"{line(offset)}: {error}")

    for offset, stop, raw in _statements(source, warn):
        start = offset + raw.stmt_location
        end = start + raw.stmt_len if raw.stmt_len else stop
        text = source[start:end].rstrip()
        try:
            shape = _candidate(raw.stmt, text)
        except (ParseError, RecursionError) as error:
            warn(start, error)
            continue
        if shape is not None:
            entries.append(Entry("sql", file, line(start), line(start + len(text) - 1),
                                 node_count(shape), fingerprints(shape)))
    return entries, ("\n" + file + ":").join(warnings) or None
