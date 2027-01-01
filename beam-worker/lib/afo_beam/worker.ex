defmodule AfoBeam.Worker do
  @moduledoc """
  Claims `runtime = "beam"` Work Units one at a time, runs each in a `:temporary` task, and commits
  its receipt under the lease's fencing token.

  How a task ends decides what is recorded:

    * it returns a receipt: the receipt is committed;
    * it crashes (an exception or an abnormal exit): a failed receipt is committed;
    * it is killed or shut down, or its lease runs out: nothing is committed. The outcome is unknown,
      so the lease is left to expire and the control plane decides whether to retry.
  """
  use GenServer
  require Logger
  alias AfoBeam.{Osc, Postgres, Runner, Spec}

  defstruct [
    :pg,
    :node,
    :cwd,
    :log_dir,
    :block_ref,
    :osc,
    :poll_ms,
    :on_result,
    :job,
    register: :if_missing,
    registered: false,
    lease_seconds: 300,
    task_supervisor: AfoBeam.TaskSupervisor
  ]

  @doc """
  Starts a worker.

    * `:cwd`, `:log_dir` - where steps run, and where their full logs go (required)
    * `:pg`, `:node` - DSN, and node map (see `AfoBeam.Postgres.register_node/2`); needed to claim work
    * `:register` - `:if_missing` (default) keeps an existing registration; `:always` replaces it
    * `:poll_ms`, `:on_result` - claim continuously, passing each outcome to the function;
      without `:poll_ms`, the worker only acts on `run_once/1` and `run_local/2`
    * `:lease_seconds`, `:block_ref`, `:osc` (device for OSC 7501 records), `:task_supervisor`, `:name`
  """
  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "Runs a parsed spec without a database and returns its receipt."
  def run_local(server \\ __MODULE__, %Spec{} = spec) do
    GenServer.call(server, {:run_local, spec}, :infinity)
  end

  @doc "Claims and runs at most one Work Unit. Returns `{:ok, outcome}`, `:idle` or `{:error, message}`."
  def run_once(server \\ __MODULE__), do: GenServer.call(server, :run_once, :infinity)

  @impl true
  def init(opts) do
    state = struct!(__MODULE__, opts)

    # If a previous worker crashed, nobody can commit the result of the task it left behind.
    for pid <- Task.Supervisor.children(state.task_supervisor) do
      Task.Supervisor.terminate_child(state.task_supervisor, pid)
    end

    if state.poll_ms, do: send(self(), :poll)
    {:ok, state}
  end

  @impl true
  def handle_call(_request, _from, %{job: job} = state) when job != nil do
    {:reply, {:error, "worker is busy"}, state}
  end

  def handle_call({:run_local, spec}, from, state) do
    {:noreply, start_job(state, spec, nil, from, now_ms())}
  end

  def handle_call(:run_once, from, state) do
    case claim_and_start(state, from) do
      {:started, state} -> {:noreply, state}
      {result, state} -> {:reply, result, state}
    end
  end

  @impl true
  def handle_info(:poll, %{job: nil} = state) do
    case claim_and_start(state, nil) do
      {:started, state} ->
        {:noreply, state}

      {result, state} ->
        with {:error, message} <- result, do: Logger.error("claim failed: #{message}")
        Process.send_after(self(), :poll, state.poll_ms)
        {:noreply, state}
    end
  end

  def handle_info({:step, id, event}, %{job: %{id: id} = job} = state) do
    job =
      case event do
        {:started, step} -> %{job | current: step}
        {:finished, receipt} -> %{job | current: nil, done: [receipt | job.done]}
      end

    {:noreply, %{state | job: job}}
  end

  def handle_info({ref, receipt}, %{job: %{task: %{ref: ref}}} = state) do
    Process.demonitor(ref, [:flush])
    {:noreply, commit(state, receipt)}
  end

  def handle_info({:DOWN, ref, :process, _pid, reason}, %{job: %{task: %{ref: ref}} = job} = state) do
    if job.lease && reason in [:killed, :shutdown] do
      {:noreply, abandon(state, "task was stopped (#{inspect(reason)})")}
    else
      receipt = crash_receipt(state, reason)
      emit_error(state, "failed (#{List.last(receipt["steps"])["summary"]})")
      {:noreply, commit(state, receipt)}
    end
  end

  def handle_info({:lease_expired, id}, %{job: %{id: id, task: task}} = state) do
    Process.demonitor(task.ref, [:flush])
    Task.Supervisor.terminate_child(state.task_supervisor, task.pid)
    {:noreply, abandon(state, "lease expired after #{state.lease_seconds}s")}
  end

  # Late messages from a job that has already ended.
  def handle_info(_message, state), do: {:noreply, state}

  defp claim_and_start(state, from) do
    # Measured from before the claim, so that the local deadline is never later than the real one.
    started = now_ms()

    case claim(state) do
      {:ok, nil, state} -> {:idle, state}
      {:ok, lease, state} -> start_lease(state, lease, from, started)
      {:error, message} -> {{:error, message}, state}
    end
  end

  defp claim(state) do
    unless state.registered do
      case state.register do
        :always -> Postgres.register_node(state.pg, state.node)
        :if_missing -> Postgres.ensure_node(state.pg, state.node)
      end
    end

    lease = Postgres.claim_next(state.pg, state.node.node_id, lease_seconds: state.lease_seconds)
    {:ok, lease, %{state | registered: true}}
  rescue
    error in Postgres.Error -> {:error, error.message}
  end

  defp start_lease(state, lease, from, started) do
    case Spec.parse(lease.spec) do
      {:ok, spec} ->
        {:started, start_job(state, spec, lease, from, started)}

      {:error, message} ->
        # Commit a failure, so that an invalid spec does not hold its lease and node slot.
        job = %{id: nil, lease: lease, from: from, timer: nil}
        {:started, commit(%{state | job: job}, rejected_receipt(state, lease, message))}
    end
  end

  defp start_job(state, spec, lease, from, started) do
    worker = self()
    id = make_ref()

    opts = [
      cwd: state.cwd,
      log_dir: state.log_dir,
      block_ref: state.block_ref,
      osc: state.osc,
      notify: &send(worker, {:step, id, &1})
    ]

    # Tasks started this way are always `restart: :temporary`. They are monitored but not linked, so
    # a crash arrives as a :DOWN message.
    task = Task.Supervisor.async_nolink(state.task_supervisor, Runner, :execute, [spec, opts])

    timer =
      if lease do
        deadline = started + state.lease_seconds * 1000
        Process.send_after(self(), {:lease_expired, id}, max(deadline, now_ms()), abs: true)
      end

    job = %{
      id: id,
      task: task,
      spec: spec,
      lease: lease,
      from: from,
      timer: timer,
      started: started,
      current: nil,
      done: []
    }

    %{state | job: job}
  end

  defp commit(%{job: %{lease: nil}} = state, receipt), do: finish(state, receipt)

  defp commit(%{job: %{lease: lease}} = state, receipt) do
    outcome = %{"node_id" => state.node.node_id, "fencing_token" => lease.fencing_token, "receipt" => receipt}

    result =
      try do
        committed = Postgres.complete(state.pg, lease.work_unit_id, lease.fencing_token, receipt)
        %{"committed" => committed}
      rescue
        error in Postgres.Error -> %{"committed" => false, "error" => error.message}
      end

    finish(state, Map.merge(outcome, result))
  end

  defp abandon(%{job: %{lease: lease}} = state, reason) do
    emit_error(state, "abandoned: #{reason}")

    finish(state, %{
      "status" => "abandoned",
      "work_unit_id" => lease.work_unit_id,
      "node_id" => state.node.node_id,
      "fencing_token" => lease.fencing_token,
      "committed" => false,
      "error" => reason
    })
  end

  defp finish(%{job: job} = state, outcome) do
    if job.timer, do: Process.cancel_timer(job.timer)

    cond do
      job.lease == nil ->
        GenServer.reply(job.from, outcome)

      job.from ->
        GenServer.reply(job.from, {:ok, outcome})

      true ->
        if state.on_result, do: state.on_result.(outcome)
        send(self(), :poll)
    end

    %{state | job: nil}
  end

  defp crash_receipt(%{job: job} = state, reason) do
    now = now_ms()
    {step, started} = job.current || {%{id: "work-unit", kind: "beam_eval"}, job.started}

    crashed = %{
      "id" => step.id,
      "kind" => step.kind,
      "status" => "failed",
      "exit_code" => 134,
      "duration_ms" => now - started,
      "summary" => Runner.summarize("crashed: " <> describe(reason))
    }

    Runner.receipt(job.spec, "failed", now - job.started, Enum.reverse([crashed | job.done]), state.block_ref)
  end

  defp rejected_receipt(state, lease, message) do
    step = %{
      "id" => "spec",
      "kind" => "beam_check",
      "status" => "failed",
      "exit_code" => 126,
      "duration_ms" => 0,
      "summary" => Runner.summarize("rejected: " <> message)
    }

    spec = %{work_unit_id: lease.work_unit_id, task_ref: lease.task_ref}
    Runner.receipt(spec, "failed", 0, [step], state.block_ref)
  end

  defp describe({error, stack}) when is_exception(error) and is_list(stack) do
    "(#{inspect(error.__struct__)}) #{Exception.message(error)}"
  end

  # Erlang errors arrive unwrapped, such as {:badarith, stacktrace}.
  defp describe({reason, [{_, _, _, _} | _] = stack}) do
    describe({Exception.normalize(:error, reason, stack), []})
  end

  defp describe(reason), do: "exit #{inspect(reason, limit: 10, printable_limit: 200)}"

  defp emit_error(%{osc: osc, job: job}, message) do
    Osc.emit(osc, "error", message, Runner.osc_fields(job.spec))
  end

  defp now_ms, do: System.monotonic_time(:millisecond)
end
