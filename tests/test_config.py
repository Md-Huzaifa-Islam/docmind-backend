import pytest

from docmind.core.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://docmind.example.com", ["https://docmind.example.com"]),
        ("https://a.example, https://b.example", ["https://a.example", "https://b.example"]),
        ('["https://a.example","https://b.example"]', ["https://a.example", "https://b.example"]),
        ("*", ["*"]),
    ],
)
def test_origin_lists_accept_csv_and_json_from_env(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    monkeypatch.setenv("CORS_ORIGINS", raw)
    monkeypatch.setenv("WIDGET_ALLOWED_ORIGINS", raw)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.cors_origins == expected
    assert s.widget_allowed_origins == expected
