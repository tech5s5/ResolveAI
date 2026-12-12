from __future__ import annotations

import logging
import re
from logging.config import dictConfig

_SECRET_PATTERN = re.compile(
    r"(?i)(authorization|bearer|api_key|apikey|password|secret|token)\s*[:=]\s*(['\"]?)([^\s,'\"]+)\2"
)


class SecretScrubbingFilter(logging.Filter):
    """Redacts sensitive credentials from log records before emission."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _SECRET_PATTERN.sub(r"\1=[REDACTED]", record.msg)
        if record.args:
            scrubbed = []
            for arg in record.args if isinstance(record.args, tuple) else (record.args,):
                if isinstance(arg, str):
                    scrubbed.append(_SECRET_PATTERN.sub(r"\1=[REDACTED]", arg))
                else:
                    scrubbed.append(arg)
            record.args = tuple(scrubbed) if isinstance(record.args, tuple) else scrubbed[0]
        return True


def configure_logging(level: str = "INFO") -> None:
    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "scrub_secrets": {
                    "()": "resolveai.logging_config.SecretScrubbingFilter",
                }
            },
            "formatters": {
                "standard": {
                    "format": "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                }
            },
            "handlers": {
                "default": {
                    "class": "logging.StreamHandler",
                    "formatter": "standard",
                    "filters": ["scrub_secrets"],
                    "level": level,
                }
            },
            "root": {"handlers": ["default"], "level": level},
        }
    )
    logging.getLogger("chromadb").setLevel(logging.WARNING)
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)
