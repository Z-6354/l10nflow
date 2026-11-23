from l10n_platform.application.display_name import localized_name


def test_localized_name_removes_preview_and_adds_suffix():
    assert localized_name("T3 Code Preview") == "T3 Code中文版"
    assert localized_name("T3 Code") == "T3 Code中文版"
    assert localized_name("T3 Code中文版") == "T3 Code中文版"
