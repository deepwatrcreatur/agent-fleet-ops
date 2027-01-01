defmodule AfoBeam.Runner do
  @moduledoc """
  Runs the steps of a spec and builds a receipt in the format of `afo/work_units.py`.

  Step output goes to a log file; the receipt has only its reference, SHA-256 and a one-line summary.
  Crashes are not caught here: they end the calling task, and `AfoBeam.Worker` records them.
  """
  alias AfoBeam.{OsCmd, Osc}

  @tail_lines 8
  @max_summary 240
  @max_hits 10

  @doc """
  Runs a parsed spec and returns its receipt.

  Options: `:cwd`, `:log_dir` (required), `:block_ref`, `:osc` (device), and `:notify`, a function
  that is passed `{:started, {step, monotonic_ms}}` and `{:finished, step_receipt}`.
  """
  def execute(spec, opts) do
    started = now_ms()
    cwd = Path.expand(Keyword.fetch!(opts, :cwd))
    log_dir = Path.expand(Keyword.fetch!(opts, :log_dir))
    File.mkdir_p!(log_dir)
    notify = opts[:notify] || fn _ -> :ok end
    total = length(spec.steps)
    ctx = %{spec: spec, cwd: cwd, log_dir: log_dir, block_ref: opts[:block_ref]}
    emit = fn state, msg, extra -> Osc.emit(opts[:osc], state, msg, osc_fields(spec) ++ extra) end
    emit.("working", "starting #{spec.work_unit_id}", progress: 0)

    {receipts, _logs, ok?} =
      spec.steps
      |> Enum.with_index()
      |> Enum.reduce_while({[], [], true}, fn {step, index}, {receipts, logs, ok?} ->
        emit.("working", "step #{index + 1}/#{total}: #{step.id}", progress: div(index * 100, total))
        step_started = now_ms()
        notify.({:started, {step, step_started}})
        {exit_code, result, log} = run_step(step, ctx, Enum.reverse(logs))

        receipt =
          Map.merge(result, %{
            "id" => step.id,
            "kind" => step.kind,
            "status" => if(exit_code == 0, do: "passed", else: "failed"),
            "exit_code" => exit_code,
            "duration_ms" => now_ms() - step_started
          })

        notify.({:finished, receipt})
        logs = if log, do: [log | logs], else: logs
        acc = {[receipt | receipts], logs, ok? and exit_code == 0}
        if exit_code == 0 or step.continue_on_error, do: {:cont, acc}, else: {:halt, acc}
      end)

    duration = now_ms() - started
    status = if ok?, do: "succeeded", else: "failed"
    message = "#{status} (#{length(receipts)}/#{total} steps, #{duration}ms)"
    if ok?, do: emit.("done", message, progress: 100), else: emit.("error", message, [])

    receipt = receipt(spec, status, duration, Enum.reverse(receipts), opts[:block_ref])

    case artifacts(spec.artifacts, cwd) do
      [] -> receipt
      artifacts -> Map.put(receipt, "artifacts", artifacts)
    end
  end

  @doc "Builds a receipt from finished step receipts."
  def receipt(spec, status, duration_ms, steps, block_ref) do
    receipt = %{
      "work_unit_id" => spec.work_unit_id,
      "task_ref" => spec.task_ref,
      "status" => status,
      "duration_ms" => duration_ms,
      "steps" => steps
    }

    if block_ref, do: Map.put(receipt, "block_ref", block_ref), else: receipt
  end

  @doc "Makes text a single short line without control characters (`jsonb` cannot store NUL)."
  def summarize(text), do: text |> Osc.clean() |> Osc.shorten(@max_summary)

  def osc_fields(spec) do
    [title: "#{spec.task_ref} (beam)", id: Osc.record_id(spec.work_unit_id)]
  end

  # Each step returns {exit_code, receipt fields, log path or nil}.

  defp run_step(%{kind: "exec"} = step, ctx, _logs) do
    log = log_path(step, ctx)
    # A spec from the queue has no business with the control plane's credentials.
    env = Map.put_new(step.env, "AFO_PG_DSN", nil)
    result = OsCmd.run(step.cmd, stdout: log, cd: ctx.cwd, env: env, timeout_ms: step.timeout_s * 1000)

    case result do
      {:exit, code} ->
        {code, log_fields(step, ctx, log, &output_summary(&1, code)), log}

      :timeout ->
        message = "timed out after #{step.timeout_s}s"
        File.write!(log, "\n[afo-beam-worker] #{message}\n", [:append])
        {124, log_fields(step, ctx, log, fn _ -> message end), log}
    end
  end

  defp run_step(%{kind: "policy"} = step, ctx, logs) do
    files = if step.paths == [], do: logs, else: Enum.flat_map(step.paths, &files(Path.expand(&1, ctx.cwd)))

    hits =
      files
      |> Stream.flat_map(fn path ->
        label = label(path, ctx.cwd)
        path |> matches(step.regex) |> Enum.map(&"#{label}:#{&1}")
      end)
      |> Enum.take(@max_hits)

    # Only locations: the matched text may be a secret.
    case hits do
      [] ->
        {0, %{"summary" => "policy clean (#{length(files)} file(s) scanned)"}, nil}

      hits ->
        summary = "policy denied pattern matched at " <> Enum.join(Enum.take(hits, 5), ", ")
        {1, %{"summary" => summarize(summary)}, nil}
    end
  end

  defp run_step(step, ctx, _logs) do
    {code, output, summary} = check_expected(step, beam_op(step))
    log = log_path(step, ctx)
    File.write!(log, [output, "\n"])
    {code, log_fields(step, ctx, log, fn _ -> summarize(summary) end), log}
  end

  # Each operation returns {:ok, value, summary} or {:error, message}.

  defp beam_op(%{op: "ping"}), do: {:ok, "pong", "pong"}

  defp beam_op(%{op: "json_transform"} = step) do
    with {:ok, value} <- dig(step.input, step.path),
         {:ok, value} <- pick(value, step.pick) do
      {:ok, value, IO.iodata_to_binary(canonical_json(value))}
    end
  end

  defp beam_op(%{op: "fanout_map"} = step) do
    # One process per item. They are linked to this task, so they cannot outlive it.
    results =
      step.items
      |> Task.async_stream(
        fn item ->
          if step.delay_ms > 0, do: Process.sleep(step.delay_ms)
          apply_fn(step.fn, item)
        end,
        max_concurrency: step.max_concurrency,
        ordered: true,
        timeout: :infinity
      )
      |> Enum.map(fn {:ok, result} -> result end)

    {:ok, results,
     "mapped #{length(results)} item(s) with #{step.fn}, max_concurrency=#{step.max_concurrency}"}
  end

  defp beam_op(%{op: "crash", mode: "raise"}), do: raise("simulated Work Unit crash")
  defp beam_op(%{op: "crash", mode: "exit"}), do: exit(:simulated_crash)

  defp beam_op(%{op: "crash", mode: "kill"}) do
    Process.exit(self(), :kill)
    Process.sleep(:infinity)
  end

  defp check_expected(%{expect: {:ok, expected}}, {:ok, value, _summary}) when value != expected do
    {1, canonical_json(value), "result differs from 'expect'"}
  end

  defp check_expected(_step, {:ok, value, summary}), do: {0, canonical_json(value), summary}
  defp check_expected(_step, {:error, message}), do: {1, message, message}

  defp apply_fn("double", n), do: n * 2
  defp apply_fn("square", n), do: n * n
  defp apply_fn("length", text), do: String.length(text)
  defp apply_fn("sha256", text), do: sha256(text)
  defp apply_fn("upcase", text), do: String.upcase(text)

  defp dig(value, []), do: {:ok, value}
  defp dig(map, [key | rest]) when is_map(map) and is_map_key(map, key), do: dig(map[key], rest)

  defp dig(list, [index | rest]) when is_list(list) and is_integer(index) and index < length(list) do
    dig(Enum.at(list, index), rest)
  end

  defp dig(_value, [key | _]), do: {:error, "path not found at #{inspect(key)}"}

  defp pick(value, nil), do: {:ok, value}

  defp pick(map, keys) when is_map(map) do
    case Enum.reject(keys, &is_map_key(map, &1)) do
      [] -> {:ok, Map.take(map, keys)}
      missing -> {:error, "cannot pick missing keys #{inspect(missing)}"}
    end
  end

  defp pick(_value, _keys), do: {:error, "cannot pick keys from a non-object"}

  # JSON with sorted keys, so that equal values have equal hashes.
  defp canonical_json(map) when is_map(map) do
    pairs = for {key, value} <- Enum.sort(map), do: [JSON.encode!(key), ?:, canonical_json(value)]
    [?{, Enum.intersperse(pairs, ?,), ?}]
  end

  defp canonical_json(list) when is_list(list) do
    [?[, list |> Enum.map(&canonical_json/1) |> Enum.intersperse(?,), ?]]
  end

  defp canonical_json(value), do: JSON.encode!(value)

  defp log_path(step, ctx) do
    Path.join(ctx.log_dir, "#{safe_name(ctx.spec.work_unit_id)}-#{safe_name(step.id)}.log")
  end

  defp safe_name(text) do
    name = text |> String.replace(~r/[^A-Za-z0-9._-]+/, "_") |> String.trim_leading(".")
    if name == "", do: "step", else: name
  end

  defp log_fields(step, ctx, log, summary_fun) do
    data = File.read!(log)
    lines = lines(data)
    count = length(lines)
    ref = if ctx.block_ref, do: "#{ctx.block_ref}:#{step.id}", else: log
    range = if count > 0, do: "#L#{max(1, count - @tail_lines + 1)}-L#{count}", else: ""

    %{
      "summary" => summary_fun.(lines),
      "log_ref" => ref <> range,
      "log_sha256" => sha256(data),
      "log_lines" => count
    }
  end

  defp output_summary(lines, code) do
    case {Enum.reject(lines, &(String.trim(&1) == "")), code} do
      {[], 0} -> "ok (no output)"
      {[], code} -> "exited with code #{code} (no output)"
      {lines, 0} -> summarize(List.last(lines))
      {lines, _} -> lines |> Enum.take(-3) |> Enum.map_join(" | ", &String.trim/1) |> summarize()
    end
  end

  defp lines(data) do
    lines = data |> String.replace_invalid() |> String.split(["\r\n", "\n", "\r"])
    if List.last(lines) == "", do: Enum.drop(lines, -1), else: lines
  end

  # Line numbers that match, or 0 for a file that cannot be read.
  defp matches(path, regex) do
    case File.read(path) do
      {:ok, data} -> for {line, number} <- Enum.with_index(lines(data), 1), denied?(line, regex), do: number
      {:error, _} -> [0]
    end
  end

  # :re gives up on lines that need too much backtracking. Regex.match?/2 would report "no match",
  # but a policy must not pass because of that.
  defp denied?(line, regex) do
    :re.run(line, regex, [:report_errors, capture: :none]) != :nomatch
  end

  # Regular files at or below path, including symlinked files but not following symlinked directories.
  defp files(path) do
    if File.dir?(path), do: path |> walk() |> Enum.sort(), else: Enum.filter([path], &File.regular?/1)
  end

  defp walk(dir) do
    for name <- File.ls!(dir), path = Path.join(dir, name), file <- entry(path), do: file
  end

  defp entry(path) do
    case File.lstat!(path).type do
      :directory -> walk(path)
      _ -> if File.regular?(path), do: [path], else: []
    end
  end

  defp label(path, cwd) do
    relative = Path.relative_to(path, cwd)
    if Path.type(relative) == :absolute, do: Path.basename(path), else: relative
  end

  defp artifacts(paths, cwd) do
    for path <- paths, {:ok, data} <- [File.read(Path.expand(path, cwd))] do
      %{"path" => path, "bytes" => byte_size(data), "sha256" => sha256(data)}
    end
  end

  defp sha256(data), do: Base.encode16(:crypto.hash(:sha256, data), case: :lower)
  defp now_ms, do: System.monotonic_time(:millisecond)
end
