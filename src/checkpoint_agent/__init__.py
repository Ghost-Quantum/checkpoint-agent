"""Checkpoint Agent — safe execution for AI agents on virtax points."""
from .core import CheckpointAgent, Session, TaskResult, Verdict
from .backends import LocalBackend, VirtaxBackend

__all__ = ["CheckpointAgent", "Session", "TaskResult", "Verdict",
           "LocalBackend", "VirtaxBackend"]
__version__ = "0.1.0"
