"""Release checks for first-party Python syntax and web boundary direction."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _first_party_sources() -> list[Path]:
    return sorted(
        [
            *ROOT.glob("*.py"),
            *(ROOT / "automower_ble").glob("*.py"),
            *(ROOT / "tests").glob("*.py"),
            *(ROOT / "docs").glob("*.py"),
        ]
    )


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def test_all_first_party_python_parses():
    for path in _first_party_sources():
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path))
        compile(source, str(path), "exec")


def test_web_boundaries_do_not_import_runtime_owners():
    forbidden = {"web_app", "planner", "store", "growth"}
    for filename in ("web_dto.py", "web_models.py", "web_services.py"):
        imports = _import_roots(ROOT / filename)
        assert imports.isdisjoint(forbidden), f"{filename} imports {imports & forbidden}"
