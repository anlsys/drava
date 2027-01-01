"""Run all drava_common test modules with one command (no pytest required).

    python examples/common/tests/run_tests.py

Exits non-zero if any test fails. Each module also runs standalone
(`python examples/common/tests/test_config.py`) and under pytest if installed.
"""
import runpy
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_MODULES = [
    "test_config.py",
    "test_schema.py",
    "test_lint.py",
    "test_sink_oracle.py",
    "test_bench.py",
    "test_ledger.py",
    "test_tune.py",
    "test_nodes.py",
    "test_publisher.py",
    "test_cli.py",
    "test_examples_import.py",
    "test_reconstruction_accuracy.py",
]


def main() -> int:
    failures = 0
    for mod in _MODULES:
        print(f"\n===== {mod} =====")
        # Some tests stub numpy/nats/drava in sys.modules; don't let that leak.
        saved_modules = dict(sys.modules)
        saved_path = list(sys.path)
        try:
            runpy.run_path(str(_HERE / mod), run_name="__main__")
        except SystemExit as exc:
            if exc.code:
                failures += 1
        finally:
            for name, m in list(sys.modules.items()):
                if name in saved_modules:
                    if saved_modules[name] is not m:
                        sys.modules[name] = saved_modules[name]
                elif getattr(m, "__spec__", None) is None and not getattr(m, "__file__", None):
                    del sys.modules[name]
            sys.path[:] = saved_path
    print(f"\n{'ALL PASSED' if not failures else f'{failures} module(s) FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
