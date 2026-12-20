"""Declared offline entry point for the scoped epoch hot-tape regression suite.

The implementation and its detailed fixtures live in ``test_frame_hot_scope_0112``;
this module keeps the task's stable verification command without duplicating tests.
"""

from test_frame_hot_scope_0112 import HotScope, RealLifeHotScope

__all__ = ["HotScope", "RealLifeHotScope"]
