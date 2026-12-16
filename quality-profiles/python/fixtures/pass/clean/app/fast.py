"""Read TOML with the standard library when this Python has it (3.11 and later)."""

try:
    import tomllib

    def read_toml(text: str) -> dict[str, object]:
        return tomllib.loads(text)

except ImportError:  # pragma: no cover

    def read_toml(text: str) -> dict[str, object]:
        raise RuntimeError("reading TOML needs Python 3.11 or later")
