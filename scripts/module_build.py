#!/usr/bin/env python3
"""Resolve reproducible image dependencies from a selected module set."""

import argparse
import ast
import importlib
import json
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path


def load_catalog(path: Path) -> dict:
    catalog = json.loads(path.read_text())
    if catalog.get("format_version") != 1 or not isinstance(catalog.get("modules"), dict):
        raise SystemExit(f"Unsupported module catalog: {path}")
    return catalog


# Written into a module folder that came from its own repository: the address it was
# asked for by, then the commit that was fetched. The committed catalog describes
# this repository, so such a module is not part of it.
EXTERNAL_MARKER = ".external"


def generate_catalog(project: Path) -> dict:
    sys.path.insert(0, str(project))
    import app.modules as modules_package

    optional_dependencies = tomllib.loads((project / "pyproject.toml").read_text())["project"].get(
        "optional-dependencies", {}
    )
    specs = []
    for _importer, package, is_package in pkgutil.iter_modules(
        modules_package.__path__, prefix="app.modules."
    ):
        if not is_package or package == "app.modules.system":
            continue
        spec = importlib.import_module(f"{package}.module").MODULE
        folder = Path(importlib.import_module(package).__file__).parent
        if spec.bundled and not (folder / EXTERNAL_MARKER).is_file():
            specs.append(spec)
    # System group lives one level deeper; ids are unchanged.
    try:
        import app.modules.system as system_package

        for _importer, package, is_package in pkgutil.iter_modules(
            system_package.__path__, prefix="app.modules.system."
        ):
            if not is_package:
                continue
            spec = importlib.import_module(f"{package}.module").MODULE
            if spec.bundled:
                specs.append(spec)
    except ImportError:
        pass

    modules = {}
    for spec in sorted(specs, key=lambda item: item.id):
        if spec.dependency_extra and spec.dependency_extra not in optional_dependencies:
            raise SystemExit(
                f"Module {spec.id!r} references missing optional dependency {spec.dependency_extra!r}"
            )
        modules[spec.id] = {
            "required": spec.required,
            "extra": spec.dependency_extra,
            "system_packages": list(spec.system_packages),
        }

    return {
        "format_version": 1,
        "default_modules": [
            spec.id
            for spec in sorted(specs, key=lambda item: (item.order, item.id))
            if spec.default_enabled and not spec.required
        ],
        "modules": modules,
    }


def component_errors(registry, record) -> list[str]:
    """Everything a manifest names, loaded; a manifest alone proves nothing of it."""
    spec = record.spec
    objects = [
        spec.router,
        spec.startup,
        spec.shutdown,
        spec.file_cleanup,
        spec.module_cleanup,
        spec.package_resolver,
        spec.entity_resolver,
        spec.share.provider if spec.share else None,
    ]
    for integration in spec.integrations:
        objects += [
            integration.handler,
            integration.request_model,
            integration.result_model,
            integration.resource_handler,
            integration.resource_request_model,
        ]
    errors = []
    for path in dict.fromkeys(filter(None, [spec.models, spec.tasks, spec.i18n, *objects])):
        try:
            if ":" in path:
                registry._load_object(path)
            else:
                importlib.import_module(path)
        except Exception as exc:
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
    if spec.templates:
        folder = Path(importlib.import_module(record.package).__file__).parent / spec.templates
        if not folder.is_dir():
            errors.append(f"no such folder: {spec.templates}")
    return errors


def boundary_errors(registry, module_ids: set[str], project: Path) -> list[str]:
    """Where one of these modules reaches into another one past the contracts."""
    from scripts.module_graph import address_owners, hidden_references, isolation_violations, table_owners

    found = [
        *isolation_violations(project),
        *hidden_references(address_owners(registry), table_owners(registry), project),
    ]
    return [
        f"{item.path}:{item.line} uses {item.target} directly ({item.reference})"
        for item in found
        if item.source in module_ids
    ]


def verify(project: Path) -> None:
    """Fail the image build when an installed module cannot work in it.

    A library that only another module declares is missing here as soon as that
    module is left out, so the bundled modules are loaded as well.
    """
    sys.path.insert(0, str(project))
    from app.core.modules import module_registry

    external = {marker.parent.name for marker in (project / "app/modules").glob(f"*/{EXTERNAL_MARKER}")}
    print(module_registry.diagnostics())
    failed = [
        f"{record.id}: {record.error}"
        for record in module_registry.records
        if record.id in external and record.error
    ]
    missing = external - {record.id for record in module_registry.records}
    if failed or missing:
        raise SystemExit(f"External modules do not load: {'; '.join([*failed, *sorted(missing)])}")
    broken = [
        f"{record.id}: {error}"
        for record in module_registry.installed_records()
        for error in component_errors(module_registry, record)
    ]
    if broken:
        raise SystemExit("Modules do not load:\n  " + "\n  ".join(broken))
    crossed = boundary_errors(module_registry, external, project)
    if crossed:
        raise SystemExit("External modules cross a module boundary:\n  " + "\n  ".join(crossed))


def write_catalog(path: Path, catalog: dict) -> None:
    path.write_text(json.dumps(catalog, indent=2, ensure_ascii=True) + "\n")


# Modules taken out of the codebase. An existing .env may still name them in
# NETSANCTUM_MODULES; they are skipped with a note instead of failing the build.
# Keep in sync with RETIRED_MODULE_IDS in app/core/modules.py.
RETIRED_MODULES = frozenset({"miku"})


def resolve_modules(catalog: dict, selection: str, external: frozenset[str] = frozenset()) -> list[str]:
    available = catalog["modules"]
    requested = selection.strip()
    if requested in {"", "default"}:
        selected = set(catalog["default_modules"])
    elif requested == "core":
        selected = set()
    else:
        selected = {item.strip() for item in requested.split(",") if item.strip()}
        retired = selected & RETIRED_MODULES
        if retired:
            print(f"Skipping retired modules: {', '.join(sorted(retired))}", file=sys.stderr)
            selected -= retired
        # A module that moved to its own repository may still be named here.
        selected -= external

    selected.update(module_id for module_id, data in available.items() if data.get("required"))
    unknown = selected - set(available)
    if unknown:
        raise SystemExit(f"Unknown modules: {', '.join(sorted(unknown))}")
    return [module_id for module_id in available if module_id in selected]


def dependency_extras(catalog: dict, modules: list[str]) -> list[str]:
    return sorted(
        {extra for module_id in modules if (extra := catalog["modules"][module_id].get("extra")) is not None}
    )


def system_packages(catalog: dict, modules: list[str]) -> list[str]:
    return sorted(
        {
            package
            for module_id in modules
            for package in catalog["modules"][module_id].get("system_packages", [])
        }
    )


def _normalize_module_id(raw_package: str) -> str:
    name = raw_package.strip().split("[", 1)[0].strip().lower().replace("-", "_")
    return name


_MODULE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


def parse_external_modules(selection: str) -> list[tuple[str, str]]:
    """Parse ``NETSANCTUM_EXTERNAL_MODULES`` into ``(module_id, pip_spec)`` pairs.

    Each comma-separated item is either a plain module id / package name
    (``my_module`` or ``my-module``) implying ``pip install my_module``, or
    a PEP 508 requirement (``my_module @ git+https://...``) whose package
    name before ``@`` is the module id. The module id must equal the
    entry-point name declared by the external package.
    """
    parsed: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in selection.split(","):
        spec = item.strip()
        if not spec:
            continue
        module_id = _normalize_module_id(spec.split("@", 1)[0])
        if not _MODULE_ID_PATTERN.fullmatch(module_id):
            raise SystemExit(f"Invalid external module id: {module_id!r} (from {spec!r})")
        if module_id in seen:
            raise SystemExit(f"Duplicate external module: {module_id!r}")
        seen.add(module_id)
        parsed.append((module_id, spec))
    return parsed


def is_repository(item: str) -> bool:
    """A bare git address: a module folder, as opposed to a pip requirement."""
    return item.startswith("https://")


def split_external(selection: str) -> tuple[list[str], str]:
    """Separate module repositories from the pip requirements."""
    items = [item.strip() for item in selection.split(",") if item.strip()]
    return [item for item in items if is_repository(item)], ",".join(
        item for item in items if not is_repository(item)
    )


def read_manifest(path: Path) -> dict:
    """The literal fields of ``MODULE = ModuleSpec(...)``, read without running it."""
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "MODULE" for target in node.targets):
            continue
        fields = {}
        for keyword in node.value.keywords:
            if keyword.arg in {"id", "system_packages"}:
                fields[keyword.arg] = ast.literal_eval(keyword.value)
        return fields
    return {}


def clone(url: str, ref: str, target: Path) -> str:
    """Fetch one version of a repository and return its commit."""
    git = ["git", "-C", str(target)]
    subprocess.run(["git", "init", "--quiet", str(target)], check=True)
    subprocess.run([*git, "fetch", "--quiet", "--depth", "1", url, ref or "HEAD"], check=True)
    subprocess.run([*git, "checkout", "--quiet", "FETCH_HEAD"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return head.stdout.strip()


def fetch_modules(selection: str, target: Path) -> list[str]:
    """Download module repositories into ``target`` for the image build.

    A repository is a module folder: ``module.py`` at its root, optionally
    ``requirements.txt`` for Python libraries and ``static/`` for files the
    module's pages load. Append ``#<branch, tag or commit>`` to pin a version.
    """
    repositories, _requirements = split_external(selection)
    for name in ("modules", "static"):
        (target / name).mkdir(parents=True, exist_ok=True)
    ids: list[str] = []
    requirements: list[str] = []
    packages: set[str] = set()
    for item in repositories:
        url, _, ref = item.partition("#")
        with tempfile.TemporaryDirectory() as work:
            checkout = Path(work) / "checkout"
            commit = clone(url, ref, checkout)
            shutil.rmtree(checkout / ".git", ignore_errors=True)
            if any(path.is_symlink() for path in checkout.rglob("*")):
                raise SystemExit(f"Module repository contains a symbolic link: {url}")
            manifest = read_manifest(checkout / "module.py") if (checkout / "module.py").is_file() else {}
            module_id = manifest.get("id", "")
            if not _MODULE_ID_PATTERN.fullmatch(module_id) or not (checkout / "__init__.py").is_file():
                raise SystemExit(f"Not a module repository: {url}")
            if module_id in ids:
                raise SystemExit(f"Duplicate external module: {module_id!r}")
            ids.append(module_id)
            packages.update(manifest.get("system_packages", ()))
            if (checkout / "requirements.txt").is_file():
                requirements.extend((checkout / "requirements.txt").read_text().splitlines())
            for asset in sorted((checkout / "static").glob("*")):
                if (target / "static" / asset.name).exists():
                    raise SystemExit(f"Two modules ship the static file {asset.name!r}")
                shutil.copy(asset, target / "static" / asset.name)
            shutil.copytree(checkout, target / "modules" / module_id)
            (target / "modules" / module_id / EXTERNAL_MARKER).write_text(f"{item}\n{commit}\n")
    (target / "ids").write_text(",".join(ids) + "\n")
    (target / "system").write_text(" ".join(sorted(packages)) + "\n")
    (target / "requirements.txt").write_text("".join(f"{line}\n" for line in requirements))
    return ids


def fetched_ids(fetched: Path | None) -> list[str]:
    if fetched is None:
        return []
    return [item for item in (fetched / "ids").read_text().strip().split(",") if item]


def resolve_external_modules(project: Path, selection: str) -> list[str]:
    del project  # kept for call-site compatibility; externals no longer need main pyproject extras
    return sorted(module_id for module_id, _spec in parse_external_modules(selection))


def install_external(environment: Path, requirements: list[str], env: dict[str, str]) -> None:
    """Add external modules' libraries without moving any version already installed.

    What is there came from ``uv.lock`` and the core runs on it. A module that needs
    another version of the same library fails the build instead of replacing it.
    """
    python = ["--python", str(environment / "bin" / "python")]
    with tempfile.TemporaryDirectory() as work:
        constraints = Path(work) / "locked.txt"
        with constraints.open("w") as output:
            subprocess.run(["uv", "pip", "freeze", *python], env=env, check=True, stdout=output)
        command = ["uv", "pip", "install", *python, "--constraint", str(constraints), *requirements]
        if subprocess.run(command, env=env).returncode:
            raise SystemExit(
                "Cannot install the external modules' libraries. If uv names a conflict above, "
                "a module asks for a version other than the one NetSanctum is locked to."
            )


def sync_dependencies(args, catalog: dict, modules: list[str]) -> None:
    externals = parse_external_modules(split_external(args.external_modules or "")[1])
    fetched = fetched_ids(args.fetched)
    external_modules = sorted([*(module_id for module_id, _spec in externals), *fetched])
    if len(external_modules) != len(set(external_modules)):
        raise SystemExit("An external module is named twice")
    overlap = set(external_modules) & set(catalog["modules"])
    if overlap:
        raise SystemExit("External module IDs conflict with bundled modules: " + ", ".join(sorted(overlap)))
    command = [
        "uv",
        "sync",
        "--locked",
        "--no-dev",
        "--no-install-project",
    ]
    for extra in dependency_extras(catalog, modules):
        command.extend(("--extra", extra))

    environment = os.environ.copy()
    environment["UV_PROJECT_ENVIRONMENT"] = str(args.environment)
    subprocess.run(command, cwd=args.project, env=environment, check=True)
    requirements = [spec for _module_id, spec in externals]
    if fetched and (args.fetched / "requirements.txt").read_text().strip():
        requirements += ["--requirement", str(args.fetched / "requirements.txt")]
    if requirements:
        install_external(Path(args.environment), requirements, environment)
    args.marker.parent.mkdir(parents=True, exist_ok=True)
    args.marker.write_text(",".join([*modules, *external_modules]) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=("catalog", "check", "modules", "extras", "system", "sync", "fetch", "verify"),
    )
    parser.add_argument("--catalog", type=Path, default=Path("module-build.json"))
    parser.add_argument("--modules", default="default")
    parser.add_argument("--external-modules", default="")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--environment", type=Path, default=Path("/opt/venv"))
    parser.add_argument(
        "--marker",
        type=Path,
        default=Path("/opt/netsanctum/installed-modules"),
    )
    parser.add_argument("--target", type=Path, help="where fetch puts module repositories")
    parser.add_argument("--fetched", type=Path, help="a directory written by fetch")
    args = parser.parse_args()

    if args.command == "fetch":
        fetch_modules(args.external_modules, args.target)
        return
    if args.command == "verify":
        verify(args.project)
        return

    if args.command in {"catalog", "check"}:
        generated = generate_catalog(args.project)
        if args.command == "catalog":
            write_catalog(args.catalog, generated)
        elif not args.catalog.is_file() or load_catalog(args.catalog) != generated:
            raise SystemExit(f"{args.catalog} is stale; run scripts/module_build.py catalog")
        return

    catalog = load_catalog(args.catalog)
    external = frozenset(fetched_ids(args.fetched))
    modules = resolve_modules(catalog, args.modules, external)
    if args.command == "modules":
        print(",".join(modules))
    elif args.command == "extras":
        print(",".join(dependency_extras(catalog, modules)))
    elif args.command == "system":
        extra = (args.fetched / "system").read_text().split() if args.fetched else []
        print(" ".join(sorted({*system_packages(catalog, modules), *extra})))
    else:
        sync_dependencies(args, catalog, modules)


if __name__ == "__main__":
    main()
