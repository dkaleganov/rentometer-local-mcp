"""What the repository itself must never hold."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SKIP_DIRS = {".git", ".venv", "dist", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
TEXT_SUFFIXES = {".py", ".md", ".toml", ".yml", ".yaml", ".json", ".txt", ".example", ""}


def tracked_text_files() -> list[Path]:
    files = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or SKIP_DIRS & set(path.relative_to(ROOT).parts):
            continue
        if path.name == "uv.lock" or path.suffix not in TEXT_SUFFIXES:
            continue
        files.append(path)
    return files


def test_no_invisible_or_direction_changing_characters() -> None:
    bad = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
    for path in tracked_text_files():
        if path.name == "test_repo_hygiene.py":
            continue
        assert not bad.search(path.read_text(encoding="utf-8")), path


@pytest.mark.parametrize(
    "pattern",
    [
        r"/Users/[A-Za-z]",
        r"/home/[a-z]+/",
        r"op://",
        r"CloudStorage",
        r"[A-Za-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail|icloud|proton)\.",
    ],
)
def test_no_machine_paths_secret_references_or_personal_mail(pattern: str) -> None:
    found = re.compile(pattern)
    for path in tracked_text_files():
        if path.name == "test_repo_hygiene.py":
            continue
        text = path.read_text(encoding="utf-8")
        if pattern == r"op://" and path.name == "README.md":
            # The README explains the 1Password reference form in general terms.
            text = text.replace("`op://` reference", "")
        assert not found.search(text), f"{path}: {pattern}"


#: Street names the fixtures use. Anything else that looks like a street
#: address fails, so a real one can't be committed by accident.
MADE_UP_STREETS = {"Example", "Sample", "Other", "Third", "Nowhere", "Main"}

STREET = re.compile(
    r"\b\d{1,6} (?:[NSEW]\.? )?((?:(?:[A-Z][A-Za-z']+|\d{1,3}(?:st|nd|rd|th)) ){1,3})"
    r"(?:Avenue|Ave|Street|St|Road|Rd|Lane|Ln|Court|Ct|Drive|Dr|Boulevard|Blvd|Way|Place|Pl"
    r"|Circle|Cir|Terrace|Ter|Highway|Hwy|Parkway|Pkwy|Trail|Trl)\b"
)

#: Mail domains that can never belong to a person: the reserved test names,
#: and the host in one URL fixture that carries a user name on purpose.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
RESERVED_MAIL = re.compile(r"(?:.+\.)?(?:test|invalid|example)|example\.(?:com|org|net)")
FIXTURE_HOSTS = {"www.rentometer.com"}


def streets(text: str) -> list[tuple[str, str]]:
    return [(match.group(0), match.group(1).strip()) for match in STREET.finditer(text)]


def test_every_address_in_the_tree_is_made_up() -> None:
    """Fixtures use Example, Sample, Other, Third, Nowhere and Main as street names."""
    for path in tracked_text_files():
        if path.name == "test_repo_hygiene.py":
            continue
        for found, name in streets(path.read_text(encoding="utf-8")):
            assert name in MADE_UP_STREETS, f"{path}: {found}"


def test_every_mail_address_in_the_tree_is_at_a_reserved_name() -> None:
    for path in tracked_text_files():
        for match in EMAIL.finditer(path.read_text(encoding="utf-8")):
            domain = match.group(1).lower()
            assert RESERVED_MAIL.fullmatch(domain) or domain in FIXTURE_HOSTS, (
                f"{path}: an address at {domain}"
            )


@pytest.mark.parametrize(
    "street",
    [
        "4410 Oak Hill|Drive",
        "77 N Maple|Blvd",
        "12 Birch|Way",
        "9 W. Elm|Street",
        "350 5th|Avenue",
        "45 W 23rd|St",
        "1200 McAllister|Street",
        "8 O'Farrell|St",
    ],
)
def test_the_address_check_sees_what_it_is_named_for(street: str) -> None:
    # Joined here so this file holds no address the check itself would flag.
    text = f"Tested against {street.replace('|', ' ')}, Unit 3."
    assert any(name not in MADE_UP_STREETS for _, name in streets(text)), text


def test_the_mail_check_sees_what_it_is_named_for() -> None:
    # Built at run time: a mail address at a name that isn't reserved must
    # never sit in the tree, this file included.
    unreserved = ".".join(("corp", "internal-tools", "com"))
    domain = EMAIL.search(f"Questions: someone@{unreserved}").group(1)
    assert not RESERVED_MAIL.fullmatch(domain)
    assert RESERVED_MAIL.fullmatch("example.test") and RESERVED_MAIL.fullmatch("mail.example")


def test_the_package_ships_its_licence_and_says_it_is_unofficial() -> None:
    assert (ROOT / "LICENSE").read_text().startswith("MIT License")
    readme = (ROOT / "README.md").read_text()
    for needle in ("not affiliated with", "trademark of Rentometer, Inc.", "your own Rentometer"):
        assert needle in readme, needle
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'license = "MIT"' in pyproject and "Unofficial" in pyproject


def test_versions_agree() -> None:
    from rentometer_local_mcp import __version__

    assert f'version = "{__version__}"' in (ROOT / "pyproject.toml").read_text()
    assert f"## {__version__}" in (ROOT / "CHANGELOG.md").read_text()
    registry = json.loads((ROOT / "server.json").read_text())
    assert registry["version"] == __version__
    assert [package["version"] for package in registry["packages"]] == [__version__]


def test_the_readme_is_pinned_to_this_version_and_works_off_github() -> None:
    """PyPI shows a frozen copy of the README. A relative link leads nowhere
    there, and a link to the default branch would drift from the release."""
    from rentometer_local_mcp import __version__
    from rentometer_local_mcp.server import SERVER_NAME, WEBSITE_URL

    readme = (ROOT / "README.md").read_text()
    installs = re.findall(rf"{re.escape(SERVER_NAME)}@([0-9][0-9A-Za-z.]*)", readme)
    assert installs and set(installs) == {__version__}, installs
    pins = re.findall(rf"{re.escape(WEBSITE_URL)}/blob/([^/)]+)/", readme)
    assert len(pins) >= 4 and set(pins) == {f"v{__version__}"}, pins
    relative = re.findall(r"\]\((?!https?://|#)[^)]+\)", readme)
    assert not relative, relative


def test_the_registry_entry_matches_the_package() -> None:
    from rentometer_local_mcp import config
    from rentometer_local_mcp.server import SERVER_NAME, SERVER_TITLE, WEBSITE_URL

    registry = json.loads((ROOT / "server.json").read_text())
    # The registry rejects a longer description.
    assert len(registry["description"]) <= 100
    assert "nofficial" in registry["description"]
    owner = WEBSITE_URL.removeprefix("https://github.com/").split("/")[0]
    assert registry["name"] == f"io.github.{owner}/{SERVER_NAME}"
    assert registry["title"] == SERVER_TITLE
    assert registry["repository"]["url"] == WEBSITE_URL
    # PyPI ownership is proved by this marker in the README.
    assert f"<!-- mcp-name: {registry['name']} -->" in (ROOT / "README.md").read_text()
    (package,) = registry["packages"]
    assert package["identifier"] == SERVER_NAME and package["transport"] == {"type": "stdio"}
    assert f'name = "{SERVER_NAME}"' in (ROOT / "pyproject.toml").read_text()
    # Every setting the server reads is listed, and nothing else.
    settings = {value for name, value in vars(config).items() if name.startswith("ENV_")}
    listed = {variable["name"]: variable for variable in package["environmentVariables"]}
    assert set(listed) == settings
    assert [name for name, variable in listed.items() if variable["isSecret"]] == [
        config.ENV_API_KEY
    ]
    # Glama lists the maintainer by GitHub handle: the owner of the repository URL.
    handle = WEBSITE_URL.removeprefix("https://github.com/").split("/")[0]
    assert json.loads((ROOT / "glama.json").read_text())["maintainers"] == [handle]


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is not installed")
def test_each_secret_rule_fires_on_a_planted_value(tmp_path: Path) -> None:
    # Built at run time so this file holds no value the scanner would flag.
    value = "".join(reversed("rA0gS5fD1jH6cY3bW9nT4pK7vX2mL8qZ"))
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "leak.txt").write_text(
        "RENTOMETER_API" + f"_KEY={value}\n"
        "Authorization: Bea" + f"rer {value}\n"
        "https://www.rentometer.com/api/v1/x?auth" + f"_key={value}\n"
    )
    report = tmp_path / "report.json"
    subprocess.run(  # noqa: S603 - a fixed command on a temporary folder
        [shutil.which("gitleaks") or "gitleaks", "dir", "--no-banner", "--redact",
         "-c", str(ROOT / ".gitleaks.toml"), "--report-format", "json",
         "--report-path", str(report), str(planted)],
        capture_output=True, check=False, timeout=60,
    )  # fmt: skip
    fired = {finding["RuleID"] for finding in json.loads(report.read_text())}
    assert {"rentometer-api-key", "rentometer-bearer-token", "rentometer-signed-link"} <= fired
