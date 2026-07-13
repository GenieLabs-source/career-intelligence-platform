"""
Memory system for Job Genie Brain.

Three layers:
  semantic   — structured facts (target role, skills, salary, locations, preferences)
  episodic   — event log (resume uploaded, job saved, job applied, coach session)
  behavioral — inferred psychology (risk tolerance, work style, motivators)

Usage:
    from memory import semantic, episodic, behavioral
    # or direct imports:
    from memory.semantic import upsert_fact, get_facts
    from memory.episodic import write_event, get_recent_events
    from memory.behavioral import upsert_attribute, get_profile
"""

from . import semantic, episodic, behavioral

__all__ = ["semantic", "episodic", "behavioral"]
