# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A name that is a reserved word of the engine is written in quotes.

A statement is in Trino's dialect, and a word that is an ordinary name there
may be reserved where the statement runs: ``SELECT MAX(amount) AS top`` is fine
in Trino and "Incorrect syntax near the keyword 'top'" on SQL Server;
``ORDER BY user`` sorts by the alias in Trino and by the session's user name on
PostgreSQL. The writers of sqlglot's MySQL and Redshift dialects know their
reserved words and quote them. Those of T-SQL and PostgreSQL do not, so their
adapters do it on the tree, before it is written (:func:`reserved_words_quoted`).

In quotes a word is a name, whatever else the engine reads it as without them:
SQL Server reads the bare ``IDENTITYCOL`` as the table's identity column and
``[IDENTITYCOL]`` as a column called so.
"""

from __future__ import annotations

from sqlglot import exp


def _words(text: str) -> frozenset[str]:
    return frozenset(text.lower().split())


# Reserved keywords of Transact-SQL (SQL Server 2017 to 2022; the list has not changed between them).
SQL_SERVER = _words(
    """
    ADD ALL ALTER AND ANY AS ASC AUTHORIZATION BACKUP BEGIN BETWEEN BREAK BROWSE BULK BY CASCADE CASE CHECK
    CHECKPOINT CLOSE CLUSTERED COALESCE COLLATE COLUMN COMMIT COMPUTE CONSTRAINT CONTAINS CONTAINSTABLE CONTINUE
    CONVERT CREATE CROSS CURRENT CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER CURSOR DATABASE DBCC
    DEALLOCATE DECLARE DEFAULT DELETE DENY DESC DISK DISTINCT DISTRIBUTED DOUBLE DROP DUMP ELSE END ERRLVL ESCAPE
    EXCEPT EXEC EXECUTE EXISTS EXIT EXTERNAL FETCH FILE FILLFACTOR FOR FOREIGN FREETEXT FREETEXTTABLE FROM FULL
    FUNCTION GOTO GRANT GROUP HAVING HOLDLOCK IDENTITY IDENTITY_INSERT IDENTITYCOL IF IN INDEX INNER INSERT
    INTERSECT INTO IS JOIN KEY KILL LEFT LIKE LINENO LOAD MERGE NATIONAL NOCHECK NONCLUSTERED NOT NULL NULLIF OF
    OFF OFFSETS ON OPEN OPENDATASOURCE OPENQUERY OPENROWSET OPENXML OPTION OR ORDER OUTER OVER PERCENT PIVOT PLAN
    PRECISION PRIMARY PRINT PROC PROCEDURE PUBLIC RAISERROR READ READTEXT RECONFIGURE REFERENCES REPLICATION
    RESTORE RESTRICT RETURN REVERT REVOKE RIGHT ROLLBACK ROWCOUNT ROWGUIDCOL RULE SAVE SCHEMA SECURITYAUDIT SELECT
    SEMANTICKEYPHRASETABLE SEMANTICSIMILARITYDETAILSTABLE SEMANTICSIMILARITYTABLE SESSION_USER SET SETUSER
    SHUTDOWN SOME STATISTICS SYSTEM_USER TABLE TABLESAMPLE TEXTSIZE THEN TO TOP TRAN TRANSACTION TRIGGER TRUNCATE
    TRY_CONVERT TSEQUAL UNION UNIQUE UNPIVOT UPDATE UPDATETEXT USE USER VALUES VARYING VIEW WAITFOR WHEN WHERE
    WHILE WITH WRITETEXT
    """
)

# PostgreSQL's key words marked "reserved" and "reserved (can be function or type)" (versions 13 to 17).
POSTGRESQL = _words(
    """
    ALL ANALYSE ANALYZE AND ANY ARRAY AS ASC ASYMMETRIC AUTHORIZATION BINARY BOTH CASE CAST CHECK COLLATE
    COLLATION COLUMN CONCURRENTLY CONSTRAINT CREATE CROSS CURRENT_CATALOG CURRENT_DATE CURRENT_ROLE CURRENT_SCHEMA
    CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER DEFAULT DEFERRABLE DESC DISTINCT DO ELSE END EXCEPT FALSE FETCH FOR
    FOREIGN FREEZE FROM FULL GRANT GROUP HAVING ILIKE IN INITIALLY INNER INTERSECT INTO IS ISNULL JOIN LATERAL
    LEADING LEFT LIKE LIMIT LOCALTIME LOCALTIMESTAMP NATURAL NOT NOTNULL NULL OFFSET ON ONLY OR ORDER OUTER
    OVERLAPS PLACING PRIMARY REFERENCES RETURNING RIGHT SELECT SESSION_USER SIMILAR SOME SYMMETRIC SYSTEM_USER
    TABLE TABLESAMPLE THEN TO TRAILING TRUE UNION UNIQUE USER USING VARIADIC VERBOSE WHEN WHERE WINDOW WITH
    """
)


def reserved_words_quoted(
    tree: exp.Expression, reserved: frozenset[str], *, folds_to_lower: bool = False
) -> exp.Expression:
    """A copy of ``tree`` in which each name without quotes that is one of ``reserved`` has them.

    ``folds_to_lower``: the engine reads a name without quotes in lower case
    (PostgreSQL), so in quotes it is written in lower case, which is the name
    the statement meant.
    """
    tree = tree.copy()
    for name in tree.find_all(exp.Identifier):
        if name.args.get("quoted") or not isinstance(name.this, str) or name.this.lower() not in reserved:
            continue
        if folds_to_lower:
            name.set("this", name.this.lower())
        name.set("quoted", True)
    return tree
