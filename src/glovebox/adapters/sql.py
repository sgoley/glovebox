"""Shared SQL guardrails for engine adapters."""

import sqlglot
from sqlglot import exp


def validate_readonly_sql(sql: str) -> None:
    """Reject non-query statements and query forms that can mutate or lock state."""
    try:
        statements = sqlglot.parse(sql)
    except sqlglot.errors.ParseError as exc:
        raise ValueError(f"Invalid SQL: {exc}") from exc
    if not statements or any(not isinstance(statement, exp.Query) for statement in statements):
        raise ValueError("execute_readonly accepts only SQL queries")
    for statement in statements:
        if statement.find(exp.Into) is not None:
            raise ValueError("execute_readonly rejects SELECT ... INTO statements")
        if any(
            isinstance(lock, exp.Lock) and lock.args.get("update")
            for lock in statement.find_all(exp.Lock)
        ):
            raise ValueError("execute_readonly rejects SELECT ... FOR UPDATE statements")
