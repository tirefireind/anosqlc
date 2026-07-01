"""Golden test: the emitted source for a fixture is byte-for-byte stable.

Regenerate after an intentional codegen change with::

    bazel run //projects/anosqlc/compiler:anosqlc -- \\
        --module-doc "Generated review-coordinator driver (test golden)." \\
        --out projects/anosqlc/compiler/test/golden/reviews_dataclass.py \\
        projects/anosqlc/compiler/test/fixtures/reviews.sql
"""

from __future__ import annotations

from pathlib import Path

from anosqlc.codegen import Options
from anosqlc.compile import compile_texts

HERE = Path(__file__).parent
FIXTURE = (HERE / "fixtures" / "reviews.sql").read_text()
GOLDEN = (HERE / "golden" / "reviews_dataclass.py").read_text()


def test_dataclass_golden_is_stable():
    out = compile_texts(
        [FIXTURE],
        Options(
            backend="dataclass",
            source="reviews.sql",
            module_doc="Generated review-coordinator driver (test golden).",
        ),
    )
    assert out == GOLDEN, "codegen output drifted from golden; regenerate per the module docstring"
