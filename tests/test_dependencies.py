"""Runtime declarations stay minimal; test/build locks have a separate scope."""

from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from scripts.build_plugin import build

ROOT = Path(__file__).resolve().parents[1]
# Installation constraints need a concrete API incompatibility. CI versions
# describe environments we exercised and are independent of these limits.
API_BOUNDS = {
    (
        "astrbot",
        ">=4.26.8",
    ): "metadata-only conversation lookup (include_history=False)",
    ("httpx", ">=0.20"): "follow_redirects and handle_async_request(request)",
    ("cryptography", ">=2.0"): "AESGCM.encrypt and AESGCM.decrypt",
    ("pillow", ">=9.1"): "Image.Resampling.LANCZOS",
}


def requirements(path):
    return {
        canonicalize_name(requirement.name): requirement
        for raw in path.read_text(encoding="utf-8").splitlines()
        if (line := raw.partition("#")[0].strip())
        for requirement in (Requirement(line),)
    }


def metadata_value(key):
    return next(
        line.split(":", 1)[1].strip().strip("\"'")
        for line in (ROOT / "metadata.yaml").read_text(encoding="utf-8").splitlines()
        if line.startswith(key + ":")
    )


def test_runtime_bounds_need_evidence():
    declarations = {
        name: requirement.specifier
        for name, requirement in requirements(ROOT / "requirements.txt").items()
    }
    declarations["astrbot"] = SpecifierSet(metadata_value("astrbot_version"))
    for name, specifiers in declarations.items():
        for spec in specifiers:
            assert (name, str(spec)) in API_BOUNDS, (
                f"Document why {name}{spec} is needed"
            )


def test_host_protected_dependencies_are_accepted_by_source_and_archive(tmp_path):
    import zipfile

    declared = requirements(ROOT / "requirements.txt")
    for name, host in requirements(ROOT / "tests/fixtures/host-pillow13.txt").items():
        (protected,) = host.specifier
        assert protected.operator == "=="
        assert protected.version in declared[name].specifier, name
    with zipfile.ZipFile(build(metadata_value("version"), tmp_path)) as archive:
        archived = archive.read("requirements.txt").decode("utf-8")
    assert archived == (ROOT / "requirements.txt").read_text(encoding="utf-8")


def test_required_font_gate_cannot_silently_skip(monkeypatch):
    # Import by the pytest module name; tests/ is not a production package.
    from test_cards import BitmapTests

    monkeypatch.delenv("QUOTA_TEST_FONT", raising=False)
    monkeypatch.setenv("QUOTA_REQUIRE_TEST_FONT", "1")
    with pytest.raises(RuntimeError, match="QUOTA_TEST_FONT is required"):
        BitmapTests.setUpClass()
