"""Explicit CLI entry for embedded Python, whose ._pth omits the working directory."""
from pathlib import Path
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from localharness.proposal_recovery import main
    main()
