"""Keep pricing independent of infrastructure and binary floating-point arithmetic."""
import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest


IO_MODULES = {"httpx", "requests", "socket", "sqlalchemy", "sqlite3", "pymysql", "subprocess"}
DOMAIN = Path(__file__).resolve().parents[1] / "backend" / "app" / "domain"


@pytest.mark.parametrize("path", sorted(DOMAIN.rglob("*.py")), ids=lambda path: str(path.relative_to(DOMAIN)))
def test_domain_boundaries(path):
    relative_package = path.parent.relative_to(DOMAIN).parts
    package = ".".join(("app", "domain", *relative_package))
    for node in ast.walk(ast.parse(path.read_bytes())):
        location = f"{path.name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            imports = [f"{module}.{alias.name}" for alias in node.names]
        else:
            imports = []
        for name in imports:
            assert name.partition(".")[0] not in IO_MODULES, (location, name)
            assert not name.startswith("urllib.request"), (location, name)
            assert not name.startswith("app.") or name.startswith("app.domain."), (location, name)

        if isinstance(node, ast.Constant):
            assert not isinstance(node.value, float), location
        if isinstance(node, ast.Call):
            direct = isinstance(node.func, ast.Name) and node.func.id == "float"
            qualified = (isinstance(node.func, ast.Attribute) and node.func.attr == "float"
                         and isinstance(node.func.value, ast.Name) and node.func.value.id == "builtins")
            assert not (direct or qualified), location

