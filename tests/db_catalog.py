"""What PostgreSQL's catalog says the schema is, for the tests that pin it.

Rows keep the names SQLite's `PRAGMA table_info` gave them (`name`, `type`, `notnull`,
`dflt_value`, `pk`), so the pins read as they did and only the answers' source changed.
"""

_COLUMNS_SQL = """
SELECT a.attname AS name,
       upper(format_type(a.atttypid, a.atttypmod)) AS type,
       a.attnotnull::int AS notnull,
       pg_get_expr(d.adbin, d.adrelid) AS dflt_value,
       COALESCE(array_position(i.indkey::int2[], a.attnum) + 1, 0) AS pk
  FROM pg_attribute a
  LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
  LEFT JOIN pg_index i ON i.indrelid = a.attrelid AND i.indisprimary
 WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
 ORDER BY a.attnum
"""

_INDEXES_SQL = """
SELECT c.relname AS name, i.indisunique::int AS unique,
       array(SELECT a.attname::text
               FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, position)
               JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
              ORDER BY k.position) AS columns
  FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
 WHERE i.indrelid = %s::regclass
"""


def table_info(conn, table):
    """One row per column, in declared order. `pk` is the 1-based place in the key, or 0."""
    return conn.execute(_COLUMNS_SQL, (table,)).fetchall()


def indexes(conn, table):
    """`{index name: row}` with `unique` and the list of `columns`, the key's index included."""
    return {row["name"]: row for row in conn.execute(_INDEXES_SQL, (table,))}


def table_names(conn):
    return {
        row["tablename"]
        for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    }


def index_names(conn):
    return {
        row["indexname"]
        for row in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
    }
