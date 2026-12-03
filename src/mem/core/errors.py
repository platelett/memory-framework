"""Core domain exceptions for memory-framework v4 (pure, zero I/O)."""

from __future__ import annotations


class MemError(Exception):
    """Base error for all memory-framework v4 failures."""

    exit_code: int = 1


class SchemaError(MemError):
    """Invalid TOML manifest, frontmatter, profile, or binding schema."""

    exit_code = 2


class ValidationError(MemError):
    """Store validation failure (broken cites, symlink escape, short-key collision, stale bindings)."""

    exit_code = 2


class GraphError(MemError):
    """Import graph cycle, missing import, or unauthorized cross-store reference."""

    exit_code = 2


class FrozenPolicyError(MemError):
    """Action prohibited under a grader-owned --frozen-manifest boundary."""

    exit_code = 3


class LookupError(MemError):
    """Entry or profile lookup miss or ambiguity."""

    exit_code = 2


class PublishError(MemError):
    """Failed snapshot publication, stale binding violation, or concurrency error."""

    exit_code = 4


class MigrationError(MemError):
    """Deterministic v3 -> v4 migration failure or safety violation."""

    exit_code = 5
