"""Moved to the shared core (`_core`) (suitecore). This alias keeps every existing import and monkeypatch target working."""
import sys
from importlib import import_module

sys.modules[__name__] = import_module("momentum._core.timeutil.quiet")
