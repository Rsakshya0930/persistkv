"""Write-ahead log."""
from .wal import WAL, WALError

__all__ = ["WAL", "WALError"]
