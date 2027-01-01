"""Makes the app and the tools importable, so that the tests run from the repository's folder."""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "megatherm"), str(ROOT / "tools"), str(ROOT / "tests")]
