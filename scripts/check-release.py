"""Refuse a release whose tag, distribution and executable versions differ."""
import ast
import os
from pathlib import Path
import tomllib

root = Path(__file__).resolve().parents[1]
project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
module = ast.parse((root / "batlas.py").read_text(encoding="utf-8"))
version = next(ast.literal_eval(node.value) for node in module.body
               if isinstance(node, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets))
expected = "v" + project["version"]
if version != project["version"] or os.environ.get("GITHUB_REF_NAME") != expected:
    raise SystemExit("Release tag, pyproject.toml and batlas.py versions must match")
print("Release versions match: " + expected)
