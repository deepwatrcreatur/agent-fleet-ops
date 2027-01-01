defmodule AfoBeam.TestHelpers do
  @moduledoc false
  alias AfoBeam.Spec

  def spec(steps, extra \\ %{}) do
    Spec.parse!(Map.merge(%{"work_unit_id" => "wu-1", "runtime" => "beam", "steps" => steps}, extra))
  end

  @doc "Starts a supervision tree for one test and returns {supervisor, worker, task supervisor}."
  def start_tree(opts) do
    id = System.unique_integer([:positive])
    [sup, worker, tasks] = for name <- ["sup", "worker", "tasks"], do: :"#{name}_#{id}"
    opts = [supervisor_name: sup, name: worker, task_supervisor: tasks] ++ opts
    ExUnit.Callbacks.start_supervised!({AfoBeam.Supervisor, opts})
    {sup, worker, tasks}
  end

  def eventually(fun, tries \\ 200) do
    cond do
      result = fun.() -> result
      tries == 0 -> raise "condition not met in time"
      true -> Process.sleep(20) && eventually(fun, tries - 1)
    end
  end

  @doc "Whether an OS process exists and is not a zombie."
  def os_alive?(pid) do
    case File.read("/proc/#{pid}/stat") do
      {:ok, stat} -> not (stat =~ ") Z ")
      # Without /proc, such as on macOS, or if the process is gone.
      {:error, _} -> match?({_, 0}, System.cmd("sh", ["-c", "kill -0 #{pid}"], stderr_to_stdout: true))
    end
  end
end
