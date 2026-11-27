from re import Pattern, compile

MILLIS_PER_SECOND: int = 1000
NON_ALPHA_NUMERIC_REGEX: Pattern[str] = compile(r"[^a-zA-Z0-9]+")
