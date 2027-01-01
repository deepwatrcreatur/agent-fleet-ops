# Work Unit deterministic simulation

Run a single seed or stop a sweep at the first failure.

```sh
bin/afo-dst --seed 42 --ticks 500 --nodes 5 --units 40 --json
for seed in $(seq 0 99); do
  bin/afo-dst --seed "$seed" --ticks 300 --json || break
done
```

Repeat the same seed, tick count, node count and unit count to reproduce a
failure. Invariant failures report the seed and virtual tick on stderr and
exit nonzero. Compare `trace_sha256` across runs. For individual actions,
pass a `SimCluster(seed)` to `afo.dst.simulate` and inspect `cluster.trace`
and `cluster.work_unit_events`.

Each tick reclaims leases strictly past their deadlines, changes idle node
resources, serializes competing claims and delivers scheduled completions.
Crashes leave slots occupied. Delayed workers wake after reclamation, often
during a replacement lease. The production completion query checks status
and token, so expiry alone does not revoke an unreclaimed lease.

## PostgreSQL comparison

```sh
bin/afo-dst --seed 42 --ticks 20 --nodes 5 --units 10 --verify-postgres --json
python3 -B -m unittest tests/test_dst.py -v
```

Run as a non-root user with `initdb`, `pg_ctl` and `psql` on PATH. The
temporary database uses a private Unix socket and a session-controlled
`now()` for virtual time. If socket binding fails, the harness runs the same
SQL through `postgres --single` on PATH. This slower mode exercises the
database without testing wire transport. Each action runs against both
schedulers. The harness compares claims, completions, reclamations, slot
counts each tick, and final owners, tokens, statuses and receipts.
