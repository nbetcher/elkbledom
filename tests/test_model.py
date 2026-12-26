"""The model table, the protocol layer and address handling."""

import asyncio
import json
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.elkbledomrite import model as model_module
from custom_components.elkbledomrite.address import (
    addresses_equal,
    is_valid_address,
    normalize_address,
)
from custom_components.elkbledomrite.limits import EffectSpeedLimits
from custom_components.elkbledomrite.model import Model, async_get_models
from custom_components.elkbledomrite.protocol import ElkProtocol

from .common import ADDRESS, COMPONENT, DEFINITIONS, MODEL_KEYS, MODEL_ROWS, ROWS_BY_KEY

FIXED_FRAME_MODELS = ("XSL-", "LED LIGHT STRIP")
NAMES = {row["name"] for row in MODEL_ROWS}


@pytest.fixture
def model() -> Model:
    """Return the shipped tables."""
    return Model(MODEL_ROWS, DEFINITIONS)


# The shipped tables


def test_supported_models_never_regress(model: Model) -> None:
    assert {"ELK-BLEDOM0E", "XSL-", "LED LIGHT STRIP"} <= NAMES
    assert len(MODEL_ROWS) == len(MODEL_KEYS) == len(set(MODEL_KEYS)) == 24
    assert set(model.get_models()) == NAMES
    assert set(model.get_models_display_dict()) == set(MODEL_KEYS)


def test_every_supported_name_has_a_discovery_matcher() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    patterns = [matcher["local_name"] for matcher in manifest["bluetooth"]]
    for name in NAMES:
        assert any(fnmatchcase(name, pattern) for pattern in patterns), name


def test_captured_elk_effect_frames() -> None:
    names = {"ELK-BTC", "ELK-BLEDOB", "ELK-BLEDDM", "ELK-BLEDOM0E", "ELK-BLEDOM", "ELK-BLE"}
    rows = [row for row in MODEL_ROWS if row["name"] in names]
    assert len(rows) == 7
    for row in rows:
        assert row["commands"]["effect"] == [126, 5, 3, "v", 3, 255, 255, 0, 239]
        assert row["commands"]["effect_speed"] == [126, 4, 2, "v", 255, 255, 255, 0, 239]


def test_elk_effect_frames_have_nine_bytes() -> None:
    for row in MODEL_ROWS:
        effect = row["commands"].get("effect")
        if effect and effect[0] == 126:
            assert len(effect) == 9, row["name"]
            assert effect[-1] == 239, row["name"]


# Detection


def test_detection_by_name(model: Model) -> None:
    assert model.detect_model("ELK-BLEDOM") == "ELK-BLEDOM"
    assert model.detect_model("elk-bledom0e-1234") == "ELK-BLEDOM0E"
    assert model.detect_model("ELK-BTCWCTM") == "ELK-BTCW"
    assert model.detect_model("Other") is None
    assert model.is_supported("MELK-OA10") is True
    assert model.is_supported("Other") is False
    assert model.is_supported(None) is False


def test_the_handle_only_chooses_among_rows_with_the_same_name(model: Model) -> None:
    for device_name in sorted(NAMES | {"ELK-BTCWCTM", "ELK-BLEDOM0E-1234"}):
        detected = model.detect_model(device_name)
        assert detected is not None
        for handle in (3, 9, 13, 14, 99):
            refined = model.detect_model_by_handle(device_name, handle)
            assert refined is not None
            assert ROWS_BY_KEY[refined]["name"] == ROWS_BY_KEY[detected]["name"], device_name

    assert model.detect_model_by_handle("ELK-BLEDOM", 13) == "ELK-BLEDOM#13"
    assert model.detect_model_by_handle("ELK-BLEDOM", 9) == "ELK-BLEDOM"
    assert model.detect_model_by_handle("ELK-BTCWCTM", 13) == "ELK-BTCW"
    assert model.detect_model_by_handle("ELK-BLEDOM0E", 13) == "ELK-BLEDOM0E"
    assert model.detect_model_by_handle("Other", 13) is None


def test_display_names_and_plain_lookups(model: Model) -> None:
    assert model.get_display_name_for_model("ELK-BLEDOM#13") == "ELK-BLEDOM (handle 13)"
    assert model.get_display_name_for_model("ELK-BLEDOM") == "ELK-BLEDOM"
    assert model.get_display_name_for_model("gone") == "gone"
    assert model.get_model_name_from_display("ELK-BLEDOM#13") == "ELK-BLEDOM#13"
    assert model.get_handle("ELK-BLEDOM#13") == 13
    assert model.get_handle("ELK-BLEDOM") is None
    assert model.get_write_uuid("gone") is None
    assert model.get_read_uuid("gone") is None


# Commands


def test_adjustable_commands_need_placeholders(model: Model) -> None:
    """A captured literal must not be offered as an adjustable capability."""
    cases: tuple[tuple[str, set[str], tuple[int, ...], tuple[int, ...]], ...] = (
        ("white", {"i"}, (1,), (255,)),
        ("brightness", {"i"}, (1,), (255,)),
        ("color_temp", {"w", "c"}, (0, 100), (100, 0)),
        ("color", {"r", "g", "b"}, (1, 2, 3), (4, 5, 6)),
        ("effect", {"v"}, (1,), (2,)),
        ("effect_speed", {"v"}, (0,), (100,)),
    )
    for key, row in ROWS_BY_KEY.items():
        for command, needed, first_args, second_args in cases:
            get_cmd = getattr(model, f"get_{command}_cmd")
            first, second = get_cmd(key, *first_args), get_cmd(key, *second_args)
            if needed <= set(row["commands"].get(command, [])):
                assert bytes(first) != bytes(second), (key, command)
            else:
                assert first is second is None, (key, command)


def test_fixed_commands_can_be_encoded(model: Model) -> None:
    for key in MODEL_KEYS:
        turn_on, turn_off = model.get_turn_on_cmd(key), model.get_turn_off_cmd(key)
        assert turn_on
        assert turn_off
        assert bytes(turn_on) != bytes(turn_off)
        bytes(model.get_query_cmd(key) or [])
    assert model.get_turn_on_cmd("gone") is None


def test_a_template_with_an_unknown_placeholder_is_not_a_command() -> None:
    rows = [{"name": "X", "commands": {"white": [1, "i", "z"], "turn_on": [1, "i"]}}]
    model = Model(rows, DEFINITIONS)
    assert model.get_white_cmd("X", 255) is None
    assert model.get_turn_on_cmd("X") is None


@pytest.mark.parametrize("key", FIXED_FRAME_MODELS)
def test_models_with_fixed_frames_only_switch_the_power(model: Model, key: str) -> None:
    assert model.get_turn_on_cmd(key)
    assert model.get_turn_off_cmd(key)
    assert model.get_white_cmd(key, 255) is None
    assert model.get_color_temp_cmd(key, 0, 100) is None
    assert model.get_effect_cmd(key, 135) is None
    assert model.get_effect_speed_cmd(key, 50) is None
    assert model.effect_names(key) == []


@pytest.mark.parametrize(
    ("intensity", "percent"), [(0, 0), (1, 1), (2, 1), (128, 50), (250, 98), (255, 100)]
)
def test_the_lowest_brightness_is_never_off(model: Model, intensity: int, percent: int) -> None:
    frame = model.get_brightness_cmd("ELK-BLEDOM", intensity)
    assert frame is not None
    assert frame[3] == percent


def test_brightness_after_a_color_temperature_never_repeats_the_temperature(model: Model) -> None:
    # The white command of DMRRBA-007 is its colour temperature command. Sending
    # it after a temperature would replace that temperature with "warmest".
    assert model.get_color_temp_brightness_cmd("DMRRBA-007", 255) == [90, 3, 1, 100, 0]
    assert model.get_color_temp_brightness_cmd("ELK-BTC", 255) == model.get_white_cmd(
        "ELK-BTC", 255
    )
    for key, row in ROWS_BY_KEY.items():
        template = row["commands"].get("color_temp", [])
        if {"w", "c"} <= set(template):
            prefix = template[: min(template.index("w"), template.index("c"))]
            companion = model.get_color_temp_brightness_cmd(key, 128)
            assert companion is None or companion[: len(prefix)] != prefix, key


def test_the_clock_frame(model: Model) -> None:
    frame = [0x7E, 0x07, 0x83, 1, 2, 3, 0, 0xFF, 0xEF]
    assert model.get_sync_time_cmd("ELK-BLEDOM", 1, 2, 3, 0) == frame
    assert model.get_custom_time_cmd("ELK-BLEDOM", 1, 2, 3, 0) == frame


# Limits


def test_speed_limits_stay_conservative(model: Model) -> None:
    for key in MODEL_KEYS:
        assert model.get_effect_speed_limits(key) == EffectSpeedLimits(0, 100)
    for key in (*FIXED_FRAME_MODELS, "ELK-BTCW", "gone"):
        assert model.supports_effect_speed(key) is False
    with pytest.raises(ValueError, match="0-100"):
        model.get_effect_speed_cmd("ELK-BLEDOM", 101)


@pytest.mark.parametrize("limits", [{"min": -1}, {"max": 256}, {"min": 101}, {"max": True}, []])
def test_malformed_speed_limits_are_refused(limits: Any) -> None:
    row = {**ROWS_BY_KEY["ELK-BLEDOB"], "effect_speed_range": limits}
    with pytest.raises(ValueError, match=r"Effect speed limits|effect_speed_range"):
        Model([row], DEFINITIONS).get_effect_speed_cmd("ELK-BLEDOB", 50)


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        ({}, (1800, 7000)),
        ({"min_kelvin": 2700, "max_kelvin": 6500}, (2700, 6500)),
        ({"min_kelvin": 1, "max_kelvin": "hot"}, (1800, 7000)),
        ({"min_kelvin": 5000, "max_kelvin": 4000}, (5000, 7000)),
        ({"min_kelvin": 9000, "max_kelvin": 8000}, (9000, 9100)),
    ],
)
def test_color_temperature_limits(limits: dict[str, Any], expected: tuple[int, int]) -> None:
    model = Model([{"name": "X", "color_temp_range": limits}], DEFINITIONS)
    assert model.get_min_color_temp_kelvin("X") == expected[0]
    assert model.get_max_color_temp_kelvin("X") == expected[1]


def test_microphone_support_is_opt_in() -> None:
    rows = [
        {"name": "plain"},
        {"name": "short", "mic": True},
        {"name": "long", "capabilities": {"microphone": True}},
    ]
    model = Model(rows, DEFINITIONS)
    assert [model.get_supports_mic(row["name"]) for row in rows] == [False, True, True]
    assert Model(MODEL_ROWS, DEFINITIONS).get_supports_mic("MELK") is True


# Effects


def test_every_offered_effect_can_be_sent_and_named(model: Model) -> None:
    for key in MODEL_KEYS:
        for effects_class in (None, *model.effect_classes()):
            for name in model.effect_names(key, effects_class):
                value = model.effect_value(key, name, effects_class)
                assert value is not None
                bytes(model.get_effect_cmd(key, value) or [256])
                shown = model.effect_name(key, value, effects_class)
                assert shown is not None
                assert model.effect_value(key, shown, effects_class) == value


def test_only_effects_without_a_one_byte_value_are_left_out(model: Model) -> None:
    for key, row in ROWS_BY_KEY.items():
        values = DEFINITIONS["effects_definitions"][row["effects_class"]]
        names = DEFINITIONS["effects_lists"][row["effects_list"]]
        adjustable = "v" in row["commands"].get("effect", [])
        assert model.effect_names(key) == [
            name for name in names if adjustable and 0 <= values[name] <= 255
        ]


def test_values_beyond_one_byte_are_refused(model: Model) -> None:
    for invalid in (-1, 256, *range(384, 392), True, 1.5, "1"):
        assert model.get_effect_cmd("MELK-OA21", invalid) is None
    names = model.effect_names("MELK-OA21")
    assert names
    assert not any(name.startswith("music_") for name in names)


def test_an_effect_list_can_be_replaced(model: Model) -> None:
    assert model.effect_value("ELK-BLEDOM", "crossfade_red") == 139
    assert model.effect_name("ELK-BLEDOM", 139) == "crossfade_red"
    assert model.effect_value("ELK-BLEDOM", "breath") is None
    assert model.effect_value("ELK-BLEDOM", "breath", "EFFECTS_DMRRBA") == 6
    assert model.effect_name("ELK-BLEDOM", 6, "EFFECTS_DMRRBA") == "breath"
    assert model.effect_name("ELK-BLEDOM", 250) is None
    # A class that is gone means the default one.
    assert model.effect_names("ELK-BLEDOM", "EFFECTS_GONE") == model.effect_names("ELK-BLEDOM")
    assert model.effect_value("ELK-BLEDOM", "crossfade_red", "EFFECTS_GONE") == 139


def test_the_shared_tables_cannot_be_changed_through_their_copies(model: Model) -> None:
    model.get_all_effects_definitions()["EFFECTS"].clear()
    model.get_all_effects_lists()["EFFECTS_list"].clear()
    model.get_effects_list_values("EFFECTS_list").clear()
    model.effect_classes().clear()
    model.get_models_display_dict().clear()
    assert model.get_effect_value("EFFECTS", "crossfade_red") == 139
    assert model.get_effect_value("EFFECTS", "gone") is None
    assert (
        model.get_effects_list_values("EFFECTS_list")
        == DEFINITIONS["effects_lists"]["EFFECTS_list"]
    )
    assert model.get_effects_list_values("gone") == []
    assert set(model.effect_classes()) == set(DEFINITIONS["effects_definitions"])
    assert len(model.get_models_display_dict()) == 24


# Loading


@pytest.mark.parametrize(
    ("rows", "definitions", "message"),
    [
        ([], DEFINITIONS, "No model definitions"),
        (MODEL_ROWS, {}, "Default effect definitions are missing"),
        (
            MODEL_ROWS,
            {"effects_definitions": {"EFFECTS_X": {"a": 1}}, "effects_lists": {}},
            "do not match: EFFECTS_X",
        ),
        (
            MODEL_ROWS,
            {
                "effects_definitions": {"EFFECTS": {"a": 1}},
                "effects_lists": {"EFFECTS_list": ["a", "b"]},
            },
            "do not match: EFFECTS",
        ),
        (
            MODEL_ROWS,
            {"effects_definitions": {"CUSTOM": {"a": 1}}, "effects_lists": {"CUSTOM_list": ["a"]}},
            "Default effect definitions are missing",
        ),
    ],
)
def test_inconsistent_tables_are_refused(rows: Any, definitions: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Model(rows, definitions)


async def test_the_tables_are_loaded_once(hass: HomeAssistant) -> None:
    with patch.object(model_module, "_load_models", wraps=model_module._load_models) as load:
        first, second = await asyncio.gather(async_get_models(hass), async_get_models(hass))
        third = await async_get_models(hass)
    load.assert_called_once()
    assert first is second is third
    assert first.effect_names("ELK-BLEDOM")


@pytest.mark.parametrize("problem", ["missing", "invalid"])
async def test_an_unreadable_table_is_reported_and_can_be_retried(
    hass: HomeAssistant, problem: str
) -> None:
    outcome: dict[str, Any] = (
        {"side_effect": OSError("gone")} if problem == "missing" else {"return_value": "{"}
    )
    with (
        patch.object(Path, "read_text", **outcome),
        pytest.raises(ValueError, match="could not be loaded"),
    ):
        await async_get_models(hass)
    assert (await async_get_models(hass)).get_models()


# Protocol


def test_a_record_without_a_name_keeps_the_detected_model(model: Model) -> None:
    names = iter(["MELK-OA10", None])
    protocol = ElkProtocol(model, lambda: next(names))
    protocol.detect_model()
    protocol.refine_by_handle(13)
    assert protocol.model_name == "MELK-OA10"


def test_an_unknown_name_uses_the_generic_model(
    model: Model, caplog: pytest.LogCaptureFixture
) -> None:
    protocol = ElkProtocol(model, lambda: "Other")
    assert protocol.model_name == "ELK-BLEDOM"
    protocol.detect_model()
    assert protocol.model_name == "ELK-BLEDOM"
    assert "Unknown model for device Other" in caplog.text
    protocol.refine_by_handle(13)
    assert protocol.model_name == "ELK-BLEDOM"


def test_a_forced_model_is_never_refined(model: Model) -> None:
    protocol = ElkProtocol(model, lambda: "ELK-BLEDOM", "MELK")
    protocol.detect_model()
    protocol.refine_by_handle(13)
    assert protocol.model_name == protocol.forced_model == "MELK"


@pytest.mark.parametrize(
    ("name", "login", "reads", "notifies", "extended"),
    [
        ("ELK-BLEDOM", False, True, True, False),
        ("MELK-OA10", True, False, False, True),
        ("MODELX", True, False, True, True),
        ("LEDBLE-1", False, True, False, False),
    ],
)
def test_the_name_decides_the_connection_rules(
    model: Model, name: str, login: bool, reads: bool, notifies: bool, extended: bool
) -> None:
    protocol = ElkProtocol(model, lambda: name)
    assert protocol.requires_login(name) is login
    assert protocol.requires_read_uuid(name) is reads
    assert protocol.uses_notifications(name) is notifies
    assert protocol.mic_effect_extended(name) is extended


# Addresses


@pytest.mark.parametrize(
    "address", ["aa:bb:cc:dd:ee:01", "AA-BB-CC-DD-EE-01", "aabb.ccdd.ee01", " aabbccddee01 "]
)
def test_mac_address_notations(address: str) -> None:
    assert is_valid_address(address)
    assert normalize_address(address) == ADDRESS
    assert addresses_equal(address, ADDRESS)


def test_other_addresses() -> None:
    identifier = "12345678-1234-1234-1234-1234567890ab"
    assert is_valid_address(identifier)
    assert normalize_address(identifier) == identifier.upper()
    for invalid in ("", "kitchen", "AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:0G", "AA:BB-CC:DD:EE"):
        assert is_valid_address(invalid) is False
        assert normalize_address(f" {invalid} ") == invalid
    assert addresses_equal(ADDRESS, identifier) is False
