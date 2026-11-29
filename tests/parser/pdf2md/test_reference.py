"""The converter is explicitly configured, never discovered in a bundled copy."""

from ontorag.parser.pdf2md.reference import repository_path, reference_available


def test_unconfigured_reference_does_not_fall_back_to_working_directory(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("PDF2MD_REPO_PATH", raising=False)
    bundled = tmp_path / "external" / "pdf2md"
    bundled.mkdir(parents=True)
    (bundled / "pdf2md_all.py").write_text("")
    (bundled / "structured.py").write_text("")
    monkeypatch.chdir(tmp_path)
    assert repository_path() is None
    assert not reference_available()


def test_configured_checkout_is_resolved_and_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("PDF2MD_REPO_PATH", str(tmp_path))
    assert repository_path() == tmp_path.resolve()
    assert not reference_available()
    for name in ("pdf2md_all.py", "structured.py"):
        (tmp_path / name).write_text("")
    assert reference_available()


def test_blank_setting_is_unconfigured(monkeypatch):
    monkeypatch.setenv("PDF2MD_REPO_PATH", "  ")
    assert repository_path() is None
    assert not reference_available()
