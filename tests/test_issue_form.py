"""The bug report form and the issue chooser's contact link, read as YAML.

They live under ``.github``, which the sdist leaves out, so the module is skipped where they are absent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ISSUE_TEMPLATE_FOLDER = Path(__file__).resolve().parent.parent / ".github" / "ISSUE_TEMPLATE"
SECURITY_ADVISORY_URL = "https://github.com/ZviBaratz/duotape/security/advisories/new"
REQUIRED_FIELD_IDS = ("version", "install_method", "distribution_and_desktop", "doctor_output", "what_happened")
OUTPUT_FIELD_IDS = ("doctor_output", "journal_output")
PRIVACY_WARNING_WORD = "paths"

if not ISSUE_TEMPLATE_FOLDER.is_dir():
    pytest.skip("the issue templates are not in the sdist", allow_module_level=True)


def load_yaml_file(name: str) -> dict:
    """Parse one file of the issue template folder.

    Parameters
    ----------
    name : str
        File name inside ``.github/ISSUE_TEMPLATE``.

    Returns
    -------
    dict
        The parsed mapping.
    """
    parsed = yaml.safe_load((ISSUE_TEMPLATE_FOLDER / name).read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def form_fields_by_id() -> dict[str, dict]:
    """Return the bug report form's input fields keyed by their ``id``."""
    form = load_yaml_file("bug_report.yml")
    return {item["id"]: item for item in form["body"] if "id" in item}


def test_form_has_the_schema_keys() -> None:
    form = load_yaml_file("bug_report.yml")
    assert form["name"]
    assert form["description"]
    assert form["labels"] == ["bug"]


def test_form_asks_for_every_field_and_requires_all_but_the_journal() -> None:
    fields = form_fields_by_id()
    for field_id in (*REQUIRED_FIELD_IDS, "journal_output", "what_you_expected"):
        assert field_id in fields
    for field_id in REQUIRED_FIELD_IDS:
        assert fields[field_id]["validations"]["required"] is True
    assert not fields["journal_output"].get("validations", {}).get("required")


@pytest.mark.parametrize("field_id", OUTPUT_FIELD_IDS)
def test_output_fields_warn_about_private_paths_and_render_as_text(field_id: str) -> None:
    field = form_fields_by_id()[field_id]
    assert PRIVACY_WARNING_WORD in field["attributes"]["description"]
    assert field["attributes"]["render"] == "text"


def test_install_method_dropdown_lists_the_ways_to_install() -> None:
    options = form_fields_by_id()["install_method"]["attributes"]["options"]
    assert len(options) == 5


def test_config_allows_blank_issues_and_links_to_the_security_advisory() -> None:
    config = load_yaml_file("config.yml")
    assert config["blank_issues_enabled"] is True
    assert [link["url"] for link in config["contact_links"]] == [SECURITY_ADVISORY_URL]
