"""Moved to the shared core (`_core`) (suitecore). This alias keeps every existing import and monkeypatch target working."""
import sys
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the names behind the alias, for type checkers only
    from momentum._core.timeutil.zones import InvalidZoneError as InvalidZoneError
    from momentum._core.timeutil.zones import current_zone as current_zone
    from momentum._core.timeutil.zones import effective_zone as effective_zone
    from momentum._core.timeutil.zones import local_to_utc as local_to_utc
    from momentum._core.timeutil.zones import utc_to_local as utc_to_local
    from momentum._core.timeutil.zones import validate_zone as validate_zone

sys.modules[__name__] = import_module("momentum._core.timeutil.zones")
