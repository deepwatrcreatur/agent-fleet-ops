defmodule AfoBeam.SupervisionTest do
  use ExUnit.Case, async: true
  import AfoBeam.TestHelpers
  alias AfoBeam.Worker

  @moduletag :tmp_dir
  @moduletag :capture_log

  setup %{tmp_dir: dir} do
    {sup, worker, tasks} = start_tree(cwd: dir, log_dir: Path.join(dir, "logs"))
    %{sup: sup, worker: worker, tasks: tasks}
  end

  # Counts how often the Work Unit ran.
  @mark %{"id" => "mark", "kind" => "exec", "cmd" => ["sh", "-c", "echo run >> runs"]}
  defp crash(mode), do: %{"id" => "boom", "kind" => "beam_eval", "op" => "crash", "mode" => mode}

  for {mode, text} <- [
        {"raise", "(RuntimeError) simulated"},
        {"exit", ":simulated_crash"},
        {"kill", ":killed"}
      ] do
    test "a unit that crashes by #{mode} fails once and leaves the infrastructure alone", ctx do
      pids = Enum.map([ctx.sup, ctx.worker, ctx.tasks], &Process.whereis/1)
      never = %{"id" => "never", "kind" => "beam_eval", "op" => "ping"}

      receipt =
        Worker.run_local(ctx.worker, spec([@mark, crash(unquote(mode)), never], %{"task_ref" => "afo-t"}))

      assert %{"work_unit_id" => "wu-1", "task_ref" => "afo-t", "status" => "failed"} = receipt
      assert [%{"id" => "mark", "status" => "passed"}, boom] = receipt["steps"]
      assert %{"id" => "boom", "kind" => "beam_eval", "status" => "failed", "exit_code" => 134} = boom
      assert boom["summary"] =~ unquote(text)

      # Same processes, and the task was neither restarted nor run again.
      Process.sleep(100)
      assert Enum.map([ctx.sup, ctx.worker, ctx.tasks], &Process.whereis/1) == pids
      assert Task.Supervisor.children(ctx.tasks) == []
      assert File.read!(Path.join(ctx.tmp_dir, "runs")) == "run\n"

      ping = spec([%{"id" => "p", "kind" => "beam_eval", "op" => "ping"}])
      assert %{"status" => "succeeded"} = Worker.run_local(ctx.worker, ping)
    end
  end

  test "Work Unit tasks are :temporary children", ctx do
    {_caller, _} = start_blocked(ctx)
    [pid] = Task.Supervisor.children(ctx.tasks)
    assert [{_, ^pid, :worker, _}] = DynamicSupervisor.which_children(ctx.tasks)
    # DynamicSupervisor has no public accessor for a child's restart type.
    assert {_mfa, :temporary, _, _, _} = :sys.get_state(ctx.tasks).children[pid]
  end

  test "a restarted worker stops the orphaned unit, including its OS process, and does not rerun it", ctx do
    {caller, os_pid} = start_blocked(ctx)
    [task] = Task.Supervisor.children(ctx.tasks)
    tasks = Process.whereis(ctx.tasks)
    old = Process.whereis(ctx.worker)
    Process.exit(old, :kill)

    assert_receive {:DOWN, ^caller, :process, _, _}, 2000
    assert eventually(fn -> (new = Process.whereis(ctx.worker)) && new != old end)
    assert eventually(fn -> not Process.alive?(task) and not os_alive?(os_pid) end)
    assert Process.whereis(ctx.tasks) == tasks
    assert Task.Supervisor.children(ctx.tasks) == []
    assert File.read!(Path.join(ctx.tmp_dir, "runs")) == "run\n"
  end

  test "losing the task supervisor restarts the worker too (rest_for_one)", ctx do
    worker = Process.whereis(ctx.worker)
    Process.exit(Process.whereis(ctx.tasks), :kill)
    assert eventually(fn -> (new = Process.whereis(ctx.worker)) && new != worker end)
    assert %{"status" => "succeeded"} = Worker.run_local(ctx.worker, spec([@mark]))
  end

  test "a busy worker refuses further work", ctx do
    start_blocked(ctx)
    assert {:error, "worker is busy"} = Worker.run_local(ctx.worker, spec([@mark]))
  end

  # Starts a unit that blocks in an OS process. Returns the caller's monitor and the OS pid.
  defp start_blocked(ctx) do
    block = %{
      "id" => "block",
      "kind" => "exec",
      "cmd" => ["sh", "-c", "echo $$ > pid.tmp; mv pid.tmp pid; exec sleep 60"]
    }

    {_, caller} = spawn_monitor(fn -> Worker.run_local(ctx.worker, spec([@mark, block])) end)
    file = Path.join(ctx.tmp_dir, "pid")
    assert eventually(fn -> File.exists?(file) end)
    {caller, String.trim(File.read!(file))}
  end
end
