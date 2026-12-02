#!/usr/bin/env python3
"""
Run pilot's own get-app on the release, into a real bench on the Frappe
version its frappe_core advertises: clone at the advertised commit, pilot's
app validator (repo structure, syntax, dependency declarations, imports,
Frappe compatibility), the install into the bench's venv, and the assets,
prebuilt when the app publishes them, else built. Catches install-breaking
bugs that pyproject/hooks.py inspection alone can't see. Asset builds run
under the bench's memory cap (utils/bench.py), so one too heavy for a small
bench fails here.

Requires the `pilot` package installed and what `pilot init` needs on the
host (see .github/workflows and utils/bench.py).
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from packaging.specifiers import InvalidSpecifier, Specifier, SpecifierSet
from packaging.version import InvalidVersion, Version

sys.path.insert(0, str(Path(__file__).parent))
from utils.base import Validator
from utils.bench import BUILD_MEMORY_LIMIT_MB, ValidationBench, build_oom_kills, report

from pilot.core.app import App
from pilot.exceptions import AppValidationError, BenchError
from pilot.integrations.marketplace import Marketplace

FRAPPE_REPO = "https://github.com/frappe/frappe"
FRAPPE_VERSION_URL = "https://raw.githubusercontent.com/frappe/frappe/{branch}/frappe/__init__.py"
LS_REMOTE_NO_MATCH = 2  # `git ls-remote --exit-code` found no matching ref
MIN_FRAPPE_MAJOR = 16  # Pilot benches run Frappe 16 or later


def frappe_branches_for(frappe_core: str) -> list[str]:
    """Every frappe branch to validate against, one per Frappe major the range admits from
    MIN_FRAPPE_MAJOR on, e.g. '>=15.0.0,<=17.0.0-dev' -> ['version-16', 'develop']. A range
    with no lower bound, or none from MIN_FRAPPE_MAJOR on, is rejected rather than guessed at."""
    try:
        specifiers = SpecifierSet(frappe_core, prereleases=True)
    except InvalidSpecifier as exc:
        raise AppValidationError(f"frappe_core {frappe_core!r} is not a valid version range ({exc})") from exc

    # A specifier set is an AND, so the highest floor is the effective one.
    floors = [floor for floor in map(_lower_bound, specifiers) if floor]
    if not floors:
        raise AppValidationError(
            f"frappe_core {frappe_core!r} declares no lower bound, so there is no "
            "Frappe version to validate against — declare one, e.g. '>=15.0.0,<16.0.0'"
        )
    floor_major = max(floors).major
    if floor_major >= MIN_FRAPPE_MAJOR:
        branches = [frappe_branch_for_major(floor_major, specifiers)]
    else:
        # Pilot never runs an older Frappe, so only the majors from MIN_FRAPPE_MAJOR on are checked.
        branches, floor_major = [], MIN_FRAPPE_MAJOR - 1
    for major in range(floor_major + 1, frappe_develop_version().major + 1):
        branch = f"version-{major}" if frappe_has_branch(f"version-{major}") else "develop"
        # The Frappe a bench on that branch gets today, not the major's first release.
        if branch not in branches and frappe_branch_version(branch) in specifiers:
            branches.append(branch)
    if not branches:
        raise AppValidationError(
            f"frappe_core {frappe_core!r} admits no Frappe {MIN_FRAPPE_MAJOR} or later release, "
            f"and Pilot benches run Frappe {MIN_FRAPPE_MAJOR} or later"
        )
    return branches


def frappe_branch_for_major(major: int, specifiers: SpecifierSet) -> str:
    """version-N when frappe has it; develop only when develop is Frappe N and in the range."""
    branch = f"version-{major}"
    if frappe_has_branch(branch):
        return branch
    develop = frappe_develop_version()
    if develop.major == major and develop in specifiers:
        return "develop"
    if develop.major == major:
        fix = f"to validate against develop, declare a dev floor, e.g. '>={major}.0.0-dev'"
    else:
        fix = "check the range's lower bound"
    raise AppValidationError(
        f"frappe_core {str(specifiers)!r} needs Frappe {major}, which has no {branch} branch, "
        f"and develop ({develop}) does not fit it — {fix}"
    )


def frappe_has_branch(branch: str) -> bool:
    """Raises on a failed lookup, so an outage is never read as "no such branch"."""
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", FRAPPE_REPO, f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise AppValidationError(f"Timed out looking up frappe@{branch}; run /rereview to try again") from exc
    if result.returncode == LS_REMOTE_NO_MATCH:
        return False
    if result.returncode != 0:
        raise AppValidationError(
            f"Could not look up frappe@{branch} ({result.stderr.strip()}); run /rereview to try again"
        )
    return True


def frappe_develop_version() -> Version:
    """The Frappe version on develop, e.g. '17.0.0-dev'."""
    return frappe_branch_version("develop")


def frappe_branch_version(branch: str) -> Version:
    """The Frappe version on `branch`, from its __version__, e.g. '16.40.2'."""
    url = FRAPPE_VERSION_URL.format(branch=branch)
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            source = response.read().decode()
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AppValidationError(
            f"Could not read Frappe's {branch} version ({exc}); run /rereview to try again"
        ) from exc
    match = re.search(r"^__version__\s*=\s*[\"']([^\"']+)", source, re.MULTILINE)
    if not match:
        raise AppValidationError(f"No __version__ in {url}")
    return Version(match.group(1))


def _lower_bound(specifier: Specifier) -> Version | None:
    if specifier.operator not in (">=", ">", "==", "~="):
        return None
    try:
        return Version(specifier.version.removesuffix(".*"))
    except InvalidVersion:
        return None


class GetAppValidator(Validator):
    name = "get-app validator"

    def __init__(self, release: dict, clone_dir: Path) -> None:
        super().__init__()
        self.target = release
        self.clone_dir = clone_dir

    def fail(self, message: str, **details) -> None:
        """Report install output against the app's own name, not the temp checkout."""
        super().fail(message.replace(str(self.clone_dir), self.target["name"]), **details)

    def validate(self) -> None:
        frappe_core = self.target.get("frappe_core")
        if not frappe_core:
            self.fail("No frappe_core declared — cannot determine which Frappe version to validate against")
            return

        self._reject_untruthful_metadata(frappe_core)
        try:
            frappe_branches = frappe_branches_for(frappe_core)
        except AppValidationError as exc:
            self.fail(str(exc))
            return

        for frappe_branch in frappe_branches:
            self._get_app(frappe_branch)

    def _get_app(self, frappe_branch: str) -> None:
        """get-app on a bench on `frappe_branch`; each finding names the branch it came from."""
        on_branch = f"On Frappe {frappe_branch}: "
        try:
            bench = ValidationBench(frappe_branch).get_fresh_bench()
        except Exception as exc:
            self.fail(f"{on_branch}could not set up a bench to validate against: {exc}")
            return

        oom_kills = build_oom_kills()
        try:
            app = App.from_repo(bench, self.target["repo"], self.target["branch"])
            self.validate_listed_release(app)
            if not app.is_marketplace:
                self.install_release_dependencies(bench)
            # As pilot's own get-app: a marketplace app brings its dependencies, a bare repo does not.
            app.install(commit=self.target["commit"], install_dependencies=app.is_marketplace, on_progress=report)
        except BenchError as exc:
            self.fail_install(on_branch, exc, was_killed=build_oom_kills() > oom_kills)
        except Exception as exc:
            # Anything else (unexpected pilot API change, filesystem issue,
            # etc.) must still surface as a failed check, not crash the
            # whole CI run for every remaining target.
            self.fail(f"{on_branch}get-app crashed unexpectedly: {exc!r}")

    def validate_listed_release(self, app: App) -> None:
        """get-app validates only apps the live registry does not list, so a listed
        app's new release is cloned at its commit and validated here first."""
        if not app.is_marketplace:
            return
        app.clone(report)
        app.checkout_commit(self.target["commit"])
        # As get-app does before validating: the import check resolves against declared apps.
        app.install_required_apps(report)
        app.validate()

    def install_release_dependencies(self, bench) -> None:
        """A new app is not listed yet, so get-app treats it as a bare repo and installs none of its
        dependencies; install the listed apps its release names first, as `get-app <name>` would."""
        for name in self.target.get("dependencies", {}):
            resolver = Marketplace(bench).find_app(name)
            dependency = App.from_repo(bench, resolver.repo, resolver.branch)
            dependency.install(commit=resolver.commit, install_dependencies=True, on_progress=report)

    def fail_install(self, on_branch: str, exc: BenchError, was_killed: bool) -> None:
        """Pilot's own message, unless the cap killed a build: pilot then reports only a failed
        command, or advice meant for the bench's operator."""
        if not was_killed:
            self.fail(f"{on_branch}{exc}")
            return
        self.fail(
            f"{on_branch}the asset build needed more than {BUILD_MEMORY_LIMIT_MB} MiB. Marketplace requires apps with "
            "heavy builds to publish prebuilt assets for each release commit, for a faster install "
            "experience (a GitHub release `assets-<branch>` with `<app>-<commit>.tar.gz` and its `.sha256`)",
            severity="Major",
            rule="get-app-memory",
        )

    def _reject_untruthful_metadata(self, frappe_core: str) -> None:
        """The advertised version and frappe_core must match the code at this commit."""
        pyproject = self.clone_dir / "pyproject.toml"
        if not pyproject.is_file():
            self.fail("No pyproject.toml at the advertised commit")
            return

        toml = tomllib.loads(pyproject.read_text())
        project = toml.get("project", {})
        declared = project.get("version") or self._dynamic_version(project.get("name", ""))
        advertised = self.target.get("version")
        if declared and declared != advertised:
            self.fail(f"advertised version {advertised!r} but the commit declares {declared!r}")

        in_repo = toml.get("tool", {}).get("bench", {}).get("frappe-dependencies", {}).get("frappe")
        if in_repo and in_repo != frappe_core:
            self.fail(f"advertised frappe_core {frappe_core!r} but the commit declares {in_repo!r}")

    def _dynamic_version(self, project_name: str) -> str:
        """__version__ from <module>/__init__.py, for apps using dynamic versioning."""
        init = self.clone_dir / project_name / "__init__.py"
        if not project_name or not init.is_file():
            return ""
        for line in init.read_text().splitlines():
            if line.startswith("__version__"):
                return line.split("=", 1)[-1].strip().strip("\"'")
        return ""
