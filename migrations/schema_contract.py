from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def _normalize_definition(source: str | None) -> str | None:
    if source is None:
        return None

    tokens: list[str] = []
    index = 0
    while index < len(source):
        char = source[index]
        if char.isspace():
            index += 1
            continue
        if source.startswith("--", index):
            newline = source.find("\n", index + 2)
            index = len(source) if newline < 0 else newline + 1
            continue
        if source.startswith("/*", index):
            depth = 1
            index += 2
            while index < len(source) and depth:
                if source.startswith("/*", index):
                    depth += 1
                    index += 2
                elif source.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            continue
        if char in ("'", '"'):
            quote = char
            start = index
            index += 1
            while index < len(source):
                if source[index] == quote:
                    if index + 1 < len(source) and source[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            tokens.append(source[start:index])
            continue
        if char == "$":
            match = _DOLLAR_QUOTE.match(source, index)
            if match:
                delimiter = match.group(0)
                end = source.find(delimiter, match.end())
                if end >= 0:
                    end += len(delimiter)
                    tokens.append(source[index:end])
                    index = end
                    continue
        if char.isalnum() or char in "_$":
            end = index + 1
            while end < len(source) and (source[end].isalnum() or source[end] in "_$"):
                end += 1
            tokens.append(source[index:end].lower())
            index = end
            continue
        if char in ":<>!=+-*/~^?|&":
            end = index + 1
            while end < len(source) and source[end] in ":<>!=+-*/~^?|&":
                end += 1
            tokens.append(source[index:end])
            index = end
            continue
        tokens.append(char)
        index += 1
    return " ".join(tokens)


def schema_catalog_snapshot(
    connection: Connection,
    schema: str,
    *,
    include_functions: bool = False,
) -> dict[str, Any]:
    columns = connection.execute(
        text(
            """
            SELECT c.relname, a.attname,
                   pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                   a.attnotnull, a.attidentity, a.attgenerated,
                   a.attcollation::regcollation::text AS collation,
                   pg_catalog.pg_get_expr(d.adbin, d.adrelid, true) AS column_default
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
            LEFT JOIN pg_catalog.pg_attrdef AS d
              ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE n.nspname = :schema
              AND c.relkind IN ('r', 'p')
              AND c.relname <> 'alembic_version'
              AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY c.relname, a.attnum
            """
        ),
        {"schema": schema},
    ).mappings()
    constraints = connection.execute(
        text(
            """
            SELECT c.relname, k.conname, k.contype,
                   pg_catalog.pg_get_constraintdef(k.oid, true) AS definition,
                   k.convalidated, k.condeferrable, k.condeferred,
                   k.confupdtype, k.confdeltype, k.confmatchtype,
                   k.connoinherit
            FROM pg_catalog.pg_constraint AS k
            JOIN pg_catalog.pg_class AS c ON c.oid = k.conrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema AND c.relname <> 'alembic_version'
            ORDER BY c.relname, k.conname
            """
        ),
        {"schema": schema},
    ).mappings()
    indexes = connection.execute(
        text(
            """
            SELECT tbl.relname AS table_name, idx.relname AS index_name,
                   am.amname AS access_method, i.indisunique, i.indisprimary,
                   i.indisvalid, i.indisready, i.indnkeyatts, i.indnatts,
                   i.indnullsnotdistinct,
                   pg_catalog.pg_get_indexdef(i.indexrelid, 0, true) AS definition,
                   pg_catalog.pg_get_expr(i.indpred, i.indrelid, true) AS predicate
            FROM pg_catalog.pg_index AS i
            JOIN pg_catalog.pg_class AS tbl ON tbl.oid = i.indrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = tbl.relnamespace
            JOIN pg_catalog.pg_class AS idx ON idx.oid = i.indexrelid
            JOIN pg_catalog.pg_am AS am ON am.oid = idx.relam
            WHERE n.nspname = :schema AND tbl.relname <> 'alembic_version'
            ORDER BY tbl.relname, idx.relname
            """
        ),
        {"schema": schema},
    ).mappings()
    triggers = connection.execute(
        text(
            """
            SELECT tbl.relname AS table_name, t.tgname, t.tgtype, t.tgenabled,
                   pg_catalog.pg_get_triggerdef(t.oid, true) AS definition,
                   trigger_constraint.conname AS constraint_name,
                   CASE WHEN constraint_schema.nspname = :schema
                        THEN '<schema>' ELSE constraint_schema.nspname
                   END AS constraint_schema,
                   constraint_table.relname AS constraint_table,
                   t.tgdeferrable, t.tginitdeferred, t.tgisinternal,
                   pg_catalog.encode(t.tgargs, 'hex') AS trigger_arguments,
                   pg_catalog.pg_get_expr(t.tgqual, t.tgrelid, true) AS when_clause,
                   p.proname,
                   CASE WHEN fn_ns.nspname = :schema
                        THEN '<schema>' ELSE fn_ns.nspname
                   END AS function_schema,
                   l.lanname, p.prosecdef, p.provolatile,
                   p.proconfig,
                   pg_catalog.pg_get_function_identity_arguments(p.oid) AS function_arguments,
                   p.prosrc
            FROM pg_catalog.pg_trigger AS t
            JOIN pg_catalog.pg_class AS tbl ON tbl.oid = t.tgrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = tbl.relnamespace
            JOIN pg_catalog.pg_proc AS p ON p.oid = t.tgfoid
            JOIN pg_catalog.pg_namespace AS fn_ns ON fn_ns.oid = p.pronamespace
            JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
            LEFT JOIN pg_catalog.pg_constraint AS trigger_constraint
              ON trigger_constraint.oid = t.tgconstraint
            LEFT JOIN pg_catalog.pg_class AS constraint_table
              ON constraint_table.oid = trigger_constraint.conrelid
            LEFT JOIN pg_catalog.pg_namespace AS constraint_schema
              ON constraint_schema.oid = constraint_table.relnamespace
            WHERE n.nspname = :schema AND NOT t.tgisinternal
            ORDER BY tbl.relname, t.tgname
            """
        ),
        {"schema": schema},
    ).mappings()
    sequences = connection.execute(
        text(
            """
            SELECT c.relname, s.seqtypid::regtype::text AS data_type,
                   s.seqstart, s.seqincrement, s.seqmax, s.seqmin,
                   s.seqcache, s.seqcycle
            FROM pg_catalog.pg_sequence AS s
            JOIN pg_catalog.pg_class AS c ON c.oid = s.seqrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema
            ORDER BY c.relname
            """
        ),
        {"schema": schema},
    ).mappings()
    snapshot: dict[str, Any] = {
        "columns": [],
        "constraints": [],
        "indexes": [],
        "triggers": [],
        "sequences": [dict(row) for row in sequences],
    }
    for row in columns:
        item = dict(row)
        item["column_default"] = _normalize_definition(item["column_default"])
        snapshot["columns"].append(item)
    for row in constraints:
        item = dict(row)
        item["definition"] = _normalize_definition(item["definition"])
        snapshot["constraints"].append(item)
    for row in indexes:
        item = dict(row)
        item["definition"] = _normalize_definition(item["definition"])
        item["predicate"] = _normalize_definition(item["predicate"])
        snapshot["indexes"].append(item)
    for row in triggers:
        item = dict(row)
        item["definition"] = _normalize_definition(item["definition"])
        item["when_clause"] = _normalize_definition(item["when_clause"])
        item["prosrc"] = _normalize_definition(item["prosrc"])
        snapshot["triggers"].append(item)
    if include_functions:
        functions = connection.execute(
            text(
                """
                SELECT p.proname,
                       pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
                       pg_catalog.pg_get_function_result(p.oid) AS result,
                       l.lanname,
                       p.prokind,
                       p.prosecdef,
                       p.provolatile,
                       p.proisstrict,
                       p.proparallel,
                       p.proconfig,
                       pg_catalog.replace(
                           pg_catalog.replace(
                               pg_catalog.pg_get_functiondef(p.oid),
                               pg_catalog.quote_ident(n.nspname) || '.',
                               '<schema>.'
                           ),
                           n.nspname || '.',
                           '<schema>.'
                       ) AS definition
                FROM pg_catalog.pg_proc AS p
                JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
                JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
                WHERE n.nspname = :schema AND p.prokind IN ('f', 'p')
                ORDER BY p.proname,
                         pg_catalog.pg_get_function_identity_arguments(p.oid)
                """
            ),
            {"schema": schema},
        ).mappings()
        snapshot["functions"] = []
        for row in functions:
            item = dict(row)
            item["definition"] = _normalize_definition(item["definition"])
            snapshot["functions"].append(item)
    return snapshot


def schema_fingerprint(
    connection: Connection,
    schema: str,
    *,
    include_functions: bool = False,
) -> str:
    snapshot = schema_catalog_snapshot(
        connection,
        schema,
        include_functions=include_functions,
    )
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
