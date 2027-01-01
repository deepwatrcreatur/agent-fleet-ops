defmodule AfoBeam.CLI do
  @moduledoc """
  Runs one command for `bin/afo-beam-worker`, which parses the arguments and passes them as JSON.

  Results are JSON on stdout, one object per line. Everything else goes to stderr.
  """
  alias AfoBeam.{Postgres, Spec, Worker}

  def main([config]) do
    log_to_stderr()
    :io.setopts(:standard_io, encoding: :unicode)
    # By default, SIGTERM exits with status 0, as if an interrupted Work Unit had succeeded.
    {:ok, _} = System.trap_signal(:sigterm, fn -> System.halt(143) end)

    # Run in a monitored process, so that the end of the supervision tree becomes an exit code.
    {pid, ref} = spawn_monitor(fn -> exit({:status, run(JSON.decode!(config))}) end)

    receive do
      {:DOWN, ^ref, :process, ^pid, {:status, status}} ->
        halt(status)

      {:DOWN, ^ref, :process, ^pid, reason} ->
        IO.puts(:stderr, "afo-beam-worker: stopped: #{Exception.format_exit(reason)}")
        halt(2)
    end
  end

  # The default handler writes to stdout, and its device cannot be changed while it is installed.
  # Its filters must be kept: the ones that OTP adds otherwise drop the crash reports of tasks.
  defp log_to_stderr do
    {:ok, handler} = :logger.get_handler_config(:default)
    :ok = :logger.remove_handler(:default)
    handler = Map.take(handler, [:level, :filters, :filter_default, :formatter])
    :ok = :logger.add_handler(:default, :logger_std_h, Map.put(handler, :config, %{type: :standard_error}))
  end

  defp halt(status) do
    # Write out pending crash reports.
    :logger_std_h.filesync(:default)
    System.halt(status)
  end

  @doc "Runs a command and returns its exit status: 0 success, 1 failed Work Unit, 2 error."
  def run(config) do
    command(config["command"], config)
  rescue
    error in [Spec.Error, Postgres.Error, File.Error] ->
      IO.puts(:stderr, "afo-beam-worker: #{Exception.message(error)}")
      2
  end

  defp command("run", config) do
    spec = load_spec(config["spec"])
    {:ok, _} = AfoBeam.Supervisor.start_link(worker_opts(config))
    receipt = Worker.run_local(spec)
    print(receipt)
    if receipt["status"] == "succeeded", do: 0, else: 1
  end

  defp command("pg-enqueue", config) do
    spec = load_spec(config["spec"])
    Postgres.enqueue(config["dsn"], spec)
    print(%{"status" => "queued", "work_unit_id" => spec.work_unit_id, "runtime" => "beam"})
    0
  end

  defp command("pg-worker", %{"once" => true} = config) do
    {:ok, _} = AfoBeam.Supervisor.start_link(pg_opts(config))

    case Worker.run_once() do
      {:ok, outcome} ->
        print(outcome)
        if outcome["committed"] and outcome["receipt"]["status"] == "succeeded", do: 0, else: 1

      :idle ->
        print(%{"status" => "idle", "node_id" => config["node"]})
        0

      {:error, message} ->
        raise Postgres.Error, message: message
    end
  end

  defp command("pg-worker", config) do
    opts = [poll_ms: max(1, round(config["poll_seconds"] * 1000)), on_result: &print/1]
    {:ok, _} = AfoBeam.Supervisor.start_link(opts ++ pg_opts(config))
    Process.sleep(:infinity)
  end

  defp worker_opts(config) do
    [
      cwd: config["cwd"],
      log_dir: config["log_dir"],
      block_ref: config["block_ref"],
      osc: if(config["osc7501"], do: :standard_error)
    ]
  end

  defp pg_opts(config) do
    flags = [config["cap"], config["ram_mb"], config["max_slots"]]

    node = %{
      node_id: config["node"],
      capabilities: config["cap"] || ["beam"],
      free_ram_mb: config["ram_mb"] || 512,
      max_slots: config["max_slots"] || 1
    }

    worker_opts(config) ++
      [
        pg: config["dsn"],
        node: node,
        register: if(Enum.any?(flags), do: :always, else: :if_missing),
        lease_seconds: config["lease_seconds"]
      ]
  end

  defp load_spec(path) do
    case JSON.decode(File.read!(path)) do
      {:ok, data} -> Spec.parse!(data)
      {:error, reason} -> raise Spec.Error, message: "invalid JSON in #{path}: #{inspect(reason)}"
    end
  end

  defp print(data), do: IO.puts(JSON.encode!(data))
end
