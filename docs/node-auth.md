# `afo-node-auth`: cryptographic node identity and signed receipts

`afo-exec-block pg-worker --node <name>` trusts whatever name it is given.
`afo-node-auth` takes a key file instead and derives the name from it:

```
nodes.node_id = nodes.public_key_hex = nodes.iroh_node_id
              = lowercase hex of the raw 32-byte Ed25519 public key
              = the iroh NodeId / EndpointId
```

Receipts are signed with the same key, so anyone with read access to the
database can check which node produced a receipt and that it is unchanged.

It needs the OpenSSL 3.x CLI and `psql`, and no Python packages.

## One key for the tunnel and the queue

`afo-iroh` reads only its own key format (a 64-hex seed), while `afo-node-auth`
reads that format, raw 32-byte seeds and PEM. To use one identity for both,
create the key with `afo-iroh`:

```sh
afo-iroh keygen --key-file worker.key
afo-node-auth node-id --key worker.key    # prints the same NodeId
```

`afo-node-auth keygen --out worker.pem` creates a PEM key for workers that do
not use a tunnel. Both commands create the file with mode `0600`.

## Running a worker over an `afo-iroh` tunnel

```sh
# Database host: admit only known workers to the loopback PostgreSQL port.
afo-iroh serve --target 127.0.0.1:5432 --allow <worker-node-id> --key-file db.key

# Worker host: expose the tunnel on loopback.
afo-iroh dial --to <db-node-id-or-ticket> --listen 127.0.0.1:6432 --key-file worker.key

export AFO_PG_DSN='postgresql://afo_worker@127.0.0.1:6432/afo'
afo-node-auth pg-init      # once, with a role that may alter the schema
afo-node-auth pg-register --key worker.key --cap x86_64-linux --ram-mb 8192
afo-node-auth pg-worker --key worker.key --cwd . --osc7501
afo-node-auth pg-verify --id <work-unit-id>
```

`pg-verify` prints a JSON verdict and exits 0 if valid, 1 if the receipt is
invalid, unsigned or missing, and 2 if it could not check.

`pg-register` doubles as a signed heartbeat: each run updates
`nodes.heartbeat_at` and appends a signed `node_registered` event.

## Signed format

The signature covers `afo-node-auth:v1:<kind>\n` followed by canonical JSON
(sorted keys, no whitespace, UTF-8). Floats are normalized the way `jsonb`
normalizes them, so a receipt still verifies after a round trip through
PostgreSQL. The `kind` prefix stops a signature made for one purpose from being
reused for another.

| Kind | Payload | Stored in |
| --- | --- | --- |
| `node_registered` | capabilities, capacity, meta, `issued_at` | full envelope in `work_unit_events.payload_json` |
| `work_unit_receipt` | `work_unit_id`, `fencing_token`, `receipt` | envelope without its payload in `work_units.receipt_signature` |

Receipt payloads are not stored twice. Verification rebuilds them from the
current `work_unit_id`, `fencing_token` and `receipt_json` columns, so changing
any of them, `node_id` or the final `status` makes verification fail.

`complete_signed` commits in one statement that requires the signer to be the
current lease holder. It raises `NodeAuthError` when another node holds the
lease, and returns `False` when the lease is stale or already finished.

## What this does not protect against

- **Direct SQL writes.** PostgreSQL cannot check Ed25519 signatures itself, so
  the lease-holder check runs in SQL issued by the client. A role with raw
  write access can still change rows, register its own key, or re-sign a receipt
  as itself. Changes to a signed receipt are detected by `pg-verify`, but
  consumers must run it and compare the reported `node_id` with the nodes they
  trust. Limit who can connect with `--allow` and PostgreSQL roles.
- **Tunnel and SQL identity are not linked.** PostgreSQL does not see which
  NodeId opened the tunnel. `--allow` decides who may connect; the signature
  shows who produced a receipt.
- **Unsigned workers.** `afo-exec-block pg-worker` still works and can complete
  Work Units. Its receipts are reported as unsigned.
- **A dishonest node.** A valid signature proves who reported a result, not that
  the result is true.
