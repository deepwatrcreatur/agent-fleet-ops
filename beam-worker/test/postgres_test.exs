defmodule AfoBeam.PostgresTest do
  @moduledoc "Integration tests against a temporary PostgreSQL server on a Unix socket."
  use ExUnit.Case
  import AfoBeam.TestHelpers
  import ExUnit.CaptureIO
  alias AfoBeam.{CLI, Postgres, Worker}

  @tools ["initdb", "pg_ctl", "psql"]
  unless Enum.all?(@tools, &System.find_executable/1) do
    @moduletag skip: "PostgreSQL binaries (#{Enum.join(@tools, "/")}) not in PATH"
  end

  @moduletag :tmp_dir
  @moduletag :capture_log
  @ping %{"id" => "ping", "kind" => "beam_eval", "op" => "ping"}

  setup_all do
    # Unix socket paths are limited to about 104 bytes, so tmp_dir would be too long.
    base = Path.join(System.tmp_dir!(), "afopg-#{System.unique_integer([:positive])}-#{System.pid()}")
    File.mkdir!(base)
    data = Path.join(base, "data")

    on_exit(fn ->
      System.cmd("pg_ctl", ["-D", data, "-m", "immediate", "stop"], stderr_to_stdout: true)
      File.rm_rf!(base)
    end)

    {_, 0} =
      System.cmd("initdb", ["-D", data, "-A", "trust", "--no-locale", "-E", "UTF8"], stderr_to_stdout: true)

    start = ["-D", data, "-l", Path.join(base, "pg.log"), "-o", "-k #{base} -h ''", "-w", "start"]
    {_, 0} = System.cmd("pg_ctl", start, stderr_to_stdout: true)

    pg = "postgresql:///postgres?host=#{base}"
    Postgres.query(pg, File.read!(Path.expand("../../sql/work_units.sql", __DIR__)))
    %{pg: pg}
  end

  setup %{pg: pg} do
    Postgres.query(pg, "DELETE FROM work_units; DELETE FROM nodes;")
    :ok
  end

  defp beam_node(id, caps \\ ["beam"], slots \\ 1) do
    %{node_id: id, capabilities: caps, free_ram_mb: 512, max_slots: slots}
  end

  defp enqueue(pg, id, steps \\ [@ping], extra \\ %{}) do
    Postgres.enqueue(pg, spec(steps, Map.merge(%{"work_unit_id" => id, "required_caps" => ["beam"]}, extra)))
  end

  defp start_worker(ctx, opts \\ []) do
    defaults = [
      pg: ctx.pg,
      node: beam_node("node-beam"),
      cwd: ctx.tmp_dir,
      log_dir: Path.join(ctx.tmp_dir, "logs")
    ]

    start_tree(Keyword.merge(defaults, opts))
  end

  defp json(pg, sql), do: JSON.decode!(Postgres.query(pg, sql))
  defp unit(pg, id), do: json(pg, "SELECT to_json(w) FROM work_units w WHERE work_unit_id = '#{id}'")
  defp slots(pg, id), do: Postgres.query(pg, "SELECT active_slots FROM nodes WHERE node_id = '#{id}'")

  defp events(pg, id) do
    json(pg, """
    SELECT json_agg(json_build_array(event_type, fencing_token, node_id) ORDER BY event_id)
    FROM work_unit_events WHERE work_unit_id = '#{id}'
    """)
  end

  # What `afo-exec-block pg-reclaim` does for one unit whose lease has expired.
  defp reclaim(pg, id) do
    Postgres.query(pg, """
    UPDATE nodes n SET active_slots = active_slots - 1
      FROM work_units w WHERE w.work_unit_id = '#{id}' AND n.node_id = w.node_id;
    UPDATE work_units SET status = 'queued', node_id = NULL, lease_until = NULL WHERE work_unit_id = '#{id}';
    """)
  end

  test "claims only beam units, commits a fenced jsonb receipt and audits it", ctx do
    pg = ctx.pg
    Postgres.register_node(pg, beam_node("node-beam", ["beam", "wasm-component"]))
    Postgres.register_node(pg, beam_node("node-wasm", ["wasm-component"]))

    # The wasm unit is older, and node-beam has the capability for it.
    Postgres.query(pg, """
    INSERT INTO work_units (work_unit_id, task_ref, status, runtime, required_caps, spec_json, created_at)
    VALUES ('wu-wasm', 'afo-t', 'queued', 'wasm', '{wasm-component}', '{}', now() - interval '1 hour')
    """)

    enqueue(pg, "wu-beam", [@ping], %{"task_ref" => "afo-1bn"})
    assert Postgres.claim_next(pg, "node-wasm") == nil

    {_, worker, _} = start_worker(ctx, block_ref: "block:b")
    assert {:ok, outcome} = Worker.run_once(worker)

    assert %{"committed" => true, "fencing_token" => 1, "node_id" => "node-beam", "receipt" => receipt} =
             outcome

    assert Worker.run_once(worker) == :idle

    row = unit(pg, "wu-beam")

    assert %{"status" => "succeeded", "fencing_token" => 1, "node_id" => "node-beam", "lease_until" => nil} =
             row

    assert row["receipt_json"] == receipt
    assert %{"task_ref" => "afo-1bn", "block_ref" => "block:b", "steps" => [%{"summary" => "pong"}]} = receipt

    assert Postgres.query(
             pg,
             "SELECT jsonb_typeof(receipt_json) FROM work_units WHERE work_unit_id = 'wu-beam'"
           ) == "object"

    assert %{"status" => "queued", "fencing_token" => 0} = unit(pg, "wu-wasm")
    assert slots(pg, "node-beam") == "0"

    assert events(pg, "wu-beam") == [
             ["queued", 0, nil],
             ["leased", 1, "node-beam"],
             ["succeeded", 1, "node-beam"]
           ]
  end

  test "stale fencing tokens are rejected without side effects", %{pg: pg} do
    Postgres.register_node(pg, beam_node("n"))
    enqueue(pg, "wu")
    assert %{fencing_token: 1} = Postgres.claim_next(pg, "n")
    for token <- [0, 2], do: refute(Postgres.complete(pg, "wu", token, %{"status" => "succeeded"}))

    reclaim(pg, "wu")
    assert %{fencing_token: 2} = Postgres.claim_next(pg, "n")
    refute Postgres.complete(pg, "wu", 1, %{"status" => "succeeded"})
    assert %{"status" => "leased", "receipt_json" => nil} = unit(pg, "wu")
    assert slots(pg, "n") == "1"

    assert Postgres.complete(pg, "wu", 2, %{"status" => "failed"})
    refute Postgres.complete(pg, "wu", 2, %{"status" => "succeeded"})
    assert %{"status" => "failed"} = unit(pg, "wu")
    assert List.last(events(pg, "wu")) == ["failed", 2, "n"]
  end

  test "claims respect capabilities, RAM and slots", %{pg: pg} do
    Postgres.register_node(pg, beam_node("n"))
    enqueue(pg, "needs-gpu", [@ping], %{"required_caps" => ["beam", "gpu"]})
    enqueue(pg, "needs-ram", [@ping], %{"min_ram_mb" => 513})
    assert Postgres.claim_next(pg, "n") == nil

    enqueue(pg, "a")
    enqueue(pg, "b")
    assert %{work_unit_id: "a"} = Postgres.claim_next(pg, "n")
    assert Postgres.claim_next(pg, "n") == nil
  end

  test "concurrent claims never lease a unit twice", %{pg: pg} do
    for i <- 1..4, do: Postgres.register_node(pg, beam_node("n#{i}", ["beam"], 2))
    for i <- 1..6, do: enqueue(pg, "wu-#{i}")

    claimed =
      1..12
      |> Task.async_stream(&Postgres.claim_next(pg, "n#{rem(&1, 4) + 1}"),
        max_concurrency: 12,
        timeout: 30_000
      )
      |> Enum.flat_map(fn {:ok, lease} -> if lease, do: [lease.work_unit_id], else: [] end)

    assert claimed == Enum.uniq(claimed)

    leased =
      Postgres.query(pg, "SELECT count(*) FROM work_units WHERE status = 'leased' AND fencing_token = 1")

    assert leased == to_string(length(claimed))
    assert Postgres.query(pg, "SELECT sum(active_slots) FROM nodes") == leased
  end

  test "text survives quoting", %{pg: pg} do
    text = "$$ $afo_$ ' \\ \n :var \\q ünï"
    Postgres.register_node(pg, Map.put(beam_node(text, [text, "b,{}"]), :meta, %{text => text}))
    row = json(pg, "SELECT to_json(n) FROM nodes n")
    assert %{"node_id" => ^text, "capabilities" => [^text, "b,{}"], "meta_json" => %{^text => ^text}} = row
  end

  test "a crash is committed as a failure and not retried", ctx do
    enqueue(ctx.pg, "wu", [@ping, %{"id" => "boom", "kind" => "beam_eval", "op" => "crash"}])
    {_, worker, _} = start_worker(ctx)
    pid = Process.whereis(worker)

    assert {:ok, %{"committed" => true, "receipt" => %{"status" => "failed"}}} = Worker.run_once(worker)
    assert Process.whereis(worker) == pid

    assert %{"status" => "failed", "receipt_json" => %{"steps" => [_, %{"exit_code" => 134}]}} =
             unit(ctx.pg, "wu")

    assert slots(ctx.pg, "node-beam") == "0"
    assert Worker.run_once(worker) == :idle
  end

  test "a killed unit keeps its lease until the control plane reclaims it", ctx do
    enqueue(ctx.pg, "wu", [%{"id" => "boom", "kind" => "beam_eval", "op" => "crash", "mode" => "kill"}])
    {_, worker, _} = start_worker(ctx)

    assert {:ok, %{"status" => "abandoned", "committed" => false}} = Worker.run_once(worker)
    assert %{"status" => "leased", "receipt_json" => nil, "fencing_token" => 1} = unit(ctx.pg, "wu")
    assert Worker.run_once(worker) == :idle

    reclaim(ctx.pg, "wu")
    assert {:ok, %{"fencing_token" => 2}} = Worker.run_once(worker)
  end

  test "a unit is stopped when its lease runs out", ctx do
    enqueue(ctx.pg, "wu", [%{"id" => "slow", "kind" => "exec", "cmd" => ["sleep", "60"]}])
    {_, worker, tasks} = start_worker(ctx, lease_seconds: 1)

    assert {:ok, %{"status" => "abandoned", "error" => "lease expired" <> _}} = Worker.run_once(worker)
    assert Task.Supervisor.children(tasks) == []
    assert %{"status" => "leased"} = unit(ctx.pg, "wu")
  end

  test "an invalid queued spec fails instead of blocking its slot", ctx do
    enqueue(ctx.pg, "wu")
    Postgres.query(ctx.pg, "UPDATE work_units SET spec_json = '{\"runtime\": \"beam\"}'")
    {_, worker, _} = start_worker(ctx)
    assert {:ok, %{"committed" => true, "receipt" => receipt}} = Worker.run_once(worker)

    assert %{"work_unit_id" => "wu", "status" => "failed", "steps" => [%{"summary" => "rejected: " <> _}]} =
             receipt

    assert slots(ctx.pg, "node-beam") == "0"
  end

  test "a polling worker drains the queue and keeps an existing registration", ctx do
    test = self()
    Postgres.register_node(ctx.pg, beam_node("node-beam", ["beam", "extra"], 3))
    for i <- 1..3, do: enqueue(ctx.pg, "wu-#{i}")
    start_worker(ctx, poll_ms: 20, on_result: &send(test, {:outcome, &1}))

    for i <- 1..3 do
      id = "wu-#{i}"
      assert_receive {:outcome, %{"committed" => true, "receipt" => %{"work_unit_id" => ^id}}}, 5000
    end

    enqueue(ctx.pg, "wu-4")
    assert_receive {:outcome, %{"receipt" => %{"work_unit_id" => "wu-4"}}}, 5000

    assert %{"capabilities" => ["beam", "extra"], "max_slots" => 3} =
             json(ctx.pg, "SELECT to_json(n) FROM nodes n")
  end

  test "a database error is reported and the worker survives", ctx do
    {_, worker, _} = start_worker(ctx, pg: "postgresql:///postgres?host=/nonexistent")
    pid = Process.whereis(worker)
    assert {:error, message} = Worker.run_once(worker)
    assert message =~ "/nonexistent"
    assert Process.whereis(worker) == pid
  end

  test "the CLI enqueues a spec and runs it", ctx do
    path = Path.join(ctx.tmp_dir, "wu.json")
    File.write!(path, JSON.encode!(%{"work_unit_id" => "wu-cli", "runtime" => "beam", "steps" => [@ping]}))
    config = %{"dsn" => ctx.pg, "spec" => path}

    output = capture_io(fn -> assert CLI.run(Map.put(config, "command", "pg-enqueue")) == 0 end)
    assert %{"status" => "queued", "work_unit_id" => "wu-cli"} = JSON.decode!(output)

    config =
      Map.merge(config, %{
        "command" => "pg-worker",
        "node" => "cli",
        "once" => true,
        "cwd" => ctx.tmp_dir,
        "log_dir" => ctx.tmp_dir,
        "lease_seconds" => 60
      })

    # The tree is linked to the calling process, so give each run its own.
    run = fn ->
      Task.await(Task.async(fn -> capture_io(fn -> assert CLI.run(config) == 0 end) end), 30_000)
    end

    assert %{"committed" => true, "fencing_token" => 1} = JSON.decode!(run.())
    assert eventually(fn -> Process.whereis(AfoBeam.Supervisor) == nil end)
    assert %{"status" => "idle"} = JSON.decode!(run.())
  end
end
