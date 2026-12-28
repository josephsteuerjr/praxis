"""Locate the desktop code and factory resources, never a user's data folder."""
import os
from pathlib import Path


def app_root() -> Path:
    # A selfdev candidate lives apart from its installation; the gate supplies
    # the app it will actually run with. An explicit but broken path must fail
    # its checks, not be silently replaced by another installation.
    if app := os.getenv('HELENE_TEST_APP'):
        return Path(app)
    if source := os.getenv('HELENE_TEST_SOURCE_ROOT'):
        return Path(source) / 'desk'
    core = Path(__file__).resolve().parent
    if core.name == 'core' and core.parent.name == 'helene':
        return core.parent.parent / 'desk'
    return core.parent / 'app'
