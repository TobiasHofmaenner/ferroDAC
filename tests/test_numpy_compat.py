"""Guard: every ``np.X`` / ``numpy.X`` attribute used in ferrodac/ exists in the
installed numpy.

numpy 2.x removed long-deprecated aliases (``np.trapz``, ``np.product``, ``np.float_``…);
a use of one only fails when that line runs, which for a rarely-hit branch (a trend
cursor's Area mode) meant a silently dead feature. This AST scan catches the whole
class statically. Version-tolerant fallbacks must look the old name up with
``getattr(np, "name")`` so they are not flagged here."""
import ast
from pathlib import Path

import numpy

PKG = Path(__file__).resolve().parents[1] / "ferrodac"


def test_no_removed_numpy_attributes():
    missing = []
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in {"np", "numpy"}
                    and not hasattr(numpy, node.attr)):
                rel = path.relative_to(PKG.parent)
                missing.append(f"{rel}:{node.lineno}: {node.value.id}.{node.attr}")
    assert not missing, (f"numpy {numpy.__version__} has no such attribute:\n"
                         + "\n".join(missing))
