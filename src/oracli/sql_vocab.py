"""Static SQL vocabulary used by completion, autocapitalization and correction.

The lists are deliberately practical rather than exhaustive: they cover the
keywords, types and built-in functions people type most often in SQL*Plus.
Schema objects (tables/columns) are supplied separately from the live database.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "KEYWORDS",
    "TYPES",
    "FUNCTIONS",
    "PSEUDO_COLUMNS",
    "STATIC_WORDS",
    "StaticWord",
    "keyword_set",
    "capitalizable_set",
]

KEYWORDS: tuple[str, ...] = (
    # Statements and clauses
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "ORDER", "HAVING", "CONNECT",
    "START", "WITH", "UNION", "INTERSECT", "MINUS", "ALL", "DISTINCT",
    "UNIQUE", "AS", "AND", "OR", "NOT", "NULL", "IS", "IN", "EXISTS",
    "BETWEEN", "LIKE", "ESCAPE", "CASE", "WHEN", "THEN", "ELSE", "END",
    "ASC", "DESC", "NULLS", "FIRST", "LAST", "FETCH", "OFFSET", "ROWS",
    "ONLY", "NEXT", "PERCENT", "TIES", "SAMPLE", "SEED", "PRIOR", "NOCYCLE",
    "CYCLE", "LEVEL", "ROWNUM", "ROWID", "DUAL",
    # Joins
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "NATURAL",
    "ON", "USING",
    # DML
    "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "MERGE",
    "MATCHED", "RETURNING", "BULK", "COLLECT", "LIMIT",
    # DDL
    "CREATE", "ALTER", "DROP", "TRUNCATE", "TABLE", "VIEW", "INDEX",
    "SEQUENCE", "SYNONYM", "TRIGGER", "PROCEDURE", "FUNCTION", "PACKAGE",
    "BODY", "TYPE", "REPLACE", "OR", "FORCE", "NOFORCE", "EDITIONABLE",
    "NONEDITIONABLE", "GLOBAL", "TEMPORARY", "PRIVATE", "PUBLIC", "MATERIALIZED",
    "DATABASE", "LINK", "TABLESPACE", "STORAGE", "PCTFREE", "PCTUSED",
    "INITRANS", "MAXTRANS", "LOGGING", "NOLOGGING", "CACHE", "NOCACHE",
    "PARALLEL", "NOPARALLEL", "COMPRESS", "NOCOMPRESS", "ENABLE", "DISABLE",
    "VALIDATE", "NOVALIDATE", "CASCADE", "CONSTRAINT", "PRIMARY", "KEY",
    "FOREIGN", "REFERENCES", "CHECK", "DEFAULT", "IDENTITY", "GENERATED",
    "ALWAYS", "VIRTUAL", "INVISIBLE", "VISIBLE", "COMMENT",
    # PL/SQL
    "DECLARE", "BEGIN", "EXCEPTION", "RAISE", "IF", "ELSIF", "LOOP", "FOR",
    "WHILE", "EXIT", "CONTINUE", "RETURN", "GOTO", "OPEN", "CLOSE", "CURSOR",
    "IS", "OF", "RECORD", "SUBTYPE", "PRAGMA", "AUTONOMOUS_TRANSACTION",
    "EXECUTE", "IMMEDIATE", "PIPE", "PIPELINED", "DETERMINISTIC", "RESULT_CACHE",
    # Transactions and security
    "COMMIT", "ROLLBACK", "SAVEPOINT", "GRANT", "REVOKE", "TO", "WITH",
    "ADMIN", "OPTION", "ROLE", "USER", "SESSION", "SYSTEM", "AUDIT", "NOAUDIT",
    # Misc
    "EXPLAIN", "PLAN", "ANALYZE", "LOCK", "FLASHBACK", "PURGE", "RENAME",
    "TRUNCATE", "PARTITION", "SUBPARTITION", "OVER", "ROWS", "RANGE",
    "UNBOUNDED", "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "KEEP", "DENSE_RANK",
    "RANK", "ROW_NUMBER", "NTILE", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE",
    "NTH_VALUE", "LISTAGG", "WITHIN", "GROUPING", "ROLLUP", "CUBE", "SETS",
    "MODEL", "DIMENSION", "MEASURES", "RULES", "ITERATE", "UNTIL", "UPSERT",
    "ERROR", "LOGGING", "RETURN", "BULK", "COLLECT", "INDICES", "SAVE",
    "EXCEPTIONS", "SQL", "CODE", "MESSAGE", "OTHERS",
)

TYPES: tuple[str, ...] = (
    "NUMBER", "INTEGER", "INT", "SMALLINT", "DECIMAL", "NUMERIC", "FLOAT",
    "BINARY_FLOAT", "BINARY_DOUBLE", "VARCHAR2", "VARCHAR", "NVARCHAR2",
    "CHAR", "NCHAR", "CLOB", "NCLOB", "BLOB", "BFILE", "RAW", "LONG",
    "DATE", "TIMESTAMP", "INTERVAL", "YEAR", "MONTH", "DAY",
    "SECOND", "BOOLEAN", "ROWID", "UROWID", "XMLTYPE", "JSON", "SDO_GEOMETRY",
    "PLS_INTEGER", "BINARY_INTEGER", "SIMPLE_INTEGER", "SYS_REFCURSOR",
)

FUNCTIONS: tuple[str, ...] = (
    "COUNT", "SUM", "AVG", "MIN", "MAX", "MEDIAN", "STDDEV", "VARIANCE",
    "NVL", "NVL2", "COALESCE", "NULLIF", "DECODE", "GREATEST", "LEAST",
    "TO_CHAR", "TO_DATE", "TO_NUMBER", "TO_TIMESTAMP", "TO_CLOB", "TO_BLOB",
    "TO_LOB", "CAST", "CONVERT", "TRUNC", "ROUND", "CEIL", "FLOOR", "MOD",
    "ABS", "POWER", "SQRT", "SIGN", "EXP", "LN", "LOG", "SIN", "COS", "TAN",
    "LENGTH", "LENGTHB", "SUBSTR", "SUBSTRB", "INSTR", "INSTRB", "REPLACE",
    "TRANSLATE", "TRIM", "LTRIM", "RTRIM", "UPPER", "LOWER", "INITCAP",
    "LPAD", "RPAD", "CONCAT", "REGEXP_LIKE", "REGEXP_REPLACE",
    "REGEXP_SUBSTR", "REGEXP_INSTR", "REGEXP_COUNT", "ASCII", "CHR",
    "SOUNDEX", "COMPOSE", "DECOMPOSE", "DUMP", "VSIZE", "USER", "UID",
    "SYS_CONTEXT", "SYS_GUID", "SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE",
    "CURRENT_TIMESTAMP", "LOCALTIMESTAMP", "DBTIMEZONE", "SESSIONTIMEZONE",
    "TZ_OFFSET", "FROM_TZ", "EXTRACT", "NUMTODSINTERVAL", "NUMTOYMINTERVAL",
    "ADD_MONTHS", "MONTHS_BETWEEN", "LAST_DAY", "NEXT_DAY", "NEW_TIME",
    "DBMS_OUTPUT.PUT_LINE", "DBMS_OUTPUT.PUT", "DBMS_OUTPUT.NEW_LINE",
    "DBMS_LOB.SUBSTR", "DBMS_LOB.GETLENGTH", "DBMS_RANDOM.VALUE",
    "DBMS_UTILITY.FORMAT_ERROR_STACK", "DBMS_UTILITY.FORMAT_ERROR_BACKTRACE",
    "JSON_VALUE", "JSON_QUERY", "JSON_TABLE", "JSON_OBJECT", "JSON_ARRAY",
    "XMLTYPE", "XMLQUERY", "XMLELEMENT", "XMLFOREST", "XMLAGG",
)

PSEUDO_COLUMNS: tuple[str, ...] = (
    "ROWNUM", "ROWID", "LEVEL", "PRIOR", "CONNECT_BY_ISLEAF",
    "CONNECT_BY_ISCYCLE", "ORA_ROWSCN", "OBJECT_ID", "OBJECT_VALUE",
    "USER", "UID", "SYSDATE", "SYSTIMESTAMP",
)


@dataclass(frozen=True)
class StaticWord:
    word: str
    kind: str  # keyword | type | function | pseudo


def _unique(words: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for word in words:
        upper = word.upper()
        if upper not in seen:
            seen.add(upper)
            result.append(upper)
    return tuple(result)


KEYWORDS = _unique(KEYWORDS)
TYPES = _unique(TYPES)
FUNCTIONS = _unique(FUNCTIONS)
PSEUDO_COLUMNS = _unique(PSEUDO_COLUMNS)

STATIC_WORDS: tuple[StaticWord, ...] = (
    *(StaticWord(word, "keyword") for word in KEYWORDS),
    *(StaticWord(word, "type") for word in TYPES),
    *(StaticWord(word, "function") for word in FUNCTIONS),
    *(StaticWord(word, "pseudo") for word in PSEUDO_COLUMNS),
)

KEYWORD_SET: frozenset[str] = frozenset(KEYWORDS)
TYPE_SET: frozenset[str] = frozenset(TYPES)
FUNCTION_SET: frozenset[str] = frozenset(FUNCTIONS)
# Keywords, types and functions are safe to uppercase: Oracle treats unquoted
# identifiers case-insensitively, and these words are conventionally uppercase.
CAPITALIZABLE_SET: frozenset[str] = frozenset(KEYWORDS) | frozenset(TYPES) | frozenset(
    FUNCTIONS
)


def keyword_set() -> frozenset[str]:
    return KEYWORD_SET


def capitalizable_set() -> frozenset[str]:
    return CAPITALIZABLE_SET
