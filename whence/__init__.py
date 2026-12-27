"""Whence: a Python debugger that answers "why?" by dynamic slicing (standard library only)."""
from .engine import explain, trace, why, why_not

__all__ = ["explain", "trace", "why", "why_not"]
