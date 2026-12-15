from syllva.core import transcription_selfcheck


def test_self_check_does_not_expose_exception_details(monkeypatch):
    def fail() -> None:
        raise RuntimeError("local speech asset path")

    monkeypatch.setattr(transcription_selfcheck, "_check", fail)
    assert transcription_selfcheck.self_check() == {"ok": False, "detail": "RuntimeError"}
