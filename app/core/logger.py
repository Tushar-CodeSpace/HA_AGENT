import logging

from rich.console import Console
from rich.logging import RichHandler


console = Console()


def get_logger(name: str = "HA-AGENT") -> logging.Logger:
    """Configure Rich logging with timestamps on every line and return a logger."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            RichHandler(
                console=console,
                rich_tracebacks=True,
                show_time=True,
                omit_repeated_times=False,
                show_level=True,
                show_path=False,
            )
        ],
        force=True,
    )
    return logging.getLogger(name)


log = get_logger()
