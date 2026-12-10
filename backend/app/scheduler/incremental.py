"""Transitional scheduler re-export for incremental target processing.

Canonical implementation resides in ``app.services.incremental``. Remaining
APScheduler jobs (``segment_job``, ``merchant_health_job``) continue importing
``process_incremental_target`` from here until AF.5.
"""

from app.services.incremental import GeneratorCallback, process_incremental_target

__all__ = ["GeneratorCallback", "process_incremental_target"]
