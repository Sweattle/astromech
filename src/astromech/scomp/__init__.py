"""Scomp Trace: watch a run's live log in the browser (`astromech scomp`).

Named after the scomp link R2-D2 plugs in to read a computer. It only reads:
nothing here can change a run or its log.

- `reader.py`  picks the log file apart
- `server.py`  serves the page and the new lines, on this computer only
- `page.*`     the page itself
"""

from .reader import LogLine, News, find_log, read_news
from .server import ScompServer, watch

__all__ = ["LogLine", "News", "ScompServer", "find_log", "read_news", "watch"]
