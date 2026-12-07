"""Compatibility shim re-exporting shared.database."""
import importlib
import sys
from pathlib import Path
from dotenv import load_dotenv

_HERE = Path(__file__).resolve().parent
load_dotenv(_HERE / ".env")

for _p in (str(_HERE), str(_HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

sys.modules[__name__] = importlib.import_module("shared.database")
