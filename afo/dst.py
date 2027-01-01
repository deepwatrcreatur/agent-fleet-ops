"""Seeded, single-process simulation of the PostgreSQL Work Unit scheduler."""
from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from afo.backends.postgres import PostgresError, PostgresWorkQueue
from afo.work_units import WorkUnitSpec, WorkUnitStep

CAPS = ("gpu", "kvm")
TERMINAL = ("succeeded", "failed")


@dataclass
class SimClock:
    tick: int = 0

    def advance(self) -> None:
        self.tick += 1


@dataclass
class Node:
    capabilities: tuple[str, ...]
    free_ram_mb: int
    max_slots: int
    active_slots: int = 0


@dataclass
class Unit:
    spec: WorkUnitSpec
    status: str = "queued"
    node_id: str | None = None
    fencing_token: int = 0
    lease_until: int | None = None
    receipt: dict[str, str] | None = None


@dataclass(frozen=True)
class Event:
    event_id: int
    tick: int
    work_unit_id: str
    event_type: str
    node_id: str | None
    fencing_token: int
    lease_until: int | None


class SimCluster:
    def __init__(self, seed: int, postgres: PostgresWorkQueue | None = None) -> None:
        self.seed = seed
        self.clock = SimClock()
        self.nodes: dict[str, Node] = {}
        self.work_units: dict[str, Unit] = {}
        self.work_unit_events: list[Event] = []
        self.trace: list[tuple[Any, ...]] = []
        self.pg = postgres

    def check(self, condition: bool, message: str) -> None:
        if not condition:
            raise AssertionError(f"seed={self.seed} tick={self.clock.tick} {message}")

    def record(self, action: str, *args: Any) -> None:
        self.trace.append((self.clock.tick, action, *args))

    def _event(self, unit: Unit, kind: str) -> None:
        self.work_unit_events.append(Event(
            len(self.work_unit_events) + 1, self.clock.tick, unit.spec.work_unit_id,
            kind, unit.node_id, unit.fencing_token, unit.lease_until,
        ))

    def register_node(self, name: str, caps: tuple[str, ...], ram: int, slots: int) -> None:
        old = self.nodes.get(name)
        self.nodes[name] = Node(caps, ram, slots, old.active_slots if old else 0)
        self.record("register", name, caps, ram, slots)
        if self.pg:
            self.pg.register_node(name, capabilities=caps, free_ram_mb=ram, max_slots=slots)

    def enqueue(self, spec: WorkUnitSpec) -> None:
        self.check(spec.work_unit_id not in self.work_units, "duplicate work unit")
        unit = Unit(spec)
        self.work_units[spec.work_unit_id] = unit
        self._event(unit, "queued")
        self.record("enqueue", spec.to_dict())
        if self.pg:
            self.pg.enqueue(spec)

    def claim_next(self, name: str, seconds: int) -> tuple[str, int] | None:
        node = self.nodes[name]
        result = None
        # Dict insertion order is enqueue order. Same-tick arrivals use ascending IDs.
        for key, unit in self.work_units.items():
            if (unit.status == "queued" and node.active_slots < node.max_slots
                    and unit.spec.min_ram_mb <= node.free_ram_mb
                    and set(unit.spec.required_caps).issubset(node.capabilities)):
                unit.status = "leased"
                unit.node_id = name
                unit.lease_until = self.clock.tick + seconds
                unit.fencing_token += 1
                node.active_slots += 1
                self._event(unit, "leased")
                result = (key, unit.fencing_token)
                break
        self.record("claim", name, seconds, result)
        if self.pg:
            lease = self.pg.claim_next(name, lease_seconds=seconds)
            actual = (lease.work_unit_id, lease.fencing_token) if lease else None
            self.check(actual == result, f"claim {name}: postgres={actual} model={result}")
        return result

    def complete(self, key: str, token: int, status: str) -> bool:
        unit = self.work_units[key]
        accepted = unit.status == "leased" and token == unit.fencing_token
        receipt = {"status": status}
        if accepted:
            self.check(unit.node_id is not None, f"missing owner {key}")
            self.nodes[unit.node_id].active_slots -= 1
            unit.status = status
            unit.receipt = receipt
            unit.lease_until = None
            self._event(unit, status)
        self.record("complete", key, token, status, accepted)
        if self.pg:
            self.check(self.pg.complete(key, token, receipt) == accepted,
                       f"postgres completion mismatch {key} token={token}")
        return accepted

    def reclaim_expired_leases(self) -> list[str]:
        expired = []
        for key, unit in self.work_units.items():
            if unit.lease_until is not None and unit.lease_until < self.clock.tick:
                self._event(unit, "lease_expired")
                self.nodes[unit.node_id].active_slots -= 1
                unit.status = "queued"
                unit.node_id = unit.lease_until = None
                expired.append(key)
        expired.sort()
        self.record("reclaim", expired)
        if self.pg:
            self.check(self.pg.reclaim_expired_leases() == expired, "postgres reclaim mismatch")
        return expired

    def check_invariants(self) -> None:
        # Replay audit history independently of the mutable rows.
        history = {}
        last_tick = 0
        for index, event in enumerate(self.work_unit_events, 1):
            key = event.work_unit_id
            kind = event.event_type
            self.check(event.event_id == index and last_tick <= event.tick <= self.clock.tick,
                       f"audit order {key}")
            last_tick = event.tick
            previous, token, owner, deadline = history.get(key, (None, 0, None, None))
            self.check(previous not in TERMINAL, f"event after terminal receipt {key}")
            if kind == "queued":
                self.check(previous is None, f"duplicate enqueue {key}")
            elif kind == "leased":
                self.check(previous == "queued" and event.node_id in self.nodes
                           and event.lease_until is not None, f"invalid lease {key}")
                token += 1
                owner, deadline = event.node_id, event.lease_until
            else:
                self.check(previous == "leased" and event.node_id == owner,
                           f"invalid lease release {key}")
                if kind == "lease_expired":
                    self.check(event.tick > deadline, f"early reclaim {key}")
                    kind, owner = "queued", None
                else:
                    self.check(kind in TERMINAL and event.tick <= deadline,
                               f"stale completion {key}")
                deadline = None
            self.check(event.fencing_token == token, f"stale fencing token {key}")
            history[key] = (kind, token, owner, deadline)

        self.check(history.keys() == self.work_units.keys(), "audit membership")
        counts = Counter()
        for key, unit in self.work_units.items():
            self.check(history[key] == (unit.status, unit.fencing_token, unit.node_id,
                                        unit.lease_until), f"audit state {key}")
            expected = {"status": unit.status} if unit.status in TERMINAL else None
            self.check(unit.receipt == expected, f"receipt mismatch {key}")
            if unit.status == "leased":
                node = self.nodes[unit.node_id]
                self.check(node.free_ram_mb >= unit.spec.min_ram_mb
                           and all(c in node.capabilities for c in unit.spec.required_caps),
                           f"ineligible placement {key}")
                counts[unit.node_id] += 1
        for name, node in self.nodes.items():
            self.check(0 <= node.active_slots <= node.max_slots and counts[name] == node.active_slots,
                       f"active_slots mismatch {name}")
        if self.pg:
            slots = json.loads(self.pg._run_sql("SELECT json_object_agg(node_id, active_slots) FROM nodes"))
            self.check(slots == {k: n.active_slots for k, n in self.nodes.items()},
                       "postgres active_slots mismatch")

    def verify_final(self) -> None:
        self.check_invariants()
        if self.pg:
            rows = {r["work_unit_id"]: (r["status"], r["node_id"], r["fencing_token"], r["receipt_json"])
                    for r in self.pg.list_work_units()}
            expected = {k: (u.status, u.node_id, u.fencing_token, u.receipt)
                        for k, u in self.work_units.items()}
            self.check(rows == expected, "postgres final state mismatch")


def simulate(cluster: SimCluster, ticks: int = 300, nodes: int = 5, units: int = 40) -> dict[str, Any]:
    rng = random.Random(cluster.seed)
    names = [f"n{i}" for i in range(nodes)]
    for name in names:
        cluster.register_node(name, CAPS, 2048, rng.randint(1, 3))
    for i in range(units):
        key = f"u{i:09d}"
        cluster.enqueue(WorkUnitSpec(
            key, key, "native", (WorkUnitStep("ok", "exec", ("true",)),),
            rng.choice(((), ("gpu",), ("kvm",), CAPS)), rng.choice((256, 1024, 2048)),
        ))

    wakes = defaultdict(list)
    metrics = Counter(crashes=0, stale_rejected=0, reclaimed=0, claims=0, denied=0, churn=0)
    for _ in range(ticks):
        cluster.clock.advance()
        now = cluster.clock.tick
        metrics["reclaimed"] += len(cluster.reclaim_expired_leases())
        name = rng.choice(names)
        node = cluster.nodes[name]
        if not node.active_slots and rng.random() < 0.4:
            cluster.register_node(name, rng.choice(((), ("gpu",), CAPS)),
                                  rng.choice((0, 512, 2048)), node.max_slots)
            metrics["churn"] += 1

        # Serialize simultaneous contenders, including retries by the same node.
        contenders = [name]
        if rng.random() < 0.35:
            contenders.extend((name, rng.choice(names)))
        for contender in contenders:
            ttl = rng.randint(3, 8)
            lease = cluster.claim_next(contender, ttl)
            if not lease:
                metrics["denied"] += 1
                continue
            metrics["claims"] += 1
            fault = rng.random()
            if fault < 0.2:
                cluster.record("crash", *lease)
                metrics["crashes"] += 1
                continue
            stale = fault < 0.5
            delay = ttl + rng.randint(1, 4) if stale else rng.randint(1, ttl)
            status = rng.choice(("failed", "succeeded", "succeeded"))
            wakes[now + delay].append((*lease, status, stale))
            cluster.record("schedule", *lease, now + delay, status)
        for key, token, status, stale in wakes.pop(now, []):
            accepted = cluster.complete(key, token, status)
            cluster.check(accepted != stale, f"unexpected completion {key} token={token} stale={stale}")
            metrics["stale_rejected"] += int(stale)
        cluster.check_invariants()
    cluster.verify_final()
    trace = json.dumps(cluster.trace, separators=(",", ":")).encode()
    return dict(seed=cluster.seed, ticks=ticks, nodes=nodes, units=units, **metrics,
                statuses=dict(Counter(u.status for u in cluster.work_units.values())),
                trace_sha256=hashlib.sha256(trace).hexdigest())


class _VirtualPostgres(PostgresWorkQueue):
    """Give each psql session the current virtual time without rewriting backend SQL."""

    clock: SimClock
    standalone: str | None = None

    def _run_sql(self, sql: str, *, tuples_only: bool = True) -> str:
        setup = f"SET search_path = public, pg_catalog; SET dst.tick = '{self.clock.tick}';\n"
        if self.standalone is None:
            return super()._run_sql(setup + sql, tuples_only=tuples_only)
        # Some sandboxes forbid even private Unix sockets. Run the same backend
        # SQL in PostgreSQL single-user mode. Queue queries return one scalar.
        result = subprocess.run(
            ["postgres", "--single", "-D", self.standalone, "-j", "postgres"],
            input=setup + sql.strip() + "\n\n", capture_output=True, text=True,
            timeout=self.timeout_s, check=True,
        )
        if "ERROR:" in result.stderr:
            raise PostgresError(f"PostgreSQL SQL error at tick={self.clock.tick}")
        values = re.findall(r'1: [^\n]+? = "(.*)"\s+\(typeid =', result.stdout)
        return values[-1] if values else ""


@contextmanager
def ephemeral_cluster(seed: int) -> Iterator[SimCluster]:
    with tempfile.TemporaryDirectory(prefix="dst-") as base:
        data = base + "/data"
        ctl = ["pg_ctl", "-D", data]
        subprocess.run(["initdb", "-D", data, "-A", "trust", "--no-locale", "-E", "UTF8"],
                       capture_output=True, check=True)
        log = Path(base) / "pg.log"
        pg = _VirtualPostgres(f"postgresql:///postgres?host={base}")
        try:
            subprocess.run([*ctl, "-l", str(log), "-o", f"-k {base} -h ''", "start"],
                           capture_output=True, check=True)
        except subprocess.CalledProcessError:
            if not log.exists() or "could not bind Unix address" not in log.read_text():
                raise
            pg.standalone = data
        try:
            cluster = SimCluster(seed, pg)
            pg.clock = cluster.clock
            pg._run_sql("""
                CREATE FUNCTION public.now() RETURNS timestamptz LANGUAGE sql STABLE AS $$
                    SELECT to_timestamp(current_setting('dst.tick')::double precision)
                $$;
            """)
            pg.init_schema()
            yield cluster
        finally:
            if pg.standalone is None:
                subprocess.run([*ctl, "-m", "immediate", "stop"], capture_output=True, check=True)
