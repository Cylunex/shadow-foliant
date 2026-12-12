"""SQL comparisons for ISO timestamps in TEXT columns across the two store adapters."""


def instant_sql(column: str, *, postgres: bool) -> str:
    """Use only repository-owned column names. Legacy zone-less times are Shanghai local."""
    if column == "?":
        # Query parameters are always aware timestamps.
        return "CAST(? AS timestamptz)" if postgres else "julianday(?)"
    stamp = f"trim({column})"
    if postgres:
        # The date itself can contain '-', so only inspect the time suffix.
        return (f"(CASE WHEN substr({stamp}, 11) ~ '[Zz+-]' THEN CAST({stamp} AS timestamptz) "
                f"ELSE CAST({stamp} AS timestamp) AT TIME ZONE 'Asia/Shanghai' END)")
    # SQLite accepts Z and ±HH:MM directly. Expand compact offsets before parsing.
    return f"""(CASE
        WHEN upper(substr({stamp}, -1))='Z'
          OR (length({stamp})>10 AND substr({stamp}, -6, 1) IN ('+','-'))
            THEN julianday({stamp})
        WHEN length({stamp})>10 AND substr({stamp}, -5, 1) IN ('+','-')
            THEN julianday(substr({stamp}, 1, length({stamp})-2) || ':' || substr({stamp}, -2))
        WHEN length({stamp})>10 AND substr({stamp}, -3, 1) IN ('+','-')
            THEN julianday({stamp} || ':00')
        ELSE julianday({stamp}, '-8 hours') END)"""
