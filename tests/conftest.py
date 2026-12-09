from pathlib import Path
import sys

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path[:0] = [str(SRC / "engine"), str(SRC / "extract"), str(SRC)]
