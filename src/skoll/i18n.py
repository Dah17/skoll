import json
import typing as t

from pathlib import Path


class I18n:
    """
    Translations loaded lazily from `<base_path>/<locale>.json` (`en-US` -> `en_us.json`), with `<<var>>`
    placeholders. Missing locales fall back to `fallback`; missing keys return a visible marker.
    """

    fallback: str
    base_path: Path

    def __init__(self, base_path: str | Path, fallback: str = "en-US") -> None:
        self.fallback = fallback
        self.base_path = Path(base_path)
        self._cache: dict[str, dict[str, str]] = {}

    def translate(self, key: str, locale: str | None = None, vars: dict[str, t.Any] | None = None) -> str:
        locale = locale or self.fallback
        text = self._translations(locale).get(key)
        if text is None and locale != self.fallback:
            text = self._translations(self.fallback).get(key)
        if text is None:
            return f"<<{key}>> [{locale}]"
        for name, value in (vars or {}).items():
            text = text.replace(f"<<{name}>>", str(value))
        return text

    def _translations(self, locale: str) -> dict[str, str]:
        if locale not in self._cache:
            path = self.base_path / f"{locale.lower().replace('-', '_')}.json"
            try:
                self._cache[locale] = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                self._cache[locale] = {}
        return self._cache[locale]


__all__ = ["I18n"]
