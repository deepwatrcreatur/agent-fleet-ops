defmodule AfoBeam.Supervisor do
  @moduledoc """
  The worker's supervision tree.

      AfoBeam.Supervisor (rest_for_one)
      ├── AfoBeam.TaskSupervisor   permanent
      │   └── Work Unit task       :temporary
      └── AfoBeam.Worker           permanent

  OTP restarts the infrastructure, but never a Work Unit: its effects may not be idempotent, so
  only the PostgreSQL control plane may decide to retry it, under a new fencing token.
  """
  use Supervisor

  @doc "Starts the tree. Options are those of `AfoBeam.Worker`, plus `:supervisor_name`."
  def start_link(opts) do
    {name, opts} = Keyword.pop(opts, :supervisor_name, __MODULE__)
    Supervisor.start_link(__MODULE__, opts, name: name)
  end

  @impl true
  def init(opts) do
    opts = Keyword.put_new(opts, :task_supervisor, AfoBeam.TaskSupervisor)

    Supervisor.init(
      [{Task.Supervisor, name: opts[:task_supervisor]}, {AfoBeam.Worker, opts}],
      strategy: :rest_for_one
    )
  end
end
