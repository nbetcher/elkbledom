"""Every text and icon that the code refers to exists, and nothing else."""

import ast
import json
import string
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant

from custom_components.elkbledomrite import config_flow
from custom_components.elkbledomrite.const import (
    DOMAIN,
    SCHEDULE_DAYS,
    BrightnessMode,
    MicEffect,
)
from custom_components.elkbledomrite.exceptions import UnsupportedCommandError
from custom_components.elkbledomrite.services import SERVICES

from .common import COMPONENT, FakeStrip, advertise, settle, setup_entry

ENGLISH: dict[str, Any] = json.loads(
    (COMPONENT / "translations" / "en.json").read_text(encoding="utf-8")
)
ICONS: dict[str, Any] = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
OTHER_LANGUAGES = sorted(
    path for path in (COMPONENT / "translations").glob("*.json") if path.stem != "en"
)
TREES = {path.stem: ast.parse(path.read_text(encoding="utf-8")) for path in COMPONENT.glob("*.py")}
ERROR_CLASSES = {"NotConnectedError", "CharacteristicMissingError", "UnsupportedCommandError"}
# Home Assistant's own flow helper asks this integration for this text.
HELPER_ABORTS = {"already_configured"}


def calls(tree: ast.Module, names: set[str]) -> Iterator[ast.Call]:
    """Yield the calls to functions or methods with one of the names."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in names:
                yield node


def constant(node: ast.AST | None) -> str:
    """Return a string constant."""
    assert isinstance(node, ast.Constant)
    assert isinstance(node.value, str)
    return node.value


def keywords(node: ast.Call) -> dict[str, ast.expr]:
    """Return the keyword arguments of a call."""
    return {item.arg: item.value for item in node.keywords if item.arg}


def placeholders(message: str) -> set[str]:
    """Return the placeholders of a text."""
    return {
        field for _text, field, _spec, _conversion in string.Formatter().parse(message) if field
    }


def test_every_exception_has_its_text_and_placeholders() -> None:
    raised: dict[str, set[str]] = {}
    for tree in TREES.values():
        for node in calls(tree, ERROR_CLASSES):
            raised[constant(node.args[0])] = set(keywords(node))
        for node in calls(tree, {"ConfigEntryNotReady", "ConfigEntryError"}):
            arguments = keywords(node)
            if not isinstance(arguments["translation_key"], ast.Constant):
                continue  # Passes on the text of an exception that is checked above.
            names = arguments["translation_placeholders"]
            assert isinstance(names, ast.Dict)
            raised[constant(arguments["translation_key"])] = {constant(key) for key in names.keys}

    texts = {key: placeholders(value["message"]) for key, value in ENGLISH["exceptions"].items()}
    assert raised == texts


async def test_an_exception_shows_its_text(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    error = UnsupportedCommandError("unsupported_effect", effect="strobe")
    assert str(error) == "The effect strobe is not available on this light"


def test_every_flow_text_exists() -> None:
    tree = TREES["config_flow"]
    config = ENGLISH["config"]

    aborts = {constant(keywords(node)["reason"]) for node in calls(tree, {"async_abort"})}
    assert set(config["abort"]) == aborts | HELPER_ABORTS

    # Errors are {"base": key}, or an assignment to one field of ``errors``.
    errors = {
        constant(text)
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, text in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "base"
    } | {
        constant(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Subscript)
        and getattr(node.targets[0].value, "id", None) == "errors"
    }
    assert set(config["error"]) == errors

    steps = {constant(keywords(node)["step_id"]) for node in calls(tree, {"async_show_form"})}
    assert steps == set(config["step"]) | set(ENGLISH["options"]["step"])


async def test_every_form_field_has_a_label_and_a_help_text(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    advertise(hass, address="AA:BB:CC:DD:EE:02")
    await settle(hass)
    picker = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    manual = await hass.config_entries.flow.async_configure(
        picker["flow_id"], {"address": config_flow.MANUAL_ADDRESS}
    )
    forms = {
        "user": picker["data_schema"],
        "manual": manual["data_schema"],
        "settings": config_flow.SETTINGS_SCHEMA,
        "reconfigure": (await entry.start_reconfigure_flow(hass))["data_schema"],
        "init": (await hass.config_entries.options.async_init(entry.entry_id))["data_schema"],
    }
    texts = ENGLISH["config"]["step"] | ENGLISH["options"]["step"]
    assert set(texts) == set(forms) | {"bluetooth_confirm"}
    for step_id, schema in forms.items():
        assert schema is not None
        fields = {str(marker) for marker in schema.schema}
        assert set(texts[step_id]["data"]) == fields, step_id
        assert set(texts[step_id]["data_description"]) == fields, step_id


def test_every_selector_choice_has_a_text() -> None:
    options = {key: set(value["options"]) for key, value in ENGLISH["selector"].items()}
    assert options == {
        "address": {config_flow.MANUAL_ADDRESS},
        "model": {config_flow.AUTOMATIC},
        "effects_class": {config_flow.AUTOMATIC},
        "schedule_days": set(SCHEDULE_DAYS),
    }


def test_every_entity_has_a_name_its_states_and_an_icon() -> None:
    expected: dict[str, set[str]] = {}
    for platform in ("light", "number", "select", "switch"):
        for node in ast.walk(TREES[platform]):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "_attr_translation_key"
            ):
                expected.setdefault(platform, set()).add(constant(node.value))

    entities = ENGLISH["entity"]
    assert {platform: set(names) for platform, names in entities.items()} == expected
    assert {platform: set(names) for platform, names in ICONS["entity"].items()} == expected
    for names in entities.values():
        assert all(value["name"] for value in names.values())
    assert set(entities["select"]["brightness_mode"]["state"]) == set(BrightnessMode)
    assert set(entities["select"]["mic_effect"]["state"]) == {
        effect.name.lower() for effect in MicEffect
    }


def test_every_action_has_its_texts_and_an_icon() -> None:
    actions = {str(name): {str(field) for field in schema or {}} for name, schema, _ in SERVICES}
    assert set(ICONS["services"]) == set(actions)
    texts = ENGLISH["services"]
    assert {name: set(text.get("fields", {})) for name, text in texts.items()} == actions
    for text in texts.values():
        for item in (text, *text.get("fields", {}).values()):
            assert item["name"]
            assert item["description"]


def assert_subset(texts: dict[str, Any], reference: dict[str, Any], path: str = "") -> None:
    """Check that every text also exists in English with the same placeholders."""
    for key, text in texts.items():
        assert key in reference, f"{path}{key}"
        if isinstance(text, dict):
            assert_subset(text, reference[key], f"{path}{key}.")
        else:
            assert text
            assert placeholders(text) == placeholders(reference[key]), f"{path}{key}"


@pytest.mark.parametrize("path", OTHER_LANGUAGES, ids=lambda path: path.stem)
def test_other_languages_only_translate_existing_texts(path: Path) -> None:
    assert_subset(json.loads(path.read_text(encoding="utf-8")), ENGLISH)
