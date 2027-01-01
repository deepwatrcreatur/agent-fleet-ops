defmodule AfoBeam.Postgres do
  @moduledoc """
  The control plane's queries, sent over pgwire by `psql` as in `afo/backends/postgres.py`.

  `pg` is any DSN that `psql` accepts. Functions raise `AfoBeam.Postgres.Error` if a query fails.
  """
  alias AfoBeam.{OsCmd, Spec}

  defmodule Error do
    defexception [:message]
  end

  @timeout_ms 30_000

  @doc """
  Inserts or replaces a node: `%{node_id:, capabilities:, free_ram_mb:, max_slots:}`, optionally with
  `meta:`. Keeps its `active_slots`.
  """
  def register_node(pg, node) do
    insert_node(pg, node, """
    DO UPDATE SET
      capabilities = EXCLUDED.capabilities,
      free_ram_mb  = EXCLUDED.free_ram_mb,
      max_slots    = EXCLUDED.max_slots,
      heartbeat_at = now(),
      meta_json    = EXCLUDED.meta_json
    """)
  end

  @doc "Registers a node unless it exists; otherwise only refreshes its heartbeat."
  def ensure_node(pg, node), do: insert_node(pg, node, "DO UPDATE SET heartbeat_at = now()")

  defp insert_node(pg, node, on_conflict) do
    query(pg, """
    INSERT INTO nodes (node_id, capabilities, free_ram_mb, max_slots, heartbeat_at, meta_json)
    VALUES (
      #{quote_text(node.node_id)},
      #{text_array(node.capabilities)},
      #{int(node.free_ram_mb)},
      #{int(node.max_slots)},
      now(),
      #{jsonb(node[:meta] || %{})}
    )
    ON CONFLICT (node_id) #{on_conflict};
    """)

    :ok
  end

  @doc "Queues a parsed spec."
  def enqueue(pg, %Spec{} = spec) do
    id = quote_text(spec.work_unit_id)

    query(pg, """
    BEGIN;
    INSERT INTO work_units (
      work_unit_id, task_ref, status, runtime, required_caps, min_ram_mb, recovery_class, spec_json
    )
    VALUES (
      #{id}, #{quote_text(spec.task_ref)}, 'queued', 'beam', #{text_array(spec.required_caps)},
      #{int(spec.min_ram_mb)}, #{quote_text(spec.recovery_class)}, #{jsonb(spec.raw)}
    );
    INSERT INTO work_unit_events (work_unit_id, fencing_token, event_type, payload_json)
    VALUES (#{id}, 0, 'queued', #{jsonb(%{"runtime" => "beam", "required_caps" => spec.required_caps})});
    COMMIT;
    """)

    :ok
  end

  @doc """
  Atomically claims the oldest queued `beam` Work Unit that the node has the capabilities, RAM and a
  free slot for. Returns nil or `%{work_unit_id:, task_ref:, fencing_token:, spec:}`, with the spec
  as unvalidated JSON.
  """
  def claim_next(pg, node_id, opts \\ []) do
    node = quote_text(node_id)
    seconds = int(opts[:lease_seconds] || 300)

    sql = """
    WITH locked_node AS (
      SELECT node_id, capabilities, free_ram_mb, active_slots, max_slots
      FROM nodes
      WHERE node_id = #{node}
      FOR UPDATE
    ),
    candidate AS (
      SELECT w.work_unit_id
      FROM work_units w
      JOIN locked_node n ON true
      WHERE w.status = 'queued'
        AND w.runtime = 'beam'
        AND w.required_caps <@ n.capabilities
        AND w.min_ram_mb <= n.free_ram_mb
        AND n.active_slots < n.max_slots
      ORDER BY w.created_at, w.work_unit_id
      FOR UPDATE OF w SKIP LOCKED
      LIMIT 1
    ),
    claimed AS (
      UPDATE work_units w
      SET status        = 'leased',
          node_id       = #{node},
          lease_until   = now() + make_interval(secs => #{seconds}),
          fencing_token = w.fencing_token + 1,
          updated_at    = now()
      FROM candidate c
      WHERE w.work_unit_id = c.work_unit_id
      RETURNING w.work_unit_id, w.task_ref, w.fencing_token, w.spec_json
    ),
    bump_slot AS (
      UPDATE nodes
      SET active_slots = active_slots + 1,
          heartbeat_at = now()
      WHERE node_id = #{node}
        AND EXISTS (SELECT 1 FROM claimed)
    ),
    audit AS (
      INSERT INTO work_unit_events (work_unit_id, fencing_token, node_id, event_type, payload_json)
      SELECT work_unit_id, fencing_token, #{node}, 'leased', jsonb_build_object('lease_seconds', #{seconds})
      FROM claimed
    )
    SELECT json_build_object(
      'work_unit_id', work_unit_id,
      'task_ref', task_ref,
      'fencing_token', fencing_token,
      'spec_json', spec_json
    )::text
    FROM claimed;
    """

    case query(pg, sql) do
      "" ->
        nil

      json ->
        row = JSON.decode!(json)

        %{
          work_unit_id: row["work_unit_id"],
          task_ref: row["task_ref"],
          fencing_token: row["fencing_token"],
          spec: row["spec_json"]
        }
    end
  end

  @doc """
  Stores a receipt and frees the node's slot, if `fencing_token` still owns the lease. Returns
  whether it did.
  """
  def complete(pg, work_unit_id, fencing_token, receipt) do
    status = if receipt["status"] == "succeeded", do: "succeeded", else: "failed"

    sql = """
    WITH updated AS (
      UPDATE work_units
      SET status       = '#{status}',
          receipt_json = #{jsonb(receipt)},
          lease_until  = NULL,
          updated_at   = now()
      WHERE work_unit_id = #{quote_text(work_unit_id)}
        AND fencing_token = #{int(fencing_token)}
        AND status IN ('leased', 'running')
      RETURNING work_unit_id, node_id, fencing_token
    ),
    release_slot AS (
      UPDATE nodes n
      SET active_slots = GREATEST(0, n.active_slots - 1),
          heartbeat_at = now()
      FROM updated u
      WHERE n.node_id = u.node_id
    ),
    audit AS (
      INSERT INTO work_unit_events (work_unit_id, fencing_token, node_id, event_type, payload_json)
      SELECT work_unit_id, fencing_token, node_id, '#{status}', #{jsonb(%{"status" => status})}
      FROM updated
    )
    SELECT count(*) FROM updated;
    """

    query(pg, sql) == "1"
  end

  @doc "Runs SQL and returns psql's unaligned, tuples-only output."
  def query(pg, sql) do
    # SQL goes through a private file: arguments are limited in size and visible to other users.
    dir = Path.join(System.tmp_dir!(), "afo-beam-" <> random_hex(8))
    File.mkdir!(dir)

    try do
      File.chmod!(dir, 0o700)
      [stdin, stdout, stderr] = for name <- ["in", "out", "err"], do: Path.join(dir, name)
      File.write!(stdin, sql)
      argv = ["psql", pg, "-X", "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A"]

      opts = [
        stdin: stdin,
        stdout: stdout,
        stderr: stderr,
        env: [{"PGCLIENTENCODING", "UTF8"}],
        timeout_ms: @timeout_ms
      ]

      case OsCmd.run(argv, opts) do
        {:exit, 0} ->
          String.trim(File.read!(stdout))

        {:exit, code} ->
          message = stderr |> File.read!() |> String.replace_invalid() |> String.trim()
          raise Error, message: if(message == "", do: "psql exited with code #{code}", else: message)

        :timeout ->
          raise Error, message: "psql timed out after #{div(@timeout_ms, 1000)}s"
      end
    after
      File.rm_rf(dir)
    end
  end

  @doc "Quotes any text as a literal, using a random dollar-quote tag that does not occur in it."
  def quote_text(text) when is_binary(text) do
    delimiter = "$afo_#{random_hex(6)}$"
    if String.contains?(text, delimiter), do: quote_text(text), else: delimiter <> text <> delimiter
  end

  defp jsonb(value), do: quote_text(JSON.encode!(value)) <> "::jsonb"
  defp text_array(items), do: "ARRAY[" <> Enum.map_join(items, ", ", &quote_text/1) <> "]::text[]"
  defp int(value) when is_integer(value), do: Integer.to_string(value)
  defp random_hex(bytes), do: Base.encode16(:crypto.strong_rand_bytes(bytes), case: :lower)
end
