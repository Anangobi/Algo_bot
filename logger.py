"""
Logging setup shared by every module.

The old version of this file built a NEW timestamped filename on every call:

    log_file = f"./logs/trading_bot_{datetime.now():%Y%m%d_%H%M%S}.log"

and `setup_logger(__name__)` runs at import time in six modules, so a single
process scattered several files into ./logs on every start. On an always-on VPS
that grows without bound until the disk fills. This module fixes that on three
levels:

  * STDOUT is the primary sink. `docker compose logs` then works, and the Docker
    daemon's json-file driver handles rotation and retention.
  * File logging is opt-in via LOG_TO_FILE, and when enabled it is ONE rotating
    file (RotatingFileHandler, size-capped with a backup count) shared by every
    logger - never one file per call.
  * ./logs is only created when file logging is actually enabled, so importing
    this module cannot crash on a read-only or non-writable container
    filesystem.

`config` is imported for the settings; `config` must never import this module
back, or the import becomes circular.
"""
import logging
import logging.handlers
import os
import sys
import threading

import config

# Handlers are process-wide singletons: every logger shares the same stdout
# stream and the same rotating file, so N modules produce N logger objects but
# only ever one open log file.
_LOCK = threading.RLock()
_console_handler = None
_file_handlers = {}
_file_logging_disabled_reason = None

_FORMATTER = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)


def _resolve_level(level=None):
    """
    Turn a level from any source into a numeric logging level.

    Accepts an int (logging.DEBUG), a name ("DEBUG", "warning") or None, in
    which case LOG_LEVEL from the environment is used. An unrecognised name
    falls back to INFO rather than raising - a typo in .env must not stop the
    bot from starting.
    """
    if level is None:
        level = getattr(config, 'LOG_LEVEL', 'INFO')

    if isinstance(level, int):
        return level

    resolved = logging.getLevelName(str(level).strip().upper())
    if isinstance(resolved, int):
        return resolved

    # getLevelName returns the string "Level BOGUS" for unknown names.
    print(
        f"[logger] Unknown LOG_LEVEL {level!r}; falling back to INFO.",
        file=sys.stderr,
    )
    return logging.INFO


def _get_console_handler():
    """The single stdout handler shared by every logger."""
    global _console_handler

    with _LOCK:
        if _console_handler is None:
            # stdout, not the StreamHandler default of stderr: these are
            # ordinary application logs, and container tooling treats stderr as
            # the error stream.
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(_FORMATTER)
            # Left at NOTSET on purpose. The handler is shared, so filtering
            # must happen on each logger, not here.
            _console_handler = handler
        return _console_handler


def _rotation_settings():
    """Size cap and backup count for the rotating file, clamped to sane values."""
    max_bytes = getattr(config, 'LOG_MAX_BYTES', 5 * 1024 * 1024)
    backup_count = getattr(config, 'LOG_BACKUP_COUNT', 3)

    # maxBytes <= 0 disables rotation entirely (unbounded growth), and
    # backupCount == 0 makes RotatingFileHandler roll over on every record
    # without ever deleting anything. Both defeat the point of this file.
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        max_bytes = 5 * 1024 * 1024
    if not isinstance(backup_count, int) or backup_count < 1:
        backup_count = 1

    return max_bytes, backup_count


def _get_file_handler(log_file):
    """
    The rotating file handler for `log_file`, created once and reused.

    Returns None (and warns once) if the directory or file cannot be created -
    losing file logs is acceptable, refusing to start is not.
    """
    global _file_logging_disabled_reason

    path = os.path.abspath(os.path.expanduser(str(log_file).strip()))

    with _LOCK:
        existing = _file_handlers.get(path)
        if existing is not None:
            return existing

        if _file_logging_disabled_reason is not None:
            return None

        max_bytes, backup_count = _rotation_settings()

        try:
            directory = os.path.dirname(path)
            if directory:
                # Only ever reached when file logging is switched on.
                os.makedirs(directory, exist_ok=True)

            handler = logging.handlers.RotatingFileHandler(
                path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding='utf-8',
                # delay=True: the file is opened on the first record, so a
                # process that never logs leaves no empty file behind.
                delay=True,
            )
        except OSError as exc:
            _file_logging_disabled_reason = str(exc)
            print(
                f"[logger] File logging disabled - cannot write {path}: {exc}. "
                "Continuing with stdout only.",
                file=sys.stderr,
            )
            return None

        handler.setFormatter(_FORMATTER)
        _file_handlers[path] = handler
        return handler


def _file_logging_target(log_file):
    """
    Decide where (or whether) to log to a file.

    An explicit `log_file=` argument is treated as an explicit request and wins.
    Otherwise the file sink exists only when LOG_TO_FILE is enabled.
    """
    if log_file:
        return str(log_file)

    if getattr(config, 'LOG_TO_FILE', False):
        return getattr(config, 'LOG_FILE', './logs/trading_bot.log')

    return None


def setup_logger(name=None, log_file=None, level=None):
    """
    Return a configured logger.

    Args:
        name: Logger name; callers pass __name__.
        log_file: Optional explicit path. Passing one enables file logging for
                  that path even when LOG_TO_FILE is false. Leave it as None to
                  follow LOG_TO_FILE / LOG_FILE.
        level: Optional level as an int or a name. None means "use LOG_LEVEL".

    Safe to call repeatedly for the same name: handlers are attached at most
    once, so log lines are never duplicated.
    """
    resolved_level = _resolve_level(level)

    logger = logging.getLogger(name)
    logger.setLevel(resolved_level)

    handlers = [_get_console_handler()]

    target = _file_logging_target(log_file)
    if target:
        file_handler = _get_file_handler(target)
        if file_handler is not None:
            handlers.append(file_handler)

    with _LOCK:
        for handler in handlers:
            # Identity check, so a second call adds nothing and a caller's own
            # handler is left alone.
            if handler not in logger.handlers:
                logger.addHandler(handler)

    return logger
