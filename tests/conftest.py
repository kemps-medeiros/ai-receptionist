import pytest


@pytest.fixture(autouse=True)
def no_google_calendar(monkeypatch):
    """The tests never reach Google, even with GOOGLE_CALENDAR_ID in the environment."""
    monkeypatch.delenv("GOOGLE_CALENDAR_ID", raising=False)
