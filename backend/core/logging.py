import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from backend.security.guardrails import SecretRedactingLogFilter


_HANDLER_MARKER = "_marda_owned_handler"


def configure_logging(log_dir: Path, level: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    for handler in list(root_logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            root_logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(
            log_dir / "marda.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        ),
    ]
    redactor = SecretRedactingLogFilter()
    for handler in handlers:
        setattr(handler, _HANDLER_MARKER, True)
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        root_logger.addHandler(handler)

    # Prevent third-party HTTP clients from logging full URLs (e.g., Telegram Bot API tokens).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
