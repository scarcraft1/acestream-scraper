"""Periodic task for the saved searches that refresh themselves.

Their own job, every 30 minutes by default (setting ``saved_search_interval``).
The targets are reserved by TaskService before the run (see
``register_maintenance_targets`` in main.py), so a search a person started by
hand is not run a second time.
"""
import logging

from app.services import notification_service
from app.services.saved_search_service import run_reserved_batch


def run_saved_searches_task(saved_search_targets=None):
    from app.services.task_service import task_service
    logger = logging.getLogger("saved_searches_task")
    try:
        result = run_reserved_batch(saved_search_targets or [], task_service.shutdown_event)
        # No webhook notice on success: at this cadence it would be noise.
        logger.info("Saved searches task completed result=%s", result)
        return result
    except Exception as exc:
        logger.exception("Saved searches task failed error=%s", exc)
        notification_service.task_failed('saved_searches', exc)
        raise
