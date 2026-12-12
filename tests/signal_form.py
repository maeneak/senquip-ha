"""Reading and filling in the Select Signals form, for the tests on the stubs.

The form has a section for the Senquip and one for each CAN port, a port's
section has a list for each kind of signal, and the frames a decoder does not
recognise are in a section of their own. These helpers find a signal wherever
it is listed, so a test says which signals it means and not where they are.
"""

from __future__ import annotations

from typing import Any


def _schema(form: Any) -> dict:
    return form["data_schema"] if "data_schema" in form else form


def lists(form: Any) -> dict[tuple[str, str], Any]:
    """Every list of the form, by section and field: its key and its selector."""
    return {
        (str(section_key), str(field)): (field, selector)
        for section_key, part in _schema(form).items()
        for field, selector in part.schema.items()
    }


def offered(form: Any, section: str | None = None, field: str | None = None) -> dict[str, str]:
    """The label of every signal offered, by key; of one section or list if given."""
    return {
        option["value"]: option["label"]
        for (in_section, in_field), (_, selector) in lists(form).items()
        if section in (None, in_section) and field in (None, in_field)
        for option in selector.config.options
    }


def ticked(form: Any, section: str | None = None) -> list[str]:
    """The signals that are ticked when the form opens."""
    return [
        key
        for (in_section, _), (field, _) in lists(form).items()
        if section in (None, in_section)
        for key in field.default
    ]


def place_of(form: Any, key: str) -> tuple[str, str]:
    """The section and the list that offer a signal."""
    places = [
        place
        for place, (_, selector) in lists(form).items()
        if key in [option["value"] for option in selector.config.options]
    ]
    assert len(places) == 1, f"{key} is offered in {places}"
    return places[0]


def signal_input(form: Any, chosen: list[str]) -> dict[str, dict[str, list[str]]]:
    """What a user sends who ticks exactly these signals."""
    data: dict[str, dict[str, list[str]]] = {}
    left = list(chosen)
    for (section, field), (_, selector) in lists(form).items():
        here = [option["value"] for option in selector.config.options]
        data.setdefault(section, {})[field] = [key for key in chosen if key in here]
        left = [key for key in left if key not in here]
    assert not left, f"the form does not offer {left}"
    return data


def unplaced_input(chosen: list[str]) -> dict[str, dict[str, list[str]]]:
    """Input for a step that is given its answer without its form being read.

    The stubs do not check a signal against the list it is sent in, and the
    step saves the ticked signals of every list alike.
    """
    return {"senquip": {"values": list(chosen)}}
