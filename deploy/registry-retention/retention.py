"""Private AKernel publication and usage service for disposable images."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import logging
import math
import re
import sqlite3
import ssl
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from capacity import SCHEMA as CAPACITY_SCHEMA
from capacity import CapacityController, CapacityPolicy, CapacityUnavailable, maintenance_lock
from registry import ABANDONED_BATCH_SIZE, DIGEST, Registry, request, trusted_url

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_owner (
    id INTEGER PRIMARY KEY CHECK(id=1), tenant TEXT NOT NULL, adx_origin TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slots (
    name TEXT PRIMARY KEY, origin TEXT NOT NULL, profile TEXT NOT NULL,
    state TEXT NOT NULL, repository_prefix TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publications (
    id TEXT PRIMARY KEY, slot TEXT NOT NULL REFERENCES slots(name),
    ttl INTEGER NOT NULL, state TEXT NOT NULL, tag TEXT UNIQUE,
    reference TEXT UNIQUE, expires_at INTEGER, worklist TEXT, retry_at INTEGER NOT NULL DEFAULT 0,
    pressure_evictable INTEGER NOT NULL DEFAULT 0, last_used_at INTEGER,
    planned_at INTEGER, prepare_until INTEGER, terminal_at INTEGER
);
CREATE TABLE IF NOT EXISTS dind_builds (
    publication TEXT PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
    cache_key TEXT UNIQUE, writer TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dind_uses (
    publication TEXT NOT NULL REFERENCES dind_builds(publication) ON DELETE CASCADE,
    session TEXT NOT NULL, PRIMARY KEY(publication, session)
);
CREATE INDEX IF NOT EXISTS dind_session ON dind_uses(session);
CREATE TABLE IF NOT EXISTS holds (
    id TEXT PRIMARY KEY, publication TEXT NOT NULL REFERENCES publications(id),
    instance TEXT NOT NULL, bound INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0, finished_at INTEGER, assignment_generation INTEGER, creation_generation INTEGER, stop_request TEXT,
    retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS snapshot_sources (
    publication TEXT NOT NULL REFERENCES publications(id),
    instance TEXT NOT NULL, generation TEXT NOT NULL, assignment_generation INTEGER,
    retry_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (publication, instance)
);
CREATE INDEX IF NOT EXISTS publication_expiry ON publications(state, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS publication_repository
    ON publications(substr(tag, 1, instr(tag, ':build-') - 1)) WHERE tag IS NOT NULL;
CREATE INDEX IF NOT EXISTS holds_publication ON holds(publication);
CREATE INDEX IF NOT EXISTS snapshot_sources_retry ON snapshot_sources(retry_at);
"""


class Conflict(ValueError):
    pass


class PublicationNotFound(ValueError):
    pass


class Retention:
    def __init__(self, config: dict, database: Path):
        self.database = database
        self.registries = {name: Registry(cfg) for name, cfg in config["registries"].items()}
        origins = {registry.authority for registry in self.registries.values()}
        profiles = {registry.profile for registry in self.registries.values()}
        if len(self.registries) != 2 or len(origins) != 2 or len(profiles) != 2:
            raise ValueError("Configure two distinct Registry slots and writer identities")
        initial = config["initial_slot"]
        if initial not in self.registries:
            raise ValueError("Unknown initial Registry slot")
        self.tenant = config.get("tenant", "default")
        if not isinstance(self.tenant, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", self.tenant):
            raise ValueError("Invalid managed image tenant")
        self.default_ttl = config.get("default_ttl_seconds", 86400)
        self.max_ttl = config.get("max_ttl_seconds", 604800)
        if (
            type(self.default_ttl) is not int
            or type(self.max_ttl) is not int
            or not 1 <= self.default_ttl <= self.max_ttl
        ):
            raise ValueError("Invalid default or maximum retention TTL")
        self.dind_ttl = config.get("dind_cache_ttl_seconds", min(86400, self.max_ttl))
        if type(self.dind_ttl) is not int or not 1 <= self.dind_ttl <= self.max_ttl:
            raise ValueError("Invalid DinD cache TTL")
        self.terminal_receipt_seconds = config.get("terminal_receipt_seconds", 604800)
        if type(self.terminal_receipt_seconds) is not int or not 1 <= self.terminal_receipt_seconds < 2**63:
            raise ValueError("terminal_receipt_seconds must be a positive integer")
        self.api_token_file = config.get("api_token_file")
        self.runner_token_file = config.get("runner_token_file")
        if not self.runner_token_file and not self.api_token_file:
            raise ValueError("Configure a tenant API token or a private runner token")
        for token_file in (self.api_token_file, self.runner_token_file):
            if token_file:
                self.read_token(token_file)
        self.adx_origin = trusted_url(config["adx_origin"], origin=True)
        observer = urlsplit(self.adx_origin)
        if observer.scheme != "https" and observer.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError("ADX instance observation requires HTTPS")
        self.adx_token_file = config["adx_token_file"]
        self.auto_delete = config.get("auto_delete", True)
        if type(self.auto_delete) is not bool:
            raise ValueError("auto_delete must be true or false")
        self.capacity = None
        if config.get("capacity") is not None:
            self.capacity = CapacityPolicy(**config["capacity"])
            self.capacity.validate(set(self.registries))
        with self.database_session() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + CAPACITY_SCHEMA)
        with self.database_session(write=True) as db:
            owner = db.execute("SELECT tenant, adx_origin FROM ledger_owner WHERE id=1").fetchone()
            if owner is None:
                prefix = self.tenant + "-"
                unexpected = db.execute(
                    """SELECT 1 FROM (SELECT instance FROM holds UNION ALL SELECT instance FROM snapshot_sources)
                    WHERE substr(instance,1,?) != ? LIMIT 1""", (len(prefix), prefix),
                ).fetchone()
                if unexpected:
                    raise ValueError("Existing image references belong to a different tenant")
                db.execute("INSERT INTO ledger_owner VALUES (1, ?, ?)", (self.tenant, self.adx_origin))
            elif tuple(owner) != (self.tenant, self.adx_origin):
                raise ValueError("Tenant or ADX origin differs from the image ledger owner")
            self.init_dind_members(db)
            hold_columns = {row["name"] for row in db.execute("PRAGMA table_info(holds)")}
            if "finished" not in hold_columns:
                db.execute("ALTER TABLE holds ADD COLUMN finished INTEGER NOT NULL DEFAULT 0")
            if "finished_at" not in hold_columns:
                db.execute("ALTER TABLE holds ADD COLUMN finished_at INTEGER")
            if "assignment_generation" not in hold_columns:
                db.execute("ALTER TABLE holds ADD COLUMN assignment_generation INTEGER")
            if "creation_generation" not in hold_columns:
                db.execute("ALTER TABLE holds ADD COLUMN creation_generation INTEGER")
            source_columns = {row["name"] for row in db.execute("PRAGMA table_info(snapshot_sources)")}
            if "assignment_generation" not in source_columns:
                db.execute("ALTER TABLE snapshot_sources ADD COLUMN assignment_generation INTEGER")
            if "stop_request" not in hold_columns:
                db.execute("ALTER TABLE holds ADD COLUMN stop_request TEXT")
            db.execute(
                """CREATE INDEX IF NOT EXISTS holds_stopping ON holds(instance)
                WHERE stop_request IS NOT NULL AND finished=0"""
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(publications)")}
            if "pressure_evictable" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN pressure_evictable INTEGER NOT NULL DEFAULT 0")
            if "last_used_at" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN last_used_at INTEGER")
            if "planned_at" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN planned_at INTEGER")
                db.execute(
                    "UPDATE publications SET planned_at=? WHERE state='planned'",
                    (math.ceil(time.time()),),
                )
            if "prepare_until" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN prepare_until INTEGER")
            if "terminal_at" not in columns:
                db.execute("ALTER TABLE publications ADD COLUMN terminal_at INTEGER")
                db.execute(
                    """UPDATE publications SET terminal_at=?
                    WHERE state='deleted' OR (state='abandoned' AND tag IS NULL)""",
                    (math.ceil(time.time()),),
                )
            maintenance_columns = {row["name"] for row in db.execute("PRAGMA table_info(registry_maintenance)")}
            if "last_blocked_gc_slot" not in maintenance_columns:
                db.execute("ALTER TABLE registry_maintenance ADD COLUMN last_blocked_gc_slot TEXT REFERENCES slots(name)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS publication_slot_state ON publications(slot, state)"
            )
            db.execute(
                """CREATE INDEX IF NOT EXISTS publication_terminal
                ON publications(terminal_at) WHERE terminal_at IS NOT NULL"""
            )
            db.execute(
                """CREATE INDEX IF NOT EXISTS publication_abandoned_gc
                ON publications(slot, retry_at, planned_at, id)
                WHERE state='abandoned' AND tag IS NOT NULL AND terminal_at IS NULL"""
            )
            slot_columns = {row["name"] for row in db.execute("PRAGMA table_info(slots)")}
            if "repository_prefix" not in slot_columns:
                db.execute("ALTER TABLE slots ADD COLUMN repository_prefix TEXT")
                for name, registry in self.registries.items():
                    for row in db.execute(
                        "SELECT tag FROM publications WHERE slot=? AND tag IS NOT NULL", (name,)
                    ):
                        registry.repository(row["tag"].rsplit(":", 1)[0])
                    db.execute(
                        "UPDATE slots SET repository_prefix=? WHERE name=?",
                        (registry.repository_prefix, name),
                    )
            db.executemany(
                "INSERT OR IGNORE INTO slots(name, origin, profile, state, repository_prefix) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        name,
                        registry.origin,
                        registry.profile,
                        "active" if name == initial else "ready",
                        registry.repository_prefix,
                    )
                    for name, registry in self.registries.items()
                ],
            )
            persisted = [
                (row["name"], row["origin"], row["profile"], row["repository_prefix"])
                for row in db.execute("SELECT * FROM slots")
            ]
            if set(persisted) != {
                (n, r.origin, r.profile, r.repository_prefix) for n, r in self.registries.items()
            }:
                raise ValueError("Registry slot identity differs from durable state")
            if self.capacity is not None:
                db.execute(
                    """UPDATE publications SET prepare_until=?
                    WHERE state='new' AND prepare_until IS NULL""",
                    (math.ceil(time.time()) + self.capacity.prepare_seconds,),
                )
                db.executemany(
                    """INSERT OR IGNORE INTO registry_capacity
                    VALUES (?,?,-1,0,0,0,0)""",
                    self.capacity.storage_ids.items(),
                )
                identities = dict(db.execute("SELECT slot,storage_id FROM registry_capacity"))
                if identities != self.capacity.storage_ids:
                    raise ValueError("Registry capacity volume differs from durable state")
                db.execute(
                    "INSERT OR IGNORE INTO registry_maintenance(id,completed_at) VALUES (1,?)",
                    (int(time.time()),),
                )

    @staticmethod
    def read_token(path: str) -> str:
        token = Path(path).read_text().strip()
        if not token or re.search(r"\s", token):
            raise ValueError("Invalid service credential file")
        return token

    @contextmanager
    def database_session(self, *, write: bool = False):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def begin(self, ttl_seconds=None):
        ttl = self.default_ttl if ttl_seconds is None else ttl_seconds
        if type(ttl) is not int or not 1 <= ttl <= self.max_ttl:
            raise ValueError(f"ttl_seconds must be from 1 through {self.max_ttl}")
        with self.database_session(write=True) as db:
            return self._begin(db, ttl)

    def _begin(self, db, ttl):
        publication = uuid.uuid4().hex
        slot = db.execute("SELECT * FROM slots WHERE state='active'").fetchone()
        if slot is None:
            raise CapacityUnavailable("Temporary Registries are paused for capacity maintenance; retry later")
        self.require_write_headroom(db, slot["name"])
        prepare_until = None
        if self.capacity is not None:
            now = time.time()
            db.execute(
                """UPDATE publications SET state='abandoned', terminal_at=?
                WHERE slot=? AND state='new' AND prepare_until<=?""",
                (math.ceil(now), slot["name"], now),
            )
            in_flight = db.execute(
                "SELECT COUNT(*) FROM publications WHERE slot=? AND state IN ('new','planned')",
                (slot["name"],),
            ).fetchone()[0]
            if in_flight >= self.capacity.max_in_flight_builds:
                raise CapacityUnavailable("Temporary Registry is at its concurrent build limit; retry later")
            prepare_until = math.ceil(now) + self.capacity.prepare_seconds
        db.execute(
            """INSERT INTO publications(id, slot, ttl, state, pressure_evictable, prepare_until)
            VALUES (?, ?, ?, 'new', ?, ?)""",
            (publication, slot["name"], ttl, self.lru_enabled, prepare_until),
        )
        result = {"id": publication, "tag": "build-" + publication, "profile": slot["profile"]}
        if prepare_until is not None:
            result["prepare_until"] = prepare_until
        return result

    @property
    def lru_enabled(self) -> bool:
        return self.capacity is not None and self.capacity.lru_idle_seconds is not None

    def require_write_headroom(self, db, slot: str):
        if self.capacity is None:
            return
        sample = db.execute("SELECT * FROM registry_capacity WHERE slot=?", (slot,)).fetchone()
        if not self.capacity.available(sample, int(time.time())):
            raise CapacityUnavailable("Temporary Registry has no verified write headroom; retry later")

    @staticmethod
    def publication(db, identity: str):
        row = db.execute("SELECT * FROM publications WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("Unknown publication")
        return row

    @staticmethod
    def init_dind_members(db):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(dind_members)")}
        legacy = bool(columns) and "creation_generation" not in columns
        if legacy:
            db.execute("ALTER TABLE dind_members RENAME TO old_dind_members")
        db.execute(
            """CREATE TABLE IF NOT EXISTS dind_members (
                session TEXT NOT NULL, instance TEXT NOT NULL, creation_generation INTEGER NOT NULL,
                assignment_generation INTEGER NOT NULL, stopped INTEGER NOT NULL DEFAULT 0,
                retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(session, instance, creation_generation)
            )"""
        )
        if legacy:
            # A name alone cannot identify which lifetime owned a pre-upgrade pin.
            db.execute(
                """INSERT INTO dind_members(session,instance,creation_generation,assignment_generation)
                SELECT session,instance,0,0 FROM old_dind_members"""
            )
            db.execute("DROP TABLE old_dind_members")
        db.execute("CREATE INDEX IF NOT EXISTS dind_retry ON dind_members(retry_at) WHERE stopped=1")
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS dind_lifetime ON dind_members(instance, creation_generation)
            WHERE creation_generation>0"""
        )

    def dind_session(self, environment_id: str, session: str | None = None,
                     owner_generation: int | None = None, creation_generation: int | None = None):
        """The SDK enrolls a running guest. A restored guest inherits the same session."""
        state = self.observe(environment_id) if environment_id.startswith(self.tenant + "-") else None
        if state is None:
            raise Conflict("DinD requires a live tenant sandbox")
        generation, first = self.observed_assignment(state, owner_generation, creation_generation)
        if generation is None or first is None:
            raise Conflict("DinD requires the sandbox assignment and creation generations")
        with self.database_session(write=True) as db:
            member = db.execute(
                "SELECT * FROM dind_members WHERE instance=? AND creation_generation=?",
                (environment_id, first),
            ).fetchone()
            if member is not None:
                if session is not None and session != member["session"]:
                    raise Conflict("Sandbox already belongs to another DinD session")
                if generation < member["assignment_generation"] or (
                    generation == member["assignment_generation"] and member["stopped"]
                ):
                    raise Conflict("Stale DinD assignment")
                db.execute(
                    """UPDATE dind_members SET assignment_generation=?, stopped=0, retry_at=0
                    WHERE instance=? AND creation_generation=?""",
                    (generation, environment_id, first),
                )
                return {"session": member["session"]}
            if session is None:
                session = uuid.uuid4().hex
            else:
                self.check_session(db, session)
            db.execute(
                """INSERT INTO dind_members(session,instance,creation_generation,assignment_generation)
                VALUES (?,?,?,?)""",
                (session, environment_id, first, generation),
            )
        return {"session": session}

    def dind_stop(self, environment_id: str, session: str, generation: int,
                  creation_generation: int | None = None):
        """Only the authenticated SDK can report a generation-conditional worker stop."""
        self.observed_assignment({"generation": generation, "creation_generation": creation_generation})
        if generation is None:
            raise ValueError("Missing DinD stop generation")
        with self.database_session(write=True) as db:
            # A newer stop can cover a resumed assignment only with proof of the
            # same lifetime. Late receipts must never finish its replacement.
            db.execute(
                """UPDATE dind_members SET stopped=1, assignment_generation=?, retry_at=0
                WHERE session=? AND instance=? AND creation_generation>0 AND
                ((? IS NULL AND assignment_generation=?) OR
                 (creation_generation=? AND assignment_generation<=?))""",
                (generation, session, environment_id, creation_generation, generation,
                 creation_generation, generation),
            )
        return {}

    @staticmethod
    def check_session(db, session):
        if not db.execute("SELECT 1 FROM dind_members WHERE session=?", (session,)).fetchone():
            raise Conflict("Unknown DinD session")

    def dind_claim(self, session: str, key: str):
        """Reserve once per input, or pin the published digest before Docker pulls it."""
        if key and not re.fullmatch(DIGEST, key):
            raise ValueError("Invalid build cache key")
        with self.database_session(write=True) as db:
            self.check_session(db, session)
            now = math.ceil(time.time())
            if key:
                row = db.execute(
                    """SELECT p.* FROM dind_builds b JOIN publications p ON p.id=b.publication
                    WHERE b.cache_key=?""", (key,),
                ).fetchone()
                if row and row["state"] == "published" and row["expires_at"] > time.time():
                    db.execute(
                        "UPDATE publications SET last_used_at=?, expires_at=?+ttl WHERE id=?",
                        (now, now, row["id"]),
                    )
                    db.execute("INSERT OR IGNORE INTO dind_uses VALUES (?,?)", (row["id"], session))
                    return {"reference": row["reference"], "tag": row["tag"]}
                if row and row["state"] == "planned" and now < row["planned_at"] + 1800:
                    return {"wait": True}
                db.execute("UPDATE dind_builds SET cache_key=NULL WHERE cache_key=?", (key,))
            build = self._begin(db, self.dind_ttl)
            identity = build["id"]
            slot = self.publication(db, identity)["slot"]
            registry = self.registries[slot]
            tag = f"{registry.authority}/{registry.repository_prefix}/{identity}/service-0:build-{identity}"
            db.execute(
                "UPDATE publications SET state='planned', tag=?, planned_at=? WHERE id=?",
                (tag, now, identity),
            )
            db.execute("INSERT INTO dind_builds VALUES (?,?,?)", (identity, key or None, session))
            db.execute("INSERT INTO dind_uses VALUES (?,?)", (identity, session))
            return {"id": identity, "tag": tag}

    def dind_finish(self, session: str, publication: str, reference: str = ""):
        with self.database_session(write=True) as db:
            self.check_session(db, session)
            if not db.execute(
                "SELECT 1 FROM dind_builds WHERE publication=? AND writer=?", (publication, session)
            ).fetchone():
                raise Conflict("Not this session's build")
            if not reference:
                # A failed client may have pushed a tag. Reconcile it after
                # fencing the Registry, without occupying a build slot.
                failed = db.execute(
                    "UPDATE publications SET state='unconfirmed' WHERE id=? AND state='planned'",
                    (publication,),
                )
                if failed.rowcount:
                    db.execute("UPDATE dind_builds SET cache_key=NULL WHERE publication=?", (publication,))
                    db.execute("DELETE FROM dind_uses WHERE publication=?", (publication,))
                return {}
        return self.commit(publication, reference)

    def dind_instance_gone(self, member):
        state = self.observe(member["instance"])
        if state is None:
            return True
        generation, first = self.observed_assignment(state)
        previous = member["assignment_generation"]
        if first is not None and first > previous:
            return True  # A new lifetime occupies the same name.
        if generation is not None and generation > previous:
            # An observed transfer invalidates the old receipt even if the
            # worker disappears before the next sweep.
            with self.database_session(write=True) as db:
                db.execute(
                    """UPDATE dind_members SET stopped=0,assignment_generation=?
                    WHERE session=? AND instance=? AND creation_generation=?
                    AND stopped=1 AND assignment_generation=?""",
                    (generation, member["session"], member["instance"], member["creation_generation"], previous),
                )
        return False

    def reconcile_dind(self):
        # A reusable snapshot can outlive its source. Keep the whole family
        # pinned until ADX confirms that the last member and snapshot are gone.
        now = int(time.time())
        with self.database_session(write=True) as db:
            members = db.execute(
                "SELECT * FROM dind_members WHERE stopped=1 AND retry_at<=? ORDER BY retry_at LIMIT 256", (now,)
            ).fetchall()
            db.executemany(
                "UPDATE dind_members SET retry_at=? WHERE session=? AND instance=? AND creation_generation=?",
                [(now + 300, m["session"], m["instance"], m["creation_generation"]) for m in members],
            )
        for member in members:
            instance, session = member["instance"], member["session"]
            try:
                if not self.dind_instance_gone(member) or self.source_has_snapshot(instance, None):
                    continue
            except (ValueError, OSError, KeyError, AttributeError, TypeError) as exc:
                LOG.warning("Deferring DinD cleanup for %s (%s)", instance, type(exc).__name__)
                continue
            with self.database_session(write=True) as db:
                removed = db.execute(
                    """DELETE FROM dind_members WHERE instance=? AND session=? AND stopped=1
                    AND creation_generation=? AND assignment_generation=?""",
                    (instance, session, member["creation_generation"], member["assignment_generation"]),
                )
                if removed.rowcount and not db.execute("SELECT 1 FROM dind_members WHERE session=?", (session,)).fetchone():
                    db.execute("DELETE FROM dind_uses WHERE session=?", (session,))

    def plan(self, publication: str, tag: str):
        repository, separator, suffix = tag.rpartition(":")
        if not separator or suffix != "build-" + publication:
            raise ValueError("Invalid publication tag")
        with self.database_session(write=True) as db:
            row = self.publication(db, publication)
            self.registries[row["slot"]].repository(repository)
            slot = db.execute("SELECT state FROM slots WHERE name=?", (row["slot"],)).fetchone()["state"]
            now = time.time()
            if row["state"] == "planned" and row["tag"] == tag:
                drain = db.execute(
                    "SELECT drain_until FROM registry_maintenance WHERE slot=?", (row["slot"],)
                ).fetchone()
                if slot in {"active", "draining"} and (drain is None or now < drain["drain_until"]):
                    return {}
                raise Conflict("Registry has fenced this publication; submit a new build")
            if (
                row["state"] in {"new", "abandoned"}
                and row["prepare_until"] is not None and now >= row["prepare_until"]
            ):
                raise CapacityUnavailable("Temporary build preparation reservation expired; retry later")
            if slot != "active":
                raise Conflict("Registry is draining; submit a new build")
            if row["state"] != "new":
                raise Conflict("Build preparation reservation is no longer active; submit a new build")
            self.require_write_headroom(db, row["slot"])
            if self.capacity is not None:
                planned = db.execute(
                    "SELECT COUNT(*) FROM publications WHERE slot=? AND state='planned'",
                    (row["slot"],),
                ).fetchone()[0]
                if planned >= self.capacity.max_in_flight_builds:
                    raise CapacityUnavailable("Temporary Registry is at its concurrent build limit; retry later")
            existing = db.execute(
                """SELECT id FROM publications WHERE tag IS NOT NULL
                AND substr(tag, 1, instr(tag, ':build-') - 1)=?""",
                (repository,),
            ).fetchone()
            if existing:
                raise Conflict("Publication repository is already reserved")
            db.execute(
                "UPDATE publications SET state='planned', tag=?, planned_at=? WHERE id=?",
                (tag, math.ceil(now), publication),
            )
        return {}

    def cancel_build(self, publication: str):
        with self.database_session(write=True) as db:
            db.execute(
                "UPDATE publications SET state='abandoned', terminal_at=? WHERE id=? AND state='new'",
                (math.ceil(time.time()), publication),
            )
        return {}

    def commit(self, publication: str, reference: str):
        with self.database_session() as db:
            row = self.publication(db, publication)
        repository = row["tag"].rsplit(":", 1)[0] if row["tag"] else None
        if (
            not isinstance(reference, str)
            or not re.fullmatch(DIGEST, reference.rpartition("@")[2])
            or reference.rpartition("@")[0] != repository
        ):
            raise ValueError("Expected the planned repository and an immutable digest")
        if row["state"] == "published" and row["reference"] == reference:
            return self.receipt(row)
        if (
            row["state"] != "planned"
            or self.registries[row["slot"]].resolve(row["tag"]) != reference
        ):
            raise Conflict("Registry digest does not match the planned publication")
        return self.record_digest(publication, reference)

    def record_digest(self, publication: str, reference: str):
        with self.database_session(write=True) as db:
            row = self.publication(db, publication)
            if row["state"] == "published" and row["reference"] == reference:
                return self.receipt(row)
            if row["state"] != "planned":
                raise Conflict("Publication is no longer awaiting a digest")
            expires_at = math.ceil(time.time()) + row["ttl"]
            db.execute(
                """UPDATE publications SET state='published', reference=?, expires_at=?,
                last_used_at=CASE WHEN EXISTS(SELECT 1 FROM dind_builds WHERE publication=publications.id)
                    THEN ? ELSE last_used_at END WHERE id=?""",
                (reference, expires_at, expires_at - row["ttl"], publication),
            )
        return {"expires_at": expires_at, "pressure_evictable": bool(row["pressure_evictable"])}

    @staticmethod
    def receipt(row):
        return {"expires_at": row["expires_at"], "pressure_evictable": bool(row["pressure_evictable"])}

    def scope(self, reference: str):
        """Return the image scope for the configured Registry repositories."""
        if not isinstance(reference, str):
            raise ValueError("Specify an image reference")
        name = reference.removeprefix("https://").removeprefix("http://")
        authority, _, path = name.partition("/")
        repository = path.partition("@")[0].partition(":")[0]
        managed = any(
            (repository == r.repository_prefix or repository.startswith(r.repository_prefix + "/"))
            and r.matches_authority(authority)
            for r in self.registries.values()
        )
        return {"managed": managed}

    def release(self, reference: str):
        """Shorten admission for one recorded publication without dropping any hold."""
        if not re.fullmatch(r"[^@\s]+@" + DIGEST, reference):
            raise ValueError("An immutable image reference is required")
        with self.database_session(write=True) as db:
            row = db.execute(
                "SELECT id, state, expires_at FROM publications WHERE reference=?", (reference,)
            ).fetchone()
            if row is None:
                raise PublicationNotFound("Managed image was not found in this tenant")
            expires_at = row["expires_at"]
            if row["state"] == "published":
                expires_at = min(expires_at, int(time.time()))
                db.execute("UPDATE publications SET expires_at=? WHERE id=?", (expires_at, row["id"]))
            return {"expires_at": expires_at}

    def acquire(self, reference: str, name: str, snapshot_id: str | None = None):
        reference = reference.removeprefix("https://").removeprefix("http://")
        if not re.fullmatch(r"[^\s]+@" + DIGEST, reference) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", name
        ):
            raise ValueError("An immutable image and a valid instance name are required")
        if snapshot_id is not None:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,255}", snapshot_id):
                raise ValueError("Invalid snapshot identity")
            snapshot = self.snapshot_data("/" + quote(snapshot_id, safe=""))
            if (
                snapshot.get("snapshotId") != snapshot_id
                or snapshot.get("state") != "ready"
                or self.observed_reference(snapshot) != reference
            ):
                raise Conflict("The ready snapshot does not use this publication")
        identity = uuid.uuid4().hex
        instance = self.tenant + "-" + name
        with self.database_session(write=True) as db:
            if db.execute(
                "SELECT 1 FROM holds WHERE instance=? AND stop_request IS NOT NULL AND finished=0 LIMIT 1",
                (instance,),
            ).fetchone():
                raise Conflict("A stop of this sandbox name is still in progress")
            row = db.execute(
                """SELECT p.id, p.state, p.expires_at,
                EXISTS(SELECT 1 FROM snapshot_sources s WHERE s.publication=p.id) AS protected
                FROM publications p WHERE p.reference=?""",
                (reference,),
            ).fetchone()
            if snapshot_id is not None:
                if row is None or row["state"] != "published" or not row["protected"]:
                    raise Conflict("The snapshot image is not protected")
            elif row is None or row["state"] != "published" or row["expires_at"] <= time.time():
                raise Conflict("Temporary image has expired or is unregistered; rebuild it")
            db.execute(
                "INSERT INTO holds(id, publication, instance) VALUES (?, ?, ?)",
                (identity, row["id"], instance),
            )
        return {"id": identity}

    def protect_snapshots(self, environment_id: str, reference: str):
        """Fence GC before a source can publish a snapshot, including ambiguous captures."""
        if not isinstance(environment_id, str) or not re.fullmatch(
            re.escape(self.tenant) + r"-[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", environment_id
        ):
            raise ValueError("Invalid snapshot source identity")
        reference = reference.removeprefix("https://").removeprefix("http://")
        state = self.observe(environment_id)
        if state is None or self.observed_reference(state) != reference:
            raise Conflict("The snapshot source does not use the requested image")
        with self.database_session(write=True) as db:
            row = db.execute(
                """SELECT p.id FROM publications p JOIN holds h ON h.publication=p.id
                WHERE h.instance=? AND h.bound=1 AND h.finished=0
                AND p.reference=? AND p.state='published' LIMIT 1""",
                (environment_id, reference),
            ).fetchone()
            if row is None:
                raise Conflict("The snapshot source has no live image hold")
            db.execute(
                """INSERT INTO snapshot_sources(publication, instance, generation, assignment_generation)
                VALUES (?, ?, ?, ?) ON CONFLICT(publication, instance) DO UPDATE SET
                generation=excluded.generation, assignment_generation=excluded.assignment_generation, retry_at=0""",
                (row["id"], environment_id, uuid.uuid4().hex, self.assignment_generation(state)),
            )
        return {}

    @staticmethod
    def assignment_generation(state: dict) -> int | None:
        value = state.get("generation")
        if value is None:
            return None  # A legacy observer can confirm only individual holds.
        if type(value) is not int or not 1 <= value < 2**63:
            raise ValueError("Invalid observed assignment generation")
        return value

    def observed_assignment(self, state, owner_generation=None, creation_generation=None):
        generation = self.assignment_generation(state)
        first = self.assignment_generation({"generation": state.get("creation_generation")})
        if first is not None and (generation is None or first > generation):
            raise ValueError("Invalid observed creation generation")
        if owner_generation is not None:
            self.assignment_generation({"generation": owner_generation})
        if creation_generation is not None:
            self.assignment_generation({"generation": creation_generation})
            if owner_generation is None or creation_generation > owner_generation:
                raise ValueError("Invalid owner creation generation")
        if owner_generation is not None and generation != owner_generation:
            if (generation is None or generation < owner_generation or first is None
                    or first != (creation_generation or owner_generation)):
                raise Conflict("The sandbox assignment changed before deletion")
        if creation_generation is not None and first is not None and creation_generation != first:
            raise Conflict("The sandbox lifetime changed")
        return generation, first

    @staticmethod
    def follow_assignment(db, instance, publication, generation, first, stop_request=None):
        if first is None:
            return
        # A runtime may move while its name and root digest stay the same. Only
        # the Coordinator's durable first assignment distinguishes it from name reuse.
        db.execute(
            """UPDATE holds SET assignment_generation=?, creation_generation=?
            WHERE instance=? AND publication=? AND finished=0 AND bound=1
            AND (stop_request IS NULL OR stop_request=?) AND assignment_generation<=?
            AND (assignment_generation=? OR COALESCE(creation_generation,assignment_generation)=?)
            AND (creation_generation IS NULL OR creation_generation=?)""",
            (generation, first, instance, publication, stop_request, generation, generation, first, first),
        )

    def bind(self, hold: str, environment_id: str, owner_generation: int | None = None,
             creation_generation: int | None = None):
        with self.database_session() as db:
            row = db.execute(
                """SELECT h.publication, p.reference FROM holds h JOIN publications p ON h.publication=p.id
                WHERE h.id=? AND h.instance=?""",
                (hold, environment_id),
            ).fetchone()
        state = self.observe(environment_id) if row else None
        if row is None or state is None or self.observed_reference(state) != row["reference"]:
            raise Conflict("The configured AKernel instance does not use this publication")
        with self.database_session(write=True) as db:
            generation, first = self.observed_assignment(state, owner_generation, creation_generation)
            self.follow_assignment(db, environment_id, row["publication"], generation, first)
            result = db.execute(
                """UPDATE holds SET bound=1, assignment_generation=?, creation_generation=COALESCE(creation_generation,?),
                retry_at=0 WHERE id=? AND instance=? AND finished=0
                AND (assignment_generation IS NULL OR assignment_generation IS ?)""",
                (generation, first, hold, environment_id, generation),
            )
            if result.rowcount != 1:
                raise Conflict("Sandbox identity does not match its image hold")
        return {}

    def cancel(self, hold: str):
        with self.database_session(write=True) as db:
            db.execute("DELETE FROM holds WHERE id=? AND bound=0 AND stop_request IS NULL", (hold,))
        return {}

    @staticmethod
    def instance_hold(db, hold, environment_id, reference):
        row = db.execute(
            """SELECT h.*, p.reference FROM holds h JOIN publications p ON h.publication=p.id
            WHERE h.id=?""", (hold,),
        ).fetchone()
        if row is not None and (row["instance"], row["reference"]) != (environment_id, reference):
            raise Conflict("Sandbox identity does not match its image hold")
        return row

    def stop_holds(self, environment_id: str, reference: str, hold: str | None = None,
                   stop_request: str | None = None, expected_generation: int | None = None,
                   owner_generation: int | None = None, creation_generation: int | None = None):
        """Reserve the observed assignment before dispatching a stable-name DELETE."""
        if not isinstance(environment_id, str) or not re.fullmatch(
            re.escape(self.tenant) + r"-[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", environment_id
        ):
            raise ValueError("Invalid sandbox identity")
        if stop_request is not None and not re.fullmatch(r"delete-[0-9a-f]{32}", stop_request):
            raise ValueError("Invalid stop request identity")
        if expected_generation is not None:
            self.assignment_generation({"generation": expected_generation})
        if hold is not None:
            with self.database_session() as db:
                current = self.instance_hold(db, hold, environment_id, reference)
                if current is None or current["finished"]:
                    return {"stopped": True, "holds": []}
        observed = self.observe(environment_id)
        with self.database_session(write=True) as db:
            current = None
            if hold is not None:
                current = self.instance_hold(db, hold, environment_id, reference)
                if current is None or current["finished"]:
                    return {"stopped": True, "holds": []}
            if observed is None or self.observed_reference(observed) != reference:
                raise Conflict("The sandbox no longer uses this publication")
            generation, first = self.observed_assignment(observed, owner_generation, creation_generation)
            if first is not None:
                publication = db.execute("SELECT id FROM publications WHERE reference=?", (reference,)).fetchone()
                if publication is not None:
                    self.follow_assignment(db, environment_id, publication["id"], generation, first, stop_request)
                    if hold is not None:
                        current = self.instance_hold(db, hold, environment_id, reference)
            if (stop_request is not None and current is not None
                    and current["assignment_generation"] is None and owner_generation is None):
                raise Conflict("An unbound stop requires the original creation assignment")
            if ((current is not None and current["assignment_generation"] not in {None, generation})
                    or (expected_generation is not None and expected_generation != generation)):
                raise Conflict("The sandbox assignment changed before deletion")
            rows = db.execute(
                """SELECT h.id FROM holds h JOIN publications p ON h.publication=p.id
                WHERE h.instance=? AND p.reference=? AND h.bound=1 AND h.finished=0
                AND ((? IS NULL AND h.assignment_generation IS NULL) OR h.assignment_generation IS ?)""",
                (environment_id, reference, stop_request, generation),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if current is not None and hold not in ids:
                ids.append(hold)
            if stop_request is not None:
                if generation is None or observed.get("status") not in {"running", "paused", "failed"}:
                    raise Conflict("The sandbox is not in a state with confirmable stop semantics")
                if db.execute(
                    """SELECT 1 FROM holds WHERE instance=? AND finished=0
                    AND stop_request IS NOT NULL AND stop_request!=? LIMIT 1""", (environment_id, stop_request),
                ).fetchone():
                    raise Conflict("Another stop of this sandbox name is in progress")
                if not ids:
                    # No current-generation admission can vouch for this stable name.
                    raise Conflict("No current image hold for this sandbox assignment")
                # Even a failed initial bind can be confirmed here against ADX.
                db.execute(
                    """UPDATE holds SET stop_request=?, bound=1, assignment_generation=?,
                    creation_generation=COALESCE(creation_generation,?) WHERE id=?""",
                    (stop_request, generation, first, hold or ids[0]),
                )
        result = {"holds": ids}
        if hold is not None or generation is not None or stop_request is not None:
            result.update(generation=generation, status=observed.get("status"))
        return result

    def cancel_stop(self, environment_id: str, stop_request: str):
        """Release a stop reservation after definitive rejection before execution."""
        with self.database_session(write=True) as db:
            db.execute(
                "UPDATE holds SET stop_request=NULL WHERE instance=? AND stop_request=? AND finished=0",
                (environment_id, stop_request),
            )
        return {}

    def finish(self, hold: str, environment_id: str, generation: int | None = None):
        """Record positive stop proof only for the assignment that actually stopped."""
        if generation is not None:
            self.assignment_generation({"generation": generation})
        now = math.ceil(time.time())
        with self.database_session(write=True) as db:
            row = db.execute(
                "SELECT publication, assignment_generation FROM holds WHERE id=? AND instance=?",
                (hold, environment_id),
            ).fetchone()
            if row is None:
                return {}
            if generation is not None and row["assignment_generation"] not in {generation, None}:
                raise Conflict("Stop confirmation belongs to another assignment")
            db.execute(
                """UPDATE holds SET finished=1, finished_at=COALESCE(finished_at,?), retry_at=0,
                assignment_generation=COALESCE(assignment_generation,?)
                WHERE instance=? AND publication=? AND (
                    (id=? AND (bound=1 OR ? IS NOT NULL)) OR
                    (bound=1 AND assignment_generation=?)
                )""",
                (now, generation, environment_id, row["publication"], hold, generation, generation),
            )
        return {}

    def release_stopped(self, hold: str):
        with self.database_session() as db:
            row = db.execute("SELECT instance FROM holds WHERE id=?", (hold,)).fetchone()
        if row is not None:
            if self.observe(row["instance"]) is not None:
                raise Conflict("The sandbox is still listed in the instance directory")
            with self.database_session(write=True) as db:
                self.release_hold(db, hold)
        return {}

    @staticmethod
    def release_hold(db, hold: str):
        row = db.execute("SELECT publication,finished_at FROM holds WHERE id=?", (hold,)).fetchone()
        if row is not None:
            db.execute(
                """UPDATE publications SET last_used_at=MAX(COALESCE(last_used_at,0),?)
                WHERE id=?""",
                (row["finished_at"] or math.ceil(time.time()), row["publication"]),
            )
            db.execute("DELETE FROM holds WHERE id=?", (hold,))

    @staticmethod
    def observed_reference(state: dict) -> str | None:
        image = state.get("image")
        if isinstance(image, str):
            return image.removeprefix("https://").removeprefix("http://")
        return None

    def observe(self, environment_id: str) -> dict | None:
        status, _, data = request(
            self.adx_origin + "/api/instances?" + urlencode({"instance_id": environment_id}),
            {
                "Authorization": "Bearer " + self.read_token(self.adx_token_file),
                "Cache-Control": "no-cache",
            },
        )
        if status == 404:
            detail = json.loads(data).get("error", {})
            if detail.get("code") == "NOT_FOUND" and detail.get("environmentId") == environment_id:
                return None
        elif status == 200:
            response = json.loads(data)
            if (
                isinstance(response, list)
                and len(response) == 1
                and response[0].get("id") == environment_id
            ):
                return response[0]
        raise ValueError(f"Instance status could not be confirmed (HTTP {status})")

    def snapshot_data(self, suffix: str) -> dict:
        status, _, data = request(
            self.adx_origin + "/api/environment/v1/snapshots" + suffix,
            {
                "Authorization": "Bearer " + self.read_token(self.adx_token_file),
                "Cache-Control": "no-cache",
            },
        )
        if status != 200:
            raise ValueError(f"Snapshot state could not be confirmed (HTTP {status})")
        envelope = json.loads(data)
        payload = envelope["data"]
        if isinstance(payload, str):
            payload = json.loads(base64.b64decode(payload, validate=True))
        if (
            not isinstance(payload, dict)
            or type(envelope.get("code")) is not int
            or envelope["code"] != 200
        ):
            raise ValueError("Invalid snapshot response")
        return payload

    def source_has_snapshot(self, environment_id: str, reference: str | None) -> bool:
        cursor = ""
        seen = set()
        while True:
            page = self.snapshot_data(
                "?" + urlencode({"environmentId": environment_id, "pageToken": cursor, "pageSize": 100})
            )
            entries, next_cursor = page["items"], page["nextPageToken"]
            if not isinstance(entries, list) or not isinstance(next_cursor, str):
                raise ValueError("Invalid snapshot page")
            for entry in entries:
                if (
                    not entry.get("snapshotId")
                    or entry.get("state") != "ready"
                    or not isinstance(entry.get("image"), str)
                ):
                    raise ValueError("Invalid snapshot entry")
                if reference is None or self.observed_reference(entry) == reference:
                    return True
            if not next_cursor:
                return False
            if next_cursor in seen or not entries:
                raise ValueError("Snapshot pagination did not advance")
            seen.add(next_cursor)
            cursor = next_cursor

    def reconcile_holds(self, slot: str | None = None):
        now = int(time.time())
        with self.database_session() as db:
            holds = db.execute(
                """SELECT h.*, p.reference FROM holds h JOIN publications p
                ON h.publication=p.id WHERE (p.expires_at<=? OR h.finished=1) AND h.retry_at<=?
                AND (? IS NULL OR p.slot=?)
                ORDER BY h.finished DESC, h.retry_at LIMIT 256""",
                (now, now, slot, slot),
            ).fetchall()
        for hold in holds:
            with self.database_session(write=True) as db:
                db.execute("UPDATE holds SET retry_at=? WHERE id=?", (now + 60, hold["id"]))
            try:
                state = self.observe(hold["instance"])
                if hold["finished"]:
                    with self.database_session(write=True) as db:
                        self.reconcile_finished(db, hold, state)
                elif state is not None and self.observed_reference(state) == hold["reference"]:
                    with self.database_session(write=True) as db:
                        generation, first = self.observed_assignment(state)
                        self.follow_assignment(db, hold["instance"], hold["publication"], generation, first)
                        db.execute(
                            """UPDATE holds SET bound=1, assignment_generation=COALESCE(assignment_generation,?),
                            creation_generation=COALESCE(creation_generation,?) WHERE id=? AND finished=0
                            AND (assignment_generation IS NULL OR assignment_generation=?)""",
                            (generation, first, hold["id"], generation),
                        )
            except (ValueError, OSError, AttributeError, TypeError) as exc:
                LOG.warning("Deferring hold %s (%s)", hold["id"], type(exc).__name__)

    def reconcile_finished(self, db, hold, state):
        # Observation runs outside the transaction. A concurrent reconciler may
        # already have rebound this hold to a recovered worker.
        previous = hold["assignment_generation"]
        if not db.execute(
            "SELECT 1 FROM holds WHERE id=? AND finished=1 AND assignment_generation IS ?",
            (hold["id"], previous),
        ).fetchone():
            return
        if state is None:
            self.release_hold(db, hold["id"])
            return
        generation, first = self.observed_assignment(state)
        if previous is None or generation is None or generation <= previous:
            return
        image = self.observed_reference(state)
        if image is None:
            return
        if image == hold["reference"] and first == (hold["creation_generation"] or previous):
            db.execute(
                """UPDATE holds SET finished=0,finished_at=NULL,stop_request=NULL,
                assignment_generation=?,creation_generation=? WHERE id=?""",
                (generation, first, hold["id"]),
            )
            return
        # Without proof of a distinct lifetime, keep protecting the same digest
        # unless an independently bound hold already covers the observed worker.
        distinct = first is not None and (
            first > previous or (hold["creation_generation"] is not None and first != hold["creation_generation"])
        )
        if image != hold["reference"] or distinct or db.execute(
            """SELECT 1 FROM holds WHERE instance=? AND publication=? AND bound=1
            AND finished=0 AND assignment_generation=? LIMIT 1""",
            (hold["instance"], hold["publication"], generation),
        ).fetchone():
            self.release_hold(db, hold["id"])

    def reconcile_snapshot_sources(self, slot: str | None = None):
        now = int(time.time())
        with self.database_session() as db:
            sources = db.execute(
                """SELECT s.*, p.reference FROM snapshot_sources s JOIN publications p
                ON p.id=s.publication WHERE s.retry_at<=? AND (? IS NULL OR p.slot=?)
                AND NOT EXISTS(SELECT 1 FROM holds h WHERE h.publication=s.publication
                AND h.instance=s.instance)
                ORDER BY s.retry_at, s.publication, s.instance LIMIT 256""",
                (now, slot, slot),
            ).fetchall()
        for source in sources:
            key = (source["publication"], source["instance"], source["generation"])
            with self.database_session(write=True) as db:
                claimed = db.execute(
                    """UPDATE snapshot_sources SET retry_at=?
                    WHERE publication=? AND instance=? AND generation=? AND retry_at<=?""",
                    (now + 60, *key, now),
                ).rowcount
            if not claimed:
                continue
            try:
                # ADX fences snapshot publication against the source assignment.
                # After confirmed source absence, no delayed capture can become Ready.
                state = self.observe(source["instance"])
                if state is not None and (
                    source["assignment_generation"] is None or self.assignment_generation(state) is None
                    or state["generation"] == source["assignment_generation"]
                ):
                    continue
                if self.source_has_snapshot(source["instance"], source["reference"]):
                    continue
                with self.database_session(write=True) as db:
                    db.execute(
                        """DELETE FROM snapshot_sources WHERE publication=? AND instance=? AND generation=?
                        AND NOT EXISTS(SELECT 1 FROM holds h WHERE h.publication=snapshot_sources.publication
                        AND h.instance=snapshot_sources.instance)""",
                        key,
                    )
            except (ValueError, OSError, KeyError, AttributeError, TypeError) as exc:
                LOG.warning("Deferring snapshot source %s (%s)", source["instance"], type(exc).__name__)

    def candidates(self, slot: str | None = None, idle_before: int | None = None):
        now = int(time.time())
        with self.database_session() as db:
            return db.execute(
                """SELECT p.* FROM publications p JOIN slots s ON s.name=p.slot
                WHERE (p.state='deleting' OR (p.state='published' AND (
                    p.expires_at<=? OR
                    (s.state='draining' AND p.pressure_evictable=1 AND p.last_used_at<=?)
                )))
                AND s.state!='sealed'
                AND (? IS NULL OR p.slot=?)
                AND p.retry_at<=?
                AND NOT EXISTS(SELECT 1 FROM holds h WHERE h.publication=p.id)
                AND NOT EXISTS(SELECT 1 FROM snapshot_sources s WHERE s.publication=p.id)
                AND NOT EXISTS(SELECT 1 FROM dind_uses u WHERE u.publication=p.id)
                ORDER BY CASE WHEN p.state='deleting' OR p.expires_at<=? THEN 0 ELSE 1 END,
                CASE WHEN p.expires_at<=? THEN p.expires_at ELSE p.last_used_at END, p.id LIMIT 256""",
                (now, idle_before, slot, slot, now, now, now),
            ).fetchall()

    def reclaim(self, row, idle_before: int | None = None):
        registry = self.registries[row["slot"]]
        if row["state"] == "published":
            worklist = registry.worklist(row["tag"], row["reference"])
            with self.database_session(write=True) as db:
                claim = db.execute(
                    """UPDATE publications SET state='deleting', worklist=?
                    WHERE id=? AND state='published' AND (
                        expires_at<=? OR (
                            pressure_evictable=1 AND last_used_at<=? AND last_used_at IS ?
                            AND EXISTS(SELECT 1 FROM slots WHERE name=publications.slot AND state='draining')
                        )
                    )
                    AND EXISTS(SELECT 1 FROM slots WHERE name=publications.slot AND state!='sealed')
                    AND NOT EXISTS(SELECT 1 FROM holds WHERE publication=publications.id)
                    AND NOT EXISTS(SELECT 1 FROM dind_uses WHERE publication=publications.id)
                    AND NOT EXISTS(SELECT 1 FROM snapshot_sources WHERE publication=publications.id)""",
                    (json.dumps(worklist), row["id"], int(time.time()), idle_before,
                     row["last_used_at"]),
                )
                if claim.rowcount != 1:
                    return
        else:
            worklist = json.loads(row["worklist"])
        repository = row["reference"].rsplit("@", 1)[0]
        for digest in worklist:
            registry.delete(repository, digest)
        with self.database_session(write=True) as db:
            db.execute(
                """UPDATE publications SET state='deleted', terminal_at=?, worklist=NULL
                WHERE id=? AND state='deleting'""",
                (math.ceil(time.time()), row["id"]),
            )
        LOG.info("Reclaimed manifests for %s in slot %s", row["id"], row["slot"])

    def sweep(self, *, apply: bool, slot: str | None = None, pressure: bool = False):
        if apply and not self.auto_delete:
            raise ValueError("Manifest deletion is disabled in configuration")
        idle_before = None
        if pressure and slot is not None and self.capacity is not None:
            idle = self.capacity.lru_idle_seconds
            if idle is not None:
                idle_before = int(time.time()) - idle
        self.reconcile_dind()
        self.reconcile_holds(slot)
        self.reconcile_snapshot_sources(slot)
        candidates = self.candidates(slot, idle_before)
        for row in candidates:
            if not apply:
                continue
            try:
                self.reclaim(row, idle_before)
            except (ValueError, OSError, KeyError, AttributeError, TypeError) as exc:
                LOG.warning("Deferring publication %s (%s)", row["id"], type(exc).__name__)
                with self.database_session(write=True) as db:
                    db.execute(
                        "UPDATE publications SET retry_at=? WHERE id=?",
                        (int(time.time()) + 60, row["id"]),
                    )
        return [{"id": r["id"], "slot": r["slot"], "reference": r["reference"]} for r in candidates]

    def prune_terminal(self):
        cutoff = int(time.time()) - self.terminal_receipt_seconds
        with self.database_session(write=True) as db:
            return db.execute(
                """DELETE FROM publications WHERE id IN (
                    SELECT p.id FROM publications p WHERE p.terminal_at<=?
                    AND p.state IN ('deleted','abandoned')
                    AND NOT EXISTS(SELECT 1 FROM holds h WHERE h.publication=p.id)
                    AND NOT EXISTS(SELECT 1 FROM snapshot_sources s WHERE s.publication=p.id)
                    ORDER BY p.terminal_at, p.id LIMIT 256
                )""",
                (cutoff,),
            ).rowcount

    def abandoned_repositories(self, slot: str) -> dict[str, str]:
        with self.database_session() as db:
            rows = db.execute(
                """SELECT p.id, p.tag FROM publications p JOIN slots s ON p.slot=s.name
                WHERE p.slot=? AND s.state='sealed' AND p.state='abandoned' AND p.tag IS NOT NULL
                AND p.reference IS NULL AND p.terminal_at IS NULL AND p.retry_at<=?
                AND NOT EXISTS(SELECT 1 FROM holds h WHERE h.publication=p.id)
                ORDER BY p.retry_at, p.planned_at, p.id LIMIT ?""",
                (slot, int(time.time()), ABANDONED_BATCH_SIZE),
            ).fetchall()
        registry = self.registries[slot]
        return {registry.repository(row["tag"].rsplit(":", 1)[0]): row["id"] for row in rows}

    @staticmethod
    def record_abandoned_gc(db, abandoned: dict[str, str], cleaned: set[str]):
        now = math.ceil(time.time())
        db.executemany(
            """UPDATE publications SET terminal_at=?, retry_at=?
            WHERE id=? AND state='abandoned' AND terminal_at IS NULL""",
            [
                (now, 0, publication) if repo in cleaned else (None, now + 300, publication)
                for repo, publication in abandoned.items()
            ],
        )

    def status(self):
        with self.database_session() as db:
            slots = [dict(row) for row in db.execute("SELECT * FROM slots ORDER BY name")]
            counts = [
                dict(row)
                for row in db.execute(
                    "SELECT slot, state, COUNT(*) count FROM publications GROUP BY slot,state"
                )
            ]
            holds = [
                dict(row)
                for row in db.execute(
                    """SELECT bound, finished, COUNT(*) count
                    FROM holds GROUP BY bound,finished"""
                )
            ]
            snapshot_sources = [
                dict(row) for row in db.execute(
                    """SELECT p.slot, COUNT(*) AS count FROM snapshot_sources s JOIN publications p
                    ON p.id=s.publication GROUP BY p.slot ORDER BY p.slot"""
                )
            ]
            unconfirmed = [
                dict(row)
                for row in db.execute(
                    "SELECT id, instance, publication FROM holds WHERE bound=0 LIMIT 256"
                )
            ]
            pending_stops = [
                dict(row) for row in db.execute(
                    """SELECT id, instance, assignment_generation, stop_request FROM holds
                    WHERE stop_request IS NOT NULL AND finished=0 ORDER BY instance LIMIT 256"""
                )
            ]
            dind_pending = [
                dict(row) for row in db.execute(
                    """SELECT instance,creation_generation,assignment_generation FROM dind_members
                    WHERE stopped=0 ORDER BY creation_generation,instance LIMIT 256"""
                )
            ]
            awaiting_stop = [
                dict(row)
                for row in db.execute(
                    """SELECT h.id, h.instance, h.publication
                    FROM holds h JOIN publications p ON p.id=h.publication
                    WHERE h.bound=1 AND h.finished=0 AND p.expires_at<=?
                    ORDER BY p.expires_at LIMIT 256""",
                    (int(time.time()),),
                )
            ]
            abandoned = [
                dict(row)
                for row in db.execute(
                    """SELECT slot, COUNT(*) AS count FROM publications
                    WHERE state='abandoned' AND tag IS NOT NULL AND terminal_at IS NULL
                    GROUP BY slot"""
                )
            ]
            capacity = [dict(row) for row in db.execute("SELECT * FROM registry_capacity ORDER BY slot")]
            maintenance = db.execute("SELECT * FROM registry_maintenance WHERE id=1").fetchone()
            pending_restores = [
                dict(row) for row in db.execute(
                    "SELECT slot, attempted_at FROM registry_restore_pending ORDER BY attempted_at, slot"
                )
            ]
        result = {
            "slots": slots,
            "publications": counts,
            "holds": holds,
            "snapshot_sources": snapshot_sources,
            "unconfirmed_holds": unconfirmed,
            "awaiting_stop_confirmation": awaiting_stop,
            "pending_stops": pending_stops,
            "dind_awaiting_stop": dind_pending,
            "abandoned_repositories_pending_gc": abandoned,
        }
        if maintenance is not None:
            result["capacity"] = capacity
            result["maintenance"] = dict(maintenance)
            result["pending_restores"] = pending_restores
        return result

    def switch(self, slot: str):
        with self.database_session(write=True) as db:
            self.switch_slot(db, slot, int(time.time()))
        return self.status()

    def switch_slot(self, db, slot: str, now: int):
        selected = db.execute("SELECT state FROM slots WHERE name=?", (slot,)).fetchone()
        if selected is None or selected["state"] != "ready":
            raise Conflict("The next Registry must be marked ready")
        if self.capacity is not None:
            sample = db.execute("SELECT * FROM registry_capacity WHERE slot=?", (slot,)).fetchone()
            if not self.capacity.available(sample, now):
                raise CapacityUnavailable("The standby Registry has no verified write headroom")
        active = db.execute("SELECT name FROM slots WHERE state='active'").fetchone()
        if active is not None:
            self.retire_slot(db, active["name"], now)
        db.execute("UPDATE slots SET state='active' WHERE name=?", (slot,))

    @staticmethod
    def retire_slot(db, slot: str, now: int):
        db.execute("UPDATE slots SET state='draining' WHERE name=?", (slot,))
        db.execute(
            "UPDATE publications SET state='abandoned', terminal_at=? WHERE slot=? AND state='new'",
            (now, slot),
        )

    def seal(self, slot: str):
        with self.database_session(write=True) as db:
            result = db.execute(
                "UPDATE slots SET state='sealed' WHERE name=? AND state IN ('draining','sealed')",
                (slot,),
            )
            if result.rowcount != 1:
                raise Conflict("Only a draining Registry can be sealed")
            db.execute(
                "UPDATE publications SET state='planned' WHERE slot=? AND state='unconfirmed'", (slot,)
            )
            pending = db.execute(
                "SELECT * FROM publications WHERE slot=? AND state='planned'", (slot,)
            ).fetchall()
        registry = self.registries[slot]
        for row in pending:
            reference = registry.resolve(row["tag"])
            if reference is None:
                with self.database_session(write=True) as db:
                    db.execute(
                        "UPDATE publications SET state='abandoned' WHERE id=? AND state='planned'",
                        (row["id"],),
                    )
            else:
                self.record_digest(row["id"], reference)
        return self.status()

    def ready(self, slot: str):
        with self.database_session(write=True) as db:
            self.ready_slot(db, slot)
        return self.status()

    @staticmethod
    def ready_slot(db, slot: str):
        result = db.execute(
            """UPDATE slots SET state='ready' WHERE name=? AND state='sealed'
            AND NOT EXISTS(SELECT 1 FROM publications WHERE slot=? AND state='planned')""",
            (slot, slot),
        )
        if result.rowcount != 1:
            raise Conflict("Seal and reconcile the Registry before making it ready")


def server_handler(retention: Retention):
    actions = {
        "/v1/dind-session": retention.dind_session,
        "/v1/dind-stop": retention.dind_stop,
        "/v1/begin": retention.begin,
        "/v1/plan": retention.plan,
        "/v1/cancel-build": retention.cancel_build,
        "/v1/commit": retention.commit,
        "/v1/scope": retention.scope,
        "/v1/release": retention.release,
        "/v1/acquire": retention.acquire,
        "/v1/protect-snapshots": retention.protect_snapshots,
        "/v1/bind": retention.bind,
        "/v1/cancel": retention.cancel,
        "/v1/stop-holds": retention.stop_holds,
        "/v1/cancel-stop": retention.cancel_stop,
        "/v1/finish": retention.finish,
    }

    guest_actions = {"/v1/dind/claim": retention.dind_claim, "/v1/dind/finish": retention.dind_finish}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(15)
            super().setup()

        def log_message(self, format, *args):
            pass

        def send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            path = self.path
            token_file = retention.runner_token_file
            if path.startswith("/api/akernel/v1/images/"):
                path = "/v1/" + path.removeprefix("/api/akernel/v1/images/")
                token_file = retention.api_token_file
            guest = guest_actions.get(path)
            authorization = self.headers.get("Authorization", "")
            if guest:
                action = guest
                session = authorization.removeprefix("Bearer ")
                if not authorization.startswith("Bearer ") or not re.fullmatch("[a-f0-9]{32}", session):
                    self.send(401, {"error": "Missing DinD session"})
                    return
            else:
                try:
                    token = retention.read_token(token_file) if token_file else None
                except (OSError, ValueError):
                    self.send(503, {"error": "Image admission credential unavailable"})
                    return
                if token is None or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
                    self.send(401, {"error": "Invalid image admission credential"})
                    return
                action = actions.get(path)
            if action is None:
                self.send(404, {"error": "Unknown image retention operation"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 8192:
                    raise ValueError("Invalid image retention request size")
                payload = json.loads(self.rfile.read(size))
                result = action(session, **payload) if guest else action(**payload)
            except PublicationNotFound as exc:
                self.send(404, {"error": str(exc), "code": "IMAGE_NOT_FOUND"})
            except Conflict as exc:
                self.send(409, {"error": str(exc)})
            except CapacityUnavailable as exc:
                self.send(503, {"error": str(exc), "code": "REGISTRY_CAPACITY_UNAVAILABLE"})
            except (TypeError, KeyError, AttributeError):
                self.send(400, {"error": "Invalid image retention request fields"})
            except ValueError as exc:
                self.send(400, {"error": str(exc)})
            except (OSError, sqlite3.Error) as exc:
                LOG.error("Image retention request failed (%s)", type(exc).__name__)
                self.send(503, {"error": "Image retention is temporarily unavailable"})
            else:
                self.send(202 if path == "/v1/release" else 200, result)

    return Handler


def serve(retention: Retention, args):
    if bool(args.tls_cert) != bool(args.tls_key):
        raise ValueError("TLS certificate and key must be provided together")
    if args.listen != "127.0.0.1" and not args.tls_cert:
        raise ValueError("Non-loopback retention endpoints require TLS")
    with ThreadingHTTPServer((args.listen, args.port), server_handler(retention)) as server:
        if args.tls_cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(args.tls_cert, args.tls_key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        stopped = threading.Event()

        def sweep():
            while not stopped.wait(30):
                try:
                    retention.prune_terminal()
                    retention.sweep(apply=retention.auto_delete)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    LOG.error("Image retention sweep failed (%s)", type(exc).__name__)

        workers = [threading.Thread(target=sweep, daemon=True)]
        if retention.capacity is not None and not args.external_maintenance:
            controller = CapacityController(retention)

            def maintain():
                # Restart sampling if the driver or the existing maintenance lock
                # is temporarily unavailable. Admission requires fresh measurements.
                while not stopped.is_set():
                    try:
                        controller.run(once=False, stopped=stopped)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        LOG.warning("Registry maintenance will retry (%s)", exc)
                        stopped.wait(controller.policy.poll_seconds)

            workers.append(threading.Thread(target=maintain, daemon=True))
        for worker in workers:
            worker.start()
        try:
            server.serve_forever()
        finally:
            stopped.set()
            for worker in workers:
                worker.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    subcommands = parser.add_subparsers(dest="command", required=True)
    endpoint = subcommands.add_parser("serve")
    endpoint.add_argument("--listen", default="127.0.0.1")
    endpoint.add_argument("--port", type=int, default=8098)
    endpoint.add_argument("--tls-cert")
    endpoint.add_argument("--tls-key")
    endpoint.add_argument("--external-maintenance", action="store_true",
                          help="Run the capacity controller in a separate maintain process")
    subcommands.add_parser("status")
    maintain = subcommands.add_parser("maintain")
    maintain.add_argument("--once", action="store_true")
    cancel = subcommands.add_parser("cancel-hold")
    cancel.add_argument("hold")
    cancel.add_argument("--confirmed-absent", action="store_true", required=True)
    release = subcommands.add_parser("release-hold")
    release.add_argument("hold")
    release.add_argument("--confirmed-stopped", action="store_true", required=True)
    sweep = subcommands.add_parser("sweep")
    sweep.add_argument("--apply", action="store_true")
    for command in ("switch", "seal", "ready"):
        command_parser = subcommands.add_parser(command)
        command_parser.add_argument("slot")
        if command == "seal":
            command_parser.add_argument("--writers-fenced", action="store_true", required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    retention = Retention(json.loads(args.config.read_text()), args.database)
    if args.command == "serve":
        serve(retention, args)
        return
    if args.command == "maintain":
        CapacityController(retention).run(once=args.once)
        return
    if args.command == "sweep":
        result = retention.sweep(apply=args.apply)
    elif args.command == "status":
        result = retention.status()
    elif args.command == "cancel-hold":
        result = retention.cancel(args.hold)
    elif args.command == "release-hold":
        result = retention.release_stopped(args.hold)
    else:
        with maintenance_lock(retention.database):
            with retention.database_session() as db:
                if db.execute(
                    """SELECT 1 FROM registry_maintenance WHERE slot IS NOT NULL
                    UNION ALL SELECT 1 FROM registry_restore_pending LIMIT 1"""
                ).fetchone():
                    raise ValueError("Resume the queued Registry maintenance before manual rotation")
            result = getattr(retention, args.command)(args.slot)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
