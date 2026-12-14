import json

import pytest

from chess_coach.settings import Settings, SettingsError

# Defaults of the `thresholds` group, as stated in plan 004 M2.
THRESHOLD_DEFAULTS = {
    "thresholds.inaccuracy_pp": 10,
    "thresholds.mistake_pp": 20,
    "thresholds.blunder_pp": 30,
    "thresholds.lost_position_win_pct": 10,
    "thresholds.fast_move_seconds": 10,
    "thresholds.opening_move_number": 12,
    "thresholds.bad_opening_eval": -1.0,
    "thresholds.wasted_win_eval": 2.0,
    "thresholds.endgame_max_non_pawn_material": 13,
    "thresholds.endgame_no_queens": True,
}


# API assumptions kept in one place: `Settings.load()` returns a loaded
# instance, `as_dict()` maps dotted keys to current values, and the warnings
# recorded while loading are in the `warnings` list.
def _load():
    return Settings.load()


def _values(settings):
    return settings.as_dict()


def _warnings(settings):
    return list(settings.warnings)


def _assert_all_defaults(settings):
    values = _values(settings)
    for key, default in THRESHOLD_DEFAULTS.items():
        assert values[key] == default, key
        assert type(values[key]) is type(default), key


def _replace_value(node, old, new):
    """Replace every leaf equal to `old` (not a bool) by `new`, whatever the nesting."""
    if isinstance(node, dict):
        return {k: _replace_value(v, old, new) for k, v in node.items()}
    if isinstance(node, list):
        return [_replace_value(v, old, new) for v in node]
    if not isinstance(node, bool) and node == old:
        return new
    return node


def test_defaults(data_dir):
    settings = _load()

    _assert_all_defaults(settings)
    assert _values(settings)["thresholds.blunder_pp"] == 30
    assert _warnings(settings) == []


def test_set_save_load_roundtrip(data_dir):
    settings = _load()
    settings.set("thresholds.blunder_pp", 25)
    settings.save()

    reloaded = _load()

    assert _values(reloaded)["thresholds.blunder_pp"] == 25
    assert (data_dir / "settings.json").is_file()


def test_invalid_values_refused(data_dir):
    settings = _load()
    settings.set("thresholds.blunder_pp", 25)

    with pytest.raises(SettingsError):
        settings.set("thresholds.no_such_key", 5)
    assert "thresholds.no_such_key" not in _values(settings)

    with pytest.raises(SettingsError):
        settings.set("thresholds.blunder_pp", "abc")
    assert _values(settings)["thresholds.blunder_pp"] == 25

    with pytest.raises(SettingsError):
        settings.set("thresholds.blunder_pp", -5)
    assert _values(settings)["thresholds.blunder_pp"] == 25

    with pytest.raises(SettingsError):
        settings.set("thresholds.blunder_pp", 1000)
    assert _values(settings)["thresholds.blunder_pp"] == 25


def test_invalid_file_value_falls_back(data_dir):
    # Produce a file in the store's own format, then put an out-of-range
    # value where the saved 25 is.
    settings = _load()
    settings.set("thresholds.blunder_pp", 25)
    settings.save()
    path = data_dir / "settings.json"
    content = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(_replace_value(content, 25, 1000)), encoding="utf-8")

    reloaded = _load()

    _assert_all_defaults(reloaded)
    warnings = _warnings(reloaded)
    assert len(warnings) == 1
    assert "thresholds.blunder_pp" in str(warnings[0])


def test_broken_file_renamed(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "settings.json"
    bad = data_dir / "settings.json.bad"

    path.write_text("{broken", encoding="utf-8")
    first = _load()

    _assert_all_defaults(first)
    assert len(_warnings(first)) == 1
    assert not path.exists()
    assert bad.read_text(encoding="utf-8") == "{broken"

    # A second broken file while the older `.bad` exists: defaults again,
    # no error, and the older `.bad` is overwritten.
    path.write_text("{broken again", encoding="utf-8")
    second = _load()

    _assert_all_defaults(second)
    assert len(_warnings(second)) == 1
    assert not path.exists()
    assert bad.read_text(encoding="utf-8") == "{broken again"


def test_secret_hidden(data_dir):
    from chess_coach.settings import FIELDS, Field

    secret = Field(
        key="test.api_key",
        type="secret",
        default="",
        group="test",
        label="settings.test.api_key",
    )
    settings = Settings.load(fields=[*FIELDS, secret])
    settings.set("test.api_key", "sk-123")

    assert settings.as_dict()["test.api_key"] == "sk-123"
    public = settings.as_dict(public=True)
    assert "test.api_key" not in public
    assert public["thresholds.blunder_pp"] == 30


def test_multichoice_values(data_dir):
    settings = _load()
    settings.set("import.time_classes", ["rapid", "blitz"])

    assert _values(settings)["import.time_classes"] == ["rapid", "blitz"]

    settings.save()
    reloaded = _load()
    assert _values(reloaded)["import.time_classes"] == ["rapid", "blitz"]

    # Unknown choice, duplicate values and an empty list are all refused.
    for bad in (["hyper"], ["rapid", "rapid"], []):
        with pytest.raises(SettingsError):
            reloaded.set("import.time_classes", bad)
        assert _values(reloaded)["import.time_classes"] == ["rapid", "blitz"], bad


def test_import_defaults(data_dir):
    values = _values(_load())

    assert values["import.time_classes"] == ["rapid"]
    assert values["import.max_games"] == 0
    assert type(values["import.max_games"]) is int
    assert values["import.contact"] == ""


def test_invalid_file_value_kept_on_save(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "settings.json"
    path.write_text(json.dumps({"thresholds.blunder_pp": 1000}), encoding="utf-8")

    settings = _load()
    assert _values(settings)["thresholds.blunder_pp"] == 30
    settings.set("import.max_games", 100)
    settings.save()

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"thresholds.blunder_pp": 1000, "import.max_games": 100}

    # Once the user sets that key, the new value replaces the refused one.
    settings.set("thresholds.blunder_pp", 25)
    settings.save()
    assert json.loads(path.read_text(encoding="utf-8"))["thresholds.blunder_pp"] == 25


def test_unreadable_file_uses_defaults(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    # A directory where the file should be: reading it raises an OSError.
    (data_dir / "settings.json").mkdir()

    settings = _load()

    _assert_all_defaults(settings)
    assert len(_warnings(settings)) == 1
    # Saving would replace the user's file with defaults: refused.
    settings.set("import.max_games", 50)
    with pytest.raises(SettingsError):
        settings.save()
    assert (data_dir / "settings.json").is_dir()


def test_broken_file_that_cannot_be_moved(data_dir, monkeypatch):
    import chess_coach.settings as settings_module

    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "settings.json"
    path.write_text("{broken", encoding="utf-8")

    real_replace = settings_module.os.replace

    def locked(source, target):
        raise PermissionError(32, "The file is used by another process", str(source))

    monkeypatch.setattr(settings_module.os, "replace", locked)
    settings = _load()

    _assert_all_defaults(settings)
    assert len(_warnings(settings)) == 1
    assert path.read_text(encoding="utf-8") == "{broken"
    # Restore only os.replace: undo() would also drop CHESS_COACH_DATA.
    monkeypatch.setattr(settings_module.os, "replace", real_replace)
    settings.set("import.max_games", 50)
    with pytest.raises(SettingsError):
        settings.save()
    assert path.read_text(encoding="utf-8") == "{broken"


def test_repertoire_max_file_kb(data_dir):
    """Plan 022 M1 K5: the repertoire size limit, its default and invalid values."""
    settings = _load()
    assert _values(settings)["repertoire.max_file_kb"] == 1024
    assert settings.field("repertoire.max_file_kb").group == "repertoire"

    for bad in (0, -5, "1024", 1.5, True):
        with pytest.raises(SettingsError):
            settings.set("repertoire.max_file_kb", bad)
    with pytest.raises(SettingsError):
        settings.set_text("repertoire.max_file_kb", "a lot")
    assert _values(settings)["repertoire.max_file_kb"] == 1024

    settings.set_text("repertoire.max_file_kb", "2048")
    settings.save()
    assert _values(_load())["repertoire.max_file_kb"] == 2048


def test_openings_settings(data_dir):
    """Plan 022 M4 K5: the three openings settings, their defaults, groups and invalid values."""
    settings = _load()
    expected = {"openings.tree_min_games": (2, "openings"), "openings.exits_shown": (5, "openings"),
                "repertoire.check_move": (8, "repertoire")}
    for key, (default, group) in expected.items():
        assert _values(settings)[key] == default, key
        assert settings.field(key).group == group, key
        for bad in (0, -1, "3", 2.5, True):
            with pytest.raises(SettingsError):
                settings.set(key, bad)
        with pytest.raises(SettingsError):
            settings.set_text(key, "many")
        assert _values(settings)[key] == default, key
    settings.set_text("openings.exits_shown", "7")
    settings.save()
    assert _values(_load())["openings.exits_shown"] == 7


def test_notes_settings(data_dir):
    """Plan 029 M1 K5: the notes settings, their defaults, group and ranges."""
    settings = _load()
    expected = {"notes.key_moments": (3, 0, 10), "notes.min_swing_pct": (10, 1, 100),
                "notes.max_chars": (500, 50, 5000), "notes.max_marks": (64, 1, 256)}
    for key, (default, low, high) in expected.items():
        assert _values(settings)[key] == default, key
        assert settings.field(key).group == "notes", key
        for bad in (low - 1, high + 1, str(default), 2.5, True):
            with pytest.raises(SettingsError):
                settings.set(key, bad)
        with pytest.raises(SettingsError):
            settings.set_text(key, "many")
        assert _values(settings)[key] == default, key
        settings.set(key, low)
        settings.set(key, high)
    settings.save()
    assert _values(_load())["notes.max_chars"] == 5000


def test_ai_model_choice(data_dir):
    """Plan 025 M1 K2: a model id not in the list reads as the default, a listed id as is."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "settings.json"

    # The stale default of older versions, no longer in the model list.
    path.write_text(json.dumps({"ai.model": "claude-sonnet-4-5"}), encoding="utf-8")
    stale = _load()

    assert _values(stale)["ai.model"] == "claude-opus-5-5"
    warnings = _warnings(stale)
    assert len(warnings) == 1
    assert "ai.model" in str(warnings[0])

    # A model id from the list is kept, with no warning.
    path.write_text(json.dumps({"ai.model": "claude-haiku-5-5"}), encoding="utf-8")
    listed = _load()

    assert _values(listed)["ai.model"] == "claude-haiku-5-5"
    assert _warnings(listed) == []


def test_ai_max_tokens(data_dir):
    """Plan 025 M1 K3: the answer length limit of one Claude call, its default and range."""
    settings = _load()
    assert _values(settings)["ai.max_tokens"] == 16000
    assert settings.field("ai.max_tokens").group == "ai"

    for bad in (999, 64001, 0, "16000", 1.5, True):
        with pytest.raises(SettingsError):
            settings.set("ai.max_tokens", bad)
    with pytest.raises(SettingsError):
        settings.set_text("ai.max_tokens", "plenty")
    assert _values(settings)["ai.max_tokens"] == 16000

    settings.set_text("ai.max_tokens", "1000")
    settings.set("ai.max_tokens", 64000)
    settings.save()
    assert _values(_load())["ai.max_tokens"] == 64000


def test_ai_reask_count(data_dir):
    """Plan 025 M3 K7: how often an ungrounded explanation is asked for again, its default and range."""
    settings = _load()
    assert _values(settings)["ai.reask_count"] == 1
    assert settings.field("ai.reask_count").group == "ai"

    for bad in (-1, 6, "1", 1.5, True):
        with pytest.raises(SettingsError):
            settings.set("ai.reask_count", bad)
    with pytest.raises(SettingsError):
        settings.set_text("ai.reask_count", "twice")
    assert _values(settings)["ai.reask_count"] == 1

    settings.set_text("ai.reask_count", "0")
    assert _values(settings)["ai.reask_count"] == 0
    settings.set("ai.reask_count", 5)
    settings.save()
    assert _values(_load())["ai.reask_count"] == 5


def _dashboard_setting(key, default, low, high):
    """A `dashboard.*` setting: its default, group, bounds, invalid values and labels in en and pl."""
    from pathlib import Path

    import chess_coach

    settings = _load()
    assert key in settings.fields, key
    assert _values(settings)[key] == default, key
    field = settings.field(key)
    assert (field.group, field.type, field.minimum, field.maximum) == ("dashboard", "int", low, high), key
    for bad in (low - 1, high + 1, str(default), 2.5, True):
        with pytest.raises(SettingsError):
            settings.set(key, bad)
    with pytest.raises(SettingsError):
        settings.set_text(key, "many")
    assert _values(settings)[key] == default, key
    settings.set(key, low)
    settings.set(key, high)
    settings.save()
    assert _values(_load())[key] == high, key
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert catalogue.get(field.label), (language, field.label)
        assert catalogue.get("settings.group.dashboard"), language


def test_dashboard_settings_m1(data_dir):
    """Plan 036 M1 K5: how many mistake categories the dashboard's weakness profile shows."""
    _dashboard_setting("dashboard.top_categories", 3, 1, 20)


def test_dashboard_settings_m2(data_dir):
    """Plan 036 M2 K8: the days of the dashboard's window."""
    _dashboard_setting("dashboard.window_days", 90, 1, 3650)


def test_dashboard_settings_m3(data_dir):
    """Plan 036 M3 K6: the weeks of the dashboard's trend."""
    _dashboard_setting("dashboard.trend_weeks", 12, 1, 104)


def test_dashboard_settings_m5(data_dir):
    """Plan 036 M5 K10: how many recent games the dashboard lists."""
    _dashboard_setting("dashboard.recent_games", 5, 1, 50)


def test_dashboard_settings_tilt(data_dir):
    """Plan 062 AC-07: the minutes after a lost game that put the next game in the dashboard's after-loss group."""
    _dashboard_setting("dashboard.tilt_gap_minutes", 30, 1, 1440)


def test_mistakes_material_level(data_dir):
    """Plan 062 AC-07: the pawns from which the explorer's material filter counts the player up or down."""
    from pathlib import Path

    import chess_coach

    key = "mistakes.material_level_pawns"
    settings = _load()
    assert key in settings.fields
    assert _values(settings)[key] == 1
    field = settings.field(key)
    assert (field.group, field.type, field.minimum, field.maximum) == ("mistakes", "int", 1, 9)
    for bad in (0, 10, "1", 2.5, True):
        with pytest.raises(SettingsError):
            settings.set(key, bad)
    assert _values(settings)[key] == 1
    settings.set(key, 9)
    settings.save()
    assert _values(_load())[key] == 9
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert catalogue.get(field.label), (language, field.label)


def test_mistakes_settings(data_dir):
    """Plan 038 M1 K7: the page size of the mistakes explorer's list, its group and labels."""
    from pathlib import Path

    import chess_coach

    key = "mistakes.page_size"
    settings = _load()
    assert key in settings.fields
    assert _values(settings)[key] == 50
    field = settings.field(key)
    assert (field.group, field.type, field.minimum, field.maximum) == ("mistakes", "int", 1, 500)
    for bad in (0, 501, "50", 2.5, True):
        with pytest.raises(SettingsError):
            settings.set(key, bad)
    with pytest.raises(SettingsError):
        settings.set_text(key, "many")
    assert _values(settings)[key] == 50
    settings.set(key, 1)
    settings.set(key, 500)
    settings.save()
    assert _values(_load())[key] == 500
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert catalogue.get(field.label), (language, field.label)
        assert catalogue.get("settings.group.mistakes"), language


def test_intlist_field():
    """Plan 043 M2 K1: the intlist field type accepts a strictly increasing list within its limits."""
    from chess_coach.settings import Field

    field = Field(key="training.boxes", type="intlist", default=[1, 3, 7, 21], group="training",
                  label="settings.training.boxes", minimum=1, maximum=365)
    assert field.validate([1, 3, 7, 21]) == [1, 3, 7, 21]
    for bad in ([], [3, 1], [1, 1], [0, 2], [1, 400], ["1"], [True, 2], [1.5, 2], "1, 3", None):
        with pytest.raises(SettingsError):
            field.validate(bad)
    assert field.parse("1, 3,7") == [1, 3, 7]
    for bad in ("1, x", "", "3, 1", " , "):
        with pytest.raises(SettingsError):
            field.parse(bad)


TRAINING_DEFAULTS = {
    "training.boxes": ("intlist", [1, 3, 7, 21], 1, 365),
    "training.answer_tolerance": ("float", 10, 0, 50),
    "training.unique_margin": ("float", 10, 0, 50),
    "training.min_quality": ("choice", "mistake", None, None),
    "training.hint_cap_some": ("int", 2, 1, 10),
    "training.hint_cap_all": ("int", 1, 1, 10),
    "training.drill_multipv": ("int", 2, 2, 5),
    "training.seconds_per_position": ("int", 40, 5, 600),
    "training.queue_size": ("int", 6, 1, 100),
}


def test_training_defaults(data_dir):
    """Plan 043 M2 K2: every training field with its type, default, limits and group."""
    from chess_coach.lenses.dictionary import QUALITY_ORDER

    settings = _load()
    training = {key for key in settings.fields if key.startswith("training.")}
    assert training == set(TRAINING_DEFAULTS)
    for key, (type_, default, low, high) in TRAINING_DEFAULTS.items():
        field = settings.field(key)
        assert (field.type, field.group, field.minimum, field.maximum) == (type_, "training", low, high), key
        assert settings.get(key) == default, key
    assert settings.field("training.min_quality").choices == QUALITY_ORDER
    assert Settings.load().get("training.boxes") == [1, 3, 7, 21]
    settings.set("training.boxes", [2, 5])
    settings.save()
    assert _load().get("training.boxes") == [2, 5]


def test_report_settings(data_dir):
    """Plan 049 AC-08: the weekly report's settings, their defaults and ranges, labelled in en and pl."""
    from pathlib import Path

    import chess_coach

    expected = {
        "report.priorities": (3, 1, 10),
        "report.average_weeks": (4, 1, 52),
        "report.compare_weeks": (4, 1, 52),
        "report.same_pct": (10, 0, 100),
        "report.same_eval_pawns": (0.1, 0, 5),
    }
    locales = Path(chess_coach.__file__).parent / "locales"
    catalogues = {language: json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
                  for language in ("en", "pl")}
    settings = _load()
    for key, (default, low, high) in expected.items():
        assert key in settings.fields, key
        assert _values(settings)[key] == pytest.approx(default), key
        field = settings.field(key)
        assert (field.group, field.minimum, field.maximum) == ("report", low, high), key
        for bad in (low - 1, high + 1):
            with pytest.raises(SettingsError):
                settings.set(key, bad)
        settings.set(key, low)
        settings.set(key, high)
        for language, catalogue in catalogues.items():
            assert catalogue.get(field.label), (language, field.label)
    for language, catalogue in catalogues.items():
        assert catalogue.get("settings.group.report"), language


# ------------------------------------------- plan 073 M5, M8: update check and doctor settings (AC-14, AC-16)


def _app_int_setting(key, default, low, high):
    settings = _load()
    assert _values(settings)[key] == default, key
    field = settings.field(key)
    assert (field.group, field.type, field.minimum, field.maximum) == ("app", "int", low, high), key
    for bad in (low - 1, high + 1):
        with pytest.raises(SettingsError):
            settings.set(key, bad)
    with pytest.raises(SettingsError):
        settings.set_text(key, "often")
    settings.set(key, low)
    settings.set(key, high)
    settings.save()
    assert _values(_load())[key] == high, key


def test_update_check_hours_setting(data_dir):
    _app_int_setting("app.update_check_hours", 24, 1, 720)


def test_doctor_engine_seconds_setting(data_dir):
    _app_int_setting("app.doctor_engine_seconds", 10, 1, 120)


def test_update_repo_setting(data_dir):
    settings = _load()
    assert _values(settings)["app.update_repo"] == "etobod/chess-coach"
    field = settings.field("app.update_repo")
    assert (field.group, field.type) == ("app", "str")
    for bad in ("chess-coach", "etobod/", "/chess-coach", "etobod/chess coach", "a/b/c",
                "https://github.com/etobod/chess-coach"):
        with pytest.raises(SettingsError):
            settings.set("app.update_repo", bad)
    settings.set("app.update_repo", "Some-One/my.repo_2")
    settings.save()
    assert _values(_load())["app.update_repo"] == "Some-One/my.repo_2"


def test_restore_max_mb_field():
    """Plan 077 AC-07: the restore limit is an App setting, an int of 1 to 4096 MB, 500 by default."""
    settings = Settings()
    field = settings.field("app.restore_max_mb")

    assert (field.type, field.group, field.default) == ("int", "app", 500)
    assert settings.get("app.restore_max_mb") == 500
    for good in (1, 4096):
        settings.set("app.restore_max_mb", good)
        assert settings.get("app.restore_max_mb") == good
    for bad in (0, 4097):
        with pytest.raises(SettingsError):
            settings.set("app.restore_max_mb", bad)


def test_tension_see_field(data_dir):
    """Plan 083 AC-03: `thresholds.tension_see` is a bool of the thresholds group, on by default, labelled in en and pl."""
    from pathlib import Path

    import chess_coach

    settings = _load()
    field = settings.field("thresholds.tension_see")

    assert (field.type, field.default, field.group, field.label) == (
        "bool", True, "thresholds", "settings.thresholds.tension_see")
    assert _values(settings)["thresholds.tension_see"] is True
    settings.set("thresholds.tension_see", False)
    settings.save()
    assert _values(_load())["thresholds.tension_see"] is False
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert catalogue.get("settings.thresholds.tension_see"), language


def test_ai_budget_action_field(data_dir):
    """Plan 087 AC-01: `ai.budget_action` is a choice of the AI group, Nothing / Info / Stop, Stop by default,
    labelled with its options in en and pl."""
    from pathlib import Path

    import chess_coach

    settings = _load()
    field = settings.field("ai.budget_action")

    assert (field.type, field.group, field.default) == ("choice", "ai", "stop")
    assert tuple(field.choices) == ("nothing", "info", "stop")
    assert _values(settings)["ai.budget_action"] == "stop"
    with pytest.raises(SettingsError):
        settings.set("ai.budget_action", "pause")
    settings.set("ai.budget_action", "info")
    settings.save()
    assert _values(_load())["ai.budget_action"] == "info"
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert catalogue.get(field.label), language
        for choice in field.choices:
            assert catalogue.get(f"choice.ai.budget_action.{choice}"), (language, choice)


def test_ai_explain_per_run_removed(data_dir):
    """Plan 087 AC-10: `ai.explain_per_run` is gone from the fields and both catalogues; an old file holding
    it still loads with its other values, and a save keeps working."""
    from pathlib import Path

    import chess_coach
    from chess_coach.settings import FIELDS

    assert "ai.explain_per_run" not in {f.key for f in FIELDS}
    assert "ai.explain_per_run" not in _values(_load())
    locales = Path(chess_coach.__file__).parent / "locales"
    for language in ("en", "pl"):
        catalogue = json.loads((locales / f"{language}.json").read_text(encoding="utf-8"))
        assert not [key for key in catalogue if "explain_per_run" in key], language

    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "settings.json").write_text(
        json.dumps({"ai.explain_per_run": 20, "ai.monthly_budget_usd": 7.5}), encoding="utf-8")
    settings = _load()
    assert _values(settings)["ai.monthly_budget_usd"] == 7.5
    assert "ai.explain_per_run" not in _values(settings)
    settings.set("ai.reask_count", 2)
    settings.save()
    assert _values(_load())["ai.reask_count"] == 2
