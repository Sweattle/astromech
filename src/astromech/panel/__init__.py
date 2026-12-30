"""The panel: run runbooks from the browser (`astromech ui`).

- `driver.py`  starts, watches and approves a run, by running `astromech` itself
- `limits.py`  asks Claude Code and Codex how much of your limits is used
- `times.py`   works out how long it took, from the audit trail
- `sets.py`, `groups.py`  only pass on `astromech.sets` and `astromech.groups`,
  which the command line uses too
- `images.py`  keeps the variable groups' images
- `board.py`   holds what is loaded: one runbook, or a set
- `picture.py` takes a picture of the web page a run left
- `server.py`  serves the page and takes its button presses, on this computer only
- `browsers.py` keeps the remembered browsers, and signs them in
- `icon.py`    starts the panel from a desktop icon with no terminal, and stops it
- `page.*`     the page itself
"""

from .board import Board
from .driver import Driver, Field, Refused
from .server import PanelServer, serve
from .sets import Book, SetError

__all__ = ["Board", "Book", "Driver", "Field", "PanelServer", "Refused", "SetError", "serve"]
