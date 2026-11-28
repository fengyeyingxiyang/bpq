from __future__ import annotations

import logging

from app.runtime_logging import RUNTIME_LOG_NAME, create_runtime_handler


def test_runtime_log_rotates_and_keeps_only_two_generations(tmp_path):
    handler = create_runtime_handler(tmp_path, max_bytes=180, backup_count=2)
    logger = logging.getLogger("bpq.tests.runtime-rotation")
    original_handlers = list(logger.handlers)
    original_level = logger.level
    original_propagate = logger.propagate
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        for index in range(30):
            logger.info("test log line %02d %s", index, "X" * 42)
    finally:
        handler.flush()
        handler.close()
        logger.handlers = original_handlers
        logger.setLevel(original_level)
        logger.propagate = original_propagate

    names = (RUNTIME_LOG_NAME, RUNTIME_LOG_NAME + ".1", RUNTIME_LOG_NAME + ".2")
    assert all((tmp_path / name).is_file() for name in names)
    assert not (tmp_path / (RUNTIME_LOG_NAME + ".3")).exists()
    assert all((tmp_path / name).stat().st_size <= 180 for name in names)
