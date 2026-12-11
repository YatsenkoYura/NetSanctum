#!/usr/bin/env python3
"""Check module isolation and measure coupling between modules.

    uv run python scripts/module_graph.py          # report; exit code 1 on a violation
    uv run python scripts/module_graph.py --json

Two graphs. The import graph is what isolation forbids: a product module may
import the core, the contracts, the system modules and itself, and the core may
not import a product module at all. The integration graph is what modules are
meant to use instead: an edge ``a -> b`` says ``a`` declares that it consumes
something ``b`` provides.

A dependency needs no import, so the report also lists hidden references: an
address another module serves, or a table another module owns, spelled in code, a
template or a script.
"""

import argparse
import ast
import json
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

CORE = "core"
# A dotted path spelled as a string is an import too: `import_module`, a handler
# named in a manifest, or the target of `unittest.mock.patch`.
MODULE_PATH_PATTERN = re.compile(r"app\.modules(?:\.[A-Za-z_]\w*)+(?::\w+)?")


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    line: int
    source: str
    target: str
    reference: str


def system_module_ids() -> frozenset[str]:
    from app.core.modules import REQUIRED_MODULE_IDS

    return REQUIRED_MODULE_IDS


def module_packages(root: Path = PROJECT_ROOT) -> dict[str, Path]:
    """Every module directory on disk, so a new module cannot be left out."""
    modules_root = root / "app/modules"
    packages = {}
    for parent in (modules_root, modules_root / "system"):
        for manifest in sorted(parent.glob("*/module.py")):
            packages[manifest.parent.name] = manifest.parent
    return packages


def module_owner(dotted: str) -> str | None:
    """The module id a dotted path points into, or None when it points at none."""
    parts = dotted.partition(":")[0].split(".")
    if parts[:2] != ["app", "modules"]:
        return None
    rest = parts[2:]
    if rest[:1] == ["system"]:
        rest = rest[1:]
    return rest[0] if rest else None


def module_references(source: str, package: str) -> Iterator[tuple[int, str]]:
    """Dotted paths a file imports or names, as ``(line, path)``.

    ``package`` is the dotted package the file lives in; relative imports are
    resolved against it. A path assembled at run time cannot be seen.
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = package.split(".")
                anchor = parents[: len(parents) - node.level + 1]
                base = ".".join([*anchor, base] if base else anchor)
            for alias in node.names:
                yield node.lineno, f"{base}.{alias.name}"
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and MODULE_PATH_PATTERN.fullmatch(node.value)
        ):
            yield node.lineno, node.value


def _violations_in(path: Path, root: Path, source: str, allowed: frozenset[str]) -> Iterator[Violation]:
    relative = path.relative_to(root)
    package = ".".join(relative.parent.parts)
    for line, reference in module_references(path.read_text(), package):
        target = module_owner(reference)
        if target is not None and target not in allowed:
            yield Violation(str(relative), line, source, target, reference)


def isolation_violations(root: Path = PROJECT_ROOT) -> list[Violation]:
    """Imports that cross a module boundary, in code and in the modules' own tests."""
    system = system_module_ids()
    packages = module_packages(root)
    # Only names that are modules count: `app.modules.helpers` would be a plain file.
    known = frozenset(packages)
    found: list[Violation] = []
    for module_id, package_path in packages.items():
        allowed = system | {module_id}
        for path in sorted(package_path.rglob("*.py")):
            found.extend(_violations_in(path, root, module_id, allowed))
    for path in [*sorted((root / "app/core").rglob("*.py")), *sorted((root / "app/contracts").rglob("*.py"))]:
        found.extend(_violations_in(path, root, CORE, system))
    found.extend(_violations_in(root / "app/main.py", root, CORE, system))
    return [item for item in found if item.target in known]


# A script in `static/` written for one module; any other file there is the core's.
STATIC_OWNERS = {"search-palette.js": "search", "netsanctum-calendar.js": "planner"}
# References that stay, each with the reason.
EXPLAINED_REFERENCES = {
    ("app/modules/alllib/ranobehub.py", "/api/search"): "an address on somebody else's server",
    ("app/modules/video_archiver/router.py", "/api/computercraft"): (
        "redirects ComputerCraft clients installed before that module existed"
    ),
}
SQL_TABLE_PATTERN = re.compile(
    r"\b(?:from|join|into|update|table)\s+[\"'`]?([a-z_][a-z0-9_]*)", re.IGNORECASE
)
SQL_PATTERN = re.compile(r"\s*(?:select|insert|update|delete|alter|drop|truncate|with)\b", re.IGNORECASE)
COLUMN_PATTERN = re.compile(r"([a-z_][a-z0-9_]*)\.[a-z_][a-z0-9_]*")


def address_owners(registry) -> dict[str, str]:
    """The leading part of every product module's addresses, to that module."""
    system = system_module_ids()
    owners: dict[str, set[str]] = {}
    for module_id, router in registry.load_routers():
        for route in router.routes:
            parts = route.path.split("{")[0].strip("/").split("/")
            prefix = "/".join(parts[:2] if parts[0] == "api" else parts[:1])
            if prefix and prefix != "api":
                owners.setdefault(f"/{prefix}", set()).add(module_id)
    # An address several modules serve names none of them.
    return {
        prefix: module_id
        for prefix, module_ids in owners.items()
        if len(module_ids) == 1 and (module_id := next(iter(module_ids))) not in system
    }


def table_owners(registry) -> dict[str, str]:
    system = system_module_ids()
    return {
        table: record.id
        for record in registry.installed_records()
        if record.spec and record.spec.migrations and record.id not in system
        for table in record.spec.migrations.tables
    }


def _address_references(source: str, prefixes: Iterable[str]) -> Iterator[tuple[int, str]]:
    alternatives = "|".join(re.escape(prefix) for prefix in sorted(prefixes, key=len, reverse=True))
    if not alternatives:
        return
    # Only what opens a string literal, or follows an origin joined in front of it.
    pattern = re.compile(rf"""["'`}}](?P<prefix>{alternatives})(?=["'`/?#$*])""")
    for number, line in enumerate(source.splitlines(), start=1):
        for match in pattern.finditer(line):
            yield number, match["prefix"]


def _table_references(source: str, tables: Iterable[str]) -> Iterator[tuple[int, str]]:
    """Tables named in SQL text, or as `table.column` the way a foreign key is."""
    known = set(tables)
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        names = SQL_TABLE_PATTERN.findall(node.value) if SQL_PATTERN.match(node.value) else []
        if column := COLUMN_PATTERN.fullmatch(node.value):
            names.append(column[1])
        for name in names:
            if name in known:
                yield node.lineno, name


def _source_files(root: Path) -> Iterator[tuple[str, Path]]:
    """Product files with the module that owns each; tests and migrations left out."""
    trees = [(module_id, path) for module_id, path in module_packages(root).items()]
    trees += [(CORE, root / "app/core"), (CORE, root / "app/contracts")]
    for owner, tree in trees:
        for path in sorted(tree.rglob("*")):
            skipped = {"tests", "migrations", "__pycache__"} & set(path.relative_to(tree).parts)
            if path.suffix in {".py", ".html", ".js"} and not skipped:
                yield owner, path
    yield CORE, root / "app/main.py"
    for path in sorted((root / "static").glob("*.js")):
        yield STATIC_OWNERS.get(path.name, CORE), path


def hidden_references(
    addresses: dict[str, str], tables: dict[str, str], root: Path = PROJECT_ROOT
) -> list[Violation]:
    """Another module's addresses and tables spelled out where no import shows it."""
    found = []
    for source, path in _source_files(root):
        if not path.is_file():
            continue
        relative = str(path.relative_to(root))
        text = path.read_text()
        references = [(line, name, addresses[name]) for line, name in _address_references(text, addresses)]
        if path.suffix == ".py":
            references += [(line, name, tables[name]) for line, name in _table_references(text, tables)]
        found += [
            Violation(relative, line, source, target, name)
            for line, name, target in references
            if target != source and (relative, name) not in EXPLAINED_REFERENCES
        ]
    return found


def integration_edges(registry=None) -> list[tuple[str, str, str]]:
    """Declared dependencies as ``(consumer, provider, contract)``."""
    from app.core.modules import ModuleRegistry

    registry = registry or ModuleRegistry.discover()
    specs = [record.spec for record in registry.installed_records() if record.spec]
    edges = set()
    for consumer in specs:
        for provider in specs:
            if consumer.id == provider.id:
                continue
            for integration in provider.integrations:
                if integration.id in consumer.uses_integrations:
                    edges.add((consumer.id, provider.id, integration.id))
                elif integration.contract and integration.contract in consumer.uses_integration_contracts:
                    edges.add((consumer.id, provider.id, integration.contract))
    return sorted(edges)


def coupling(module_ids: list[str], edges: list[tuple[str, str, str]]) -> dict[str, dict]:
    """Martin's metrics per module: Ca, Ce and instability I = Ce / (Ca + Ce)."""
    result = {}
    for module_id in module_ids:
        efferent = len({provider for consumer, provider, _ in edges if consumer == module_id})
        afferent = len({consumer for consumer, provider, _ in edges if provider == module_id})
        total = afferent + efferent
        result[module_id] = {
            "ca": afferent,
            "ce": efferent,
            "instability": round(efferent / total, 2) if total else None,
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    from app.core.modules import ModuleRegistry

    registry = ModuleRegistry.discover()
    module_ids = [record.id for record in registry.installed_records()]
    violations = isolation_violations()
    hidden = hidden_references(address_owners(registry), table_owners(registry))
    edges = integration_edges(registry)
    metrics = coupling(module_ids, edges)

    if args.json:
        print(
            json.dumps(
                {
                    "violations": [asdict(item) for item in violations],
                    "hidden": [asdict(item) for item in hidden],
                    "edges": edges,
                    "coupling": metrics,
                },
                indent=2,
            )
        )
        return 1 if violations or hidden else 0

    for title, items in (("Isolation violations", violations), ("Hidden references", hidden)):
        print(f"{title}: {len(items)}")
        for item in items:
            print(f"  {item.path}:{item.line}  {item.source} -> {item.target}  ({item.reference})")
    print(f"\nDeclared integrations: {len(edges)}")
    for consumer, provider, contract in edges:
        print(f"  {consumer} -> {provider}  ({contract})")
    print(f"\n{'module':<18}{'Ca':>4}{'Ce':>4}{'I':>7}")
    for module_id, row in metrics.items():
        instability = "-" if row["instability"] is None else f"{row['instability']:.2f}"
        print(f"{module_id:<18}{row['ca']:>4}{row['ce']:>4}{instability:>7}")
    return 1 if violations or hidden else 0


if __name__ == "__main__":
    sys.exit(main())
