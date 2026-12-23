from __future__ import annotations

from pathlib import Path
import re
import tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github" / "workflows").is_dir():
            return parent
    raise AssertionError("repository root with .github/workflows was not found")


def _parse_pins(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)",
            line,
        )
        assert match is not None, f"constraint is not an exact version pin: {line!r}"
        name = canonicalize_name(match.group(1))
        assert name not in pins, f"duplicate constraint for {name}"
        pins[name] = match.group(2)
    return pins


def _requirement_file_lines(path: Path) -> list[str]:
    requirements: list[str] = []
    visited: set[Path] = set()

    def visit(current: Path) -> None:
        resolved = current.resolve()
        assert resolved not in visited, f"recursive requirements include: {resolved}"
        visited.add(resolved)
        for raw_line in current.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("-r "):
                visit(current.parent / line[3:].strip())
            else:
                requirements.append(line)

    visit(path)
    return requirements


def test_worker_runtime_constraints_pin_the_resolved_dependency_set() -> None:
    root = _repo_root()
    w1 = (
        root
        / "GPT"
        / "Нейросеть"
        / "Проекты"
        / "Исполнитель 3"
        / "Сессия 1"
        / "Реализация"
        / "Этап W1"
    )
    pins = _parse_pins(root / ".github" / "constraints" / "w1-runtime.constraints.txt")
    expected = {
        "attrs": "26.1.0",
        "certifi": "2026.11.20",
        "charset-normalizer": "3.5.3",
        "click": "8.5.1",
        "cloudpickle": "3.1.3",
        "dawg2-python": "0.9.0",
        "defusedxml": "0.7.1",
        "idna": "3.22",
        "iniconfig": "2.3.1",
        "joblib": "1.6.0",
        "jsonschema": "4.26.0",
        "jsonschema-specifications": "2025.9.1",
        "markdown-it-py": "4.4.0",
        "mdurl": "0.1.2",
        "nltk": "3.10.4",
        "packaging": "26.4",
        "pip": "26.3.1",
        "pluggy": "1.7.0",
        "pygments": "2.21.0",
        "pymorphy3": "2.0.6",
        "pymorphy3-dicts-ru": "2.4.417150.4580142",
        "pytest": "9.2.0",
        "referencing": "0.37.0",
        "regex": "2026.12.19",
        "requests": "2.34.2",
        "rpds-py": "2026.9.1",
        "tiktoken": "0.14.0",
        "tqdm": "4.70.2",
        "typing-extensions": "4.16.0",
        "urllib3": "2.8.1",
    }
    assert pins == expected


def test_worker_constraints_cover_all_declared_runtime_and_build_requirements() -> None:
    root = _repo_root()
    w1 = (
        root
        / "GPT"
        / "Нейросеть"
        / "Проекты"
        / "Исполнитель 3"
        / "Сессия 1"
        / "Реализация"
        / "Этап W1"
    )
    runtime_pins = _parse_pins(root / ".github" / "constraints" / "w1-runtime.constraints.txt")
    build_pins = _parse_pins(root / ".github" / "constraints" / "w1-build.constraints.txt")

    package_specs = [
        (
            root
            / "GPT"
            / "Нейросеть"
            / "Проекты"
            / "Исполнитель 1"
            / "Сессия 1"
            / "Реализация"
            / "pyproject.toml",
            ("dependencies",),
        ),
        (
            root
            / "GPT"
            / "Нейросеть"
            / "Проекты"
            / "Исполнитель 3"
            / "Сессия 1"
            / "Реализация"
            / "Этап Б1"
            / "pyproject.toml",
            ("dependencies", "test"),
        ),
        (
            root
            / "GPT"
            / "Нейросеть"
            / "Проекты"
            / "Исполнитель 3"
            / "Сессия 1"
            / "Реализация"
            / "Этап В1"
            / "pyproject.toml",
            ("dependencies", "test"),
        ),
        (
            root
            / "GPT"
            / "Нейросеть"
            / "Проекты"
            / "Исполнитель 2"
            / "Сессия 1"
            / "Реализация"
            / "source"
            / "pyproject.toml",
            ("dependencies",),
        ),
        (
            root
            / "GPT"
            / "Нейросеть"
            / "Проекты"
            / "Исполнитель 3"
            / "Сессия 1"
            / "Реализация"
            / "Этап В2.2"
            / "pyproject.toml",
            ("dependencies", "test"),
        ),
        (w1 / "pyproject.toml", ("dependencies", "test")),
    ]

    required_runtime: dict[str, list[Requirement]] = {}
    required_build: dict[str, list[Requirement]] = {}

    def add_requirement(
        inventory: dict[str, list[Requirement]],
        raw: str,
    ) -> None:
        requirement = Requirement(raw)
        name = canonicalize_name(requirement.name)
        inventory.setdefault(name, []).append(requirement)

    for path, groups in package_specs:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        build = data.get("build-system", {})
        for raw in build.get("requires", []):
            add_requirement(required_build, raw)

        project = data.get("project", {})
        for raw in project.get("dependencies", []):
            add_requirement(required_runtime, raw)
        optional = project.get("optional-dependencies", {})
        for group in groups:
            if group == "dependencies":
                continue
            for raw in optional.get(group, []):
                add_requirement(required_runtime, raw)

    e1_requirements = (
        root
        / "GPT"
        / "Нейросеть"
        / "Проекты"
        / "Исполнитель 1"
        / "Сессия 1"
        / "Реализация"
        / "requirements-dev.txt"
    )
    for raw in _requirement_file_lines(e1_requirements):
        add_requirement(required_runtime, raw)

    assert set(required_runtime) <= set(runtime_pins)
    assert set(required_build) <= set(build_pins)

    # A name-only inventory lets an exact pin violate a declared range while
    # still passing. Check every declared specifier against the actual pinned
    # version, including requirements pulled in through nested -r includes.
    for name, requirements in required_runtime.items():
        pinned_version = Version(runtime_pins[name])
        for requirement in requirements:
            assert requirement.specifier.contains(
                pinned_version,
                prereleases=True,
            ), (
                f"runtime pin {name}=={pinned_version} violates "
                f"declared requirement {requirement}"
            )

    for name, requirements in required_build.items():
        pinned_version = Version(build_pins[name])
        for requirement in requirements:
            assert requirement.specifier.contains(
                pinned_version,
                prereleases=True,
            ), (
                f"build pin {name}=={pinned_version} violates "
                f"declared requirement {requirement}"
            )

    assert build_pins == {"setuptools": "84.2.1", "wheel": "0.48.0"}


def test_production_worker_uses_separate_runtime_and_build_constraints() -> None:
    root = _repo_root()
    workflow = (
        root / ".github" / "workflows" / "sfra-w1-issue-worker.yml"
    ).read_text(encoding="utf-8")

    assert 'python-version: "3.11.18"' in workflow
    assert 'python -m pip install --disable-pip-version-check --upgrade "pip==26.3.1"' in workflow
    assert "PIP_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-runtime.constraints.txt" in workflow
    assert "PIP_BUILD_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-build.constraints.txt" in workflow
    assert 'constraints = Path(".github/constraints/w1-runtime.constraints.txt")' in workflow
    worker_sparse = workflow.split("sparse-checkout: |", maxsplit=1)[1]
    worker_sparse = worker_sparse.split("\n\n      - name: Assert exact event checkout", maxsplit=1)[0]
    assert ".github/constraints" in worker_sparse
    assert "python -m pip check" in workflow
    assert "W1_RUNTIME_DEPENDENCY_VERSIONS=VERIFIED" in workflow

    fixture_workflow = (
        root / ".github" / "workflows" / "sfra-web-adapter-w1-tests.yml"
    ).read_text(encoding="utf-8")
    assert 'python-version: "3.11.18"' in fixture_workflow
    assert "PIP_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-runtime.constraints.txt" in fixture_workflow
    assert "PIP_BUILD_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-build.constraints.txt" in fixture_workflow
    assert 'constraints = Path(".github/constraints/w1-runtime.constraints.txt")' in fixture_workflow
    fixture_sparse = fixture_workflow.split("sparse-checkout: |", maxsplit=1)[1]
    fixture_sparse = fixture_sparse.split("\n      sparse-checkout-cone-mode:", maxsplit=1)[0]
    assert ".github/constraints" in fixture_sparse
    assert "python -m pip check" in fixture_workflow
    assert "W1_RUNTIME_DEPENDENCY_VERSIONS=VERIFIED" in fixture_workflow

    synthetic_probe = (
        root / ".github" / "workflows" / "sfra-w1-synthetic-issue-probe.yml"
    ).read_text(encoding="utf-8")
    assert 'python-version: "3.11.18"' in synthetic_probe
    assert "PIP_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-runtime.constraints.txt" in synthetic_probe
    assert "PIP_BUILD_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-build.constraints.txt" in synthetic_probe
    assert 'python -m pip install --disable-pip-version-check --upgrade "pip==26.3.1"' in synthetic_probe
    assert "python -m pip install \"pytest==8.4.2\"" not in synthetic_probe
    assert "python -m pip check" in synthetic_probe

    def synthetic_step(name: str) -> str:
        marker = f"      - name: {name}"
        start = synthetic_probe.index(marker)
        end = synthetic_probe.find(chr(10) + "      - name:", start + len(marker))
        return synthetic_probe[start:] if end < 0 else synthetic_probe[start:end]

    synthetic_test_sparse = synthetic_probe.split(
        "- name: Check out only SFRA runtime packages",
        maxsplit=1,
    )[1].split("sparse-checkout-cone-mode:", maxsplit=1)[0]
    assert ".github/constraints" in synthetic_test_sparse
    synthetic_test_install = synthetic_step("Install the isolated SFRA runtime and test dependencies")
    synthetic_issue_install = synthetic_step("Install the isolated SFRA runtime")
    constraint_env = (
        "PIP_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-runtime.constraints.txt",
        "PIP_BUILD_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-build.constraints.txt",
    )
    for install_step in (synthetic_test_install, synthetic_issue_install):
        assert all(item in install_step for item in constraint_env)
        assert 'python -m pip install --disable-pip-version-check --upgrade "pip==26.3.1"' in install_step
        assert "python -m pip check" in install_step
    issue_sparse = synthetic_probe.split(
        "- name: Check out only SFRA runtime packages (never ГП or sfra-state)",
        maxsplit=1,
    )[1].split("sparse-checkout-cone-mode:", maxsplit=1)[0]
    assert ".github/constraints" in issue_sparse

    pilot_workflow = (
        root / ".github" / "workflows" / "sfra-w1-real-materials-pilot.yml"
    ).read_text(encoding="utf-8")
    assert "PIP_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-runtime.constraints.txt" in pilot_workflow
    assert "PIP_BUILD_CONSTRAINT: ${{ github.workspace }}/.github/constraints/w1-build.constraints.txt" in pilot_workflow
    assert "W1_RUNTIME_DEPENDENCY_VERSIONS=VERIFIED" in pilot_workflow

    def workflow_step(name: str) -> str:
        marker = f"      - name: {name}"
        start = pilot_workflow.index(marker)
        end = pilot_workflow.find(chr(10) + "      - name:", start + len(marker))
        return pilot_workflow[start:] if end < 0 else pilot_workflow[start:end]

    manual_setup = workflow_step("Set up Python before manual source checkout")
    manual_install = workflow_step("Install pinned SFRA runtime packages before manual source checkout")

    assert manual_setup.count("if: github.event_name == 'workflow_dispatch'") == 1
    assert manual_install.count("if: github.event_name == 'workflow_dispatch'") == 1

    # Source-reading pilot execution is manual-only. PRs run only the isolated
    # harness job; the removed historical PR pilot must not reappear.
    assert "Set up Python for the historical PR pilot" not in pilot_workflow
    assert "Install pinned SFRA runtime packages for the historical PR pilot" not in pilot_workflow
    pilot_job = pilot_workflow.split("  real-materials-pilot:", maxsplit=1)[1].split(
        "  harness-tests:", maxsplit=1
    )[0]
    assert "github.event_name == 'workflow_dispatch'" in pilot_job
    assert "github.ref == 'refs/heads/main'" in pilot_job
    assert "inputs.confirm_read_only == true" in pilot_job
    assert "if: github.event_name == 'pull_request'" in pilot_workflow
