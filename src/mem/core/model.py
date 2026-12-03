"""Pure data structures and deterministic hashing for memory-framework v4 (zero I/O)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Literal

Authority = Literal["policy", "reference", "playbook"]
BindingKind = Literal["pin", "preload", "on-demand", "omit"]
SharingKind = Literal["shared", "local"]

AUTHORITIES: tuple[Authority, ...] = ("policy", "reference", "playbook")
AUTHORITY_RANK: dict[str, int] = {"policy": 0, "reference": 1, "playbook": 2}
BINDING_KINDS: tuple[BindingKind, ...] = ("pin", "preload", "on-demand", "omit")
BUILTIN_PROFILES: frozenset[str] = frozenset({"all-lazy", "all-eager", "none"})
WRITE_CONFIRMATION_MODES: frozenset[str] = frozenset({"confirm", "confirm-structural", "auto"})

STORE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SCOPE_SEG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def short_key_for_uri(uri: str) -> str:
    """Stable 12-hex lookup key derived strictly from immutable URI."""
    return sha256_text(uri)[:12]


def entry_content_digest(
    *,
    title: str,
    authority: str,
    when: str,
    cites: tuple[str, ...],
    body: str,
) -> str:
    """Strict Option-A full content digest covering metadata + full prose body."""
    payload = {
        "title": title,
        "authority": authority,
        "when": when,
        "cites": list(cites),
        "body": body,
    }
    return sha256_text(canonical_json(payload))


def profile_content_digest(
    *,
    profile_id: str,
    title: str,
    description: str,
    scopes: tuple[str, ...],
    positive_examples: tuple[str, ...] = (),
    negative_examples: tuple[str, ...] = (),
) -> str:
    payload = {
        "id": profile_id,
        "title": title,
        "description": description,
        "scopes": list(scopes),
        "positive_examples": list(positive_examples),
        "negative_examples": list(negative_examples),
    }
    return sha256_text(canonical_json(payload))


@dataclass(frozen=True)
class ImportSpec:
    store: str
    source: str
    scopes: tuple[str, ...] = ("**",)
    commit: str | None = None
    allow_local: bool = False


@dataclass(frozen=True)
class StoreConfig:
    schema: int
    store: str
    write_confirmation: str = "confirm-structural"
    imports: tuple[ImportSpec, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class Entry:
    uri: str
    store: str
    scope: str
    slug: str
    sharing: SharingKind
    authority: Authority
    title: str
    when: str
    body: str
    rel_path: str
    cites: tuple[str, ...] = ()
    legacy_id: str | None = None
    promoted_from: str | None = None

    @property
    def short_key(self) -> str:
        return short_key_for_uri(self.uri)

    @property
    def legacy_short_key(self) -> str | None:
        return short_key_for_uri(self.legacy_id) if self.legacy_id else None

    @property
    def content_digest(self) -> str:
        return entry_content_digest(
            title=self.title,
            authority=self.authority,
            when=self.when,
            cites=self.cites,
            body=self.body,
        )

    @property
    def body_sha256(self) -> str:
        return sha256_text(self.body)

    def to_export_dict(self) -> dict[str, object]:
        return {
            "uri": self.uri,
            "short_key": self.short_key,
            "legacy_id": self.legacy_id,
            "legacy_short_key": self.legacy_short_key,
            "store": self.store,
            "scope": self.scope,
            "slug": self.slug,
            "sharing": self.sharing,
            "authority": self.authority,
            "title": self.title,
            "when": self.when,
            "cites": list(self.cites),
            "rel_path": self.rel_path,
            "content_digest": self.content_digest,
            "body_sha256": self.body_sha256,
            "promoted_from": self.promoted_from,
            "body": self.body,
        }


@dataclass(frozen=True)
class Profile:
    id: str
    store: str
    title: str
    description: str = ""
    scopes: tuple[str, ...] = ("**",)
    positive_examples: tuple[str, ...] = ()
    negative_examples: tuple[str, ...] = ()
    built_in: bool = False

    @property
    def digest(self) -> str:
        return profile_content_digest(
            profile_id=self.id,
            title=self.title,
            description=self.description,
            scopes=self.scopes,
            positive_examples=self.positive_examples,
            negative_examples=self.negative_examples,
        )


@dataclass(frozen=True)
class BindingRecord:
    uri: str
    binding: BindingKind
    digest: str


@dataclass(frozen=True)
class ProfileBindings:
    profile: str
    profile_digest: str
    sharing: SharingKind
    entries: dict[str, BindingRecord] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedEntry:
    entry: Entry
    binding: BindingKind
    stale: bool = False
    stale_reason: str | None = None


@dataclass(frozen=True)
class ResolvedView:
    store: str
    profile: Profile
    entries: tuple[ResolvedEntry, ...]
    stale_entries: tuple[ResolvedEntry, ...] = ()
    effective_scope_filter: tuple[str, ...] | None = None

    @property
    def pinned(self) -> tuple[ResolvedEntry, ...]:
        return tuple(e for e in self.entries if e.binding == "pin")

    @property
    def preloaded(self) -> tuple[ResolvedEntry, ...]:
        return tuple(e for e in self.entries if e.binding == "preload")

    @property
    def on_demand(self) -> tuple[ResolvedEntry, ...]:
        return tuple(e for e in self.entries if e.binding == "on-demand")

    @property
    def omitted(self) -> tuple[ResolvedEntry, ...]:
        return tuple(e for e in self.entries if e.binding == "omit")
