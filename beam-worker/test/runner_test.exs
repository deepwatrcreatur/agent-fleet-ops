defmodule AfoBeam.RunnerTest do
  use ExUnit.Case, async: true
  import AfoBeam.TestHelpers
  alias AfoBeam.Runner

  @moduletag :tmp_dir

  defp execute(steps, dir, extra \\ %{}, opts \\ []) do
    Runner.execute(spec(steps, extra), [cwd: dir, log_dir: Path.join(dir, "logs")] ++ opts)
  end

  defp log(dir, step), do: File.read!(Path.join(dir, "logs/wu-1-#{step}.log"))

  test "fanout_map runs items in concurrent processes and keeps their order", %{tmp_dir: dir} do
    step = %{
      "id" => "map",
      "kind" => "beam_eval",
      "op" => "fanout_map",
      "fn" => "square",
      "items" => Enum.to_list(1..40),
      "max_concurrency" => 40,
      "delay_ms" => 100
    }

    receipt = execute([step], dir)
    assert %{"status" => "succeeded", "duration_ms" => duration} = receipt
    # One after the other, they would take 4000 ms.
    assert duration in 100..2000
    assert JSON.decode!(log(dir, "map")) == Enum.map(1..40, &(&1 * &1))
  end

  test "json_transform output is canonical and can be checked", %{tmp_dir: dir} do
    input = %{"rows" => [%{"b" => 2, "a" => %{"z" => 1, "y" => nil}, "c" => 3}]}

    step = %{
      "kind" => "beam_check",
      "op" => "json_transform",
      "input" => input,
      "path" => ["rows", 0],
      "pick" => ["b", "a"]
    }

    picked = %{"a" => %{"y" => nil, "z" => 1}, "b" => 2}

    receipt =
      execute(
        [
          Map.merge(step, %{"id" => "ok", "expect" => picked}),
          Map.merge(step, %{"id" => "differs", "expect" => %{}, "continue_on_error" => true}),
          Map.merge(step, %{"id" => "missing", "path" => ["rows", 1]}),
          %{"id" => "never", "kind" => "beam_eval", "op" => "ping"}
        ],
        dir
      )

    assert log(dir, "ok") == ~s({"a":{"y":null,"z":1},"b":2}\n)
    assert receipt["status"] == "failed"

    assert [{"ok", 0}, {"differs", 1}, {"missing", 1}] =
             Enum.map(receipt["steps"], &{&1["id"], &1["exit_code"]})
  end

  test "exec keeps full output in the log and a compact reference in the receipt", %{tmp_dir: dir} do
    File.write!(Path.join(dir, "out.txt"), "artifact")

    steps = [
      %{
        "id" => "run",
        "kind" => "exec",
        "cmd" => ["sh", "-c", "seq 1 20; echo \"$MODE\" >&2"],
        "env" => %{"MODE" => "ALL OK"}
      }
    ]

    receipt = execute(steps, dir, %{"artifacts" => ["out.txt"]}, block_ref: "block:t")
    output = log(dir, "run")

    assert [
             %{
               "id" => "run",
               "kind" => "exec",
               "status" => "passed",
               "exit_code" => 0,
               "duration_ms" => _,
               "summary" => "ALL OK",
               "log_ref" => "block:t:run#L14-L21",
               "log_lines" => 21,
               "log_sha256" => sha
             }
           ] = receipt["steps"]

    assert sha == Base.encode16(:crypto.hash(:sha256, output), case: :lower)
    assert %{"block_ref" => "block:t", "task_ref" => "wu-1", "status" => "succeeded"} = receipt
    assert [%{"path" => "out.txt", "bytes" => 8}] = receipt["artifacts"]
  end

  test "exec reports failures, missing commands and unprintable output", %{tmp_dir: dir} do
    steps = [
      %{"id" => "fail", "kind" => "exec", "cmd" => ["sh", "-c", "echo a; echo b; exit 3"]},
      %{"id" => "missing", "kind" => "exec", "cmd" => ["afo-no-such-command"]},
      %{"id" => "binary", "kind" => "exec", "cmd" => ["printf", "a\\000\\377b"]},
      %{"id" => "stdin", "kind" => "exec", "cmd" => ["cat"], "timeout_s" => 5}
    ]

    receipt = execute(Enum.map(steps, &Map.put(&1, "continue_on_error", true)), dir)
    assert [fail, missing, binary, stdin] = receipt["steps"]
    assert %{"exit_code" => 3, "summary" => "a | b"} = fail
    assert missing["exit_code"] == 127
    assert binary["summary"] == "a \uFFFDb"
    assert %{"exit_code" => 0, "summary" => "ok (no output)", "log_lines" => 0} = stdin
    refute stdin["log_ref"] =~ "#"
  end

  test "a timeout kills the command and its children", %{tmp_dir: dir} do
    step = %{
      "id" => "slow",
      "kind" => "exec",
      "cmd" => ["sh", "-c", "sleep 60 & echo $!; wait"],
      "timeout_s" => 1
    }

    assert [%{"exit_code" => 124, "summary" => "timed out after 1s"}] = execute([step], dir)["steps"]
    [child | _] = String.split(log(dir, "slow"), "\n")
    assert eventually(fn -> not os_alive?(child) end)
  end

  test "policy reports locations but never the matched text", %{tmp_dir: dir} do
    File.mkdir_p!(Path.join(dir, "src/.hidden"))
    File.write!(Path.join(dir, "src/a.txt"), "safe\nAPI_KEY=hunter2\n")
    File.write!(Path.join(dir, "src/.hidden/b.txt"), "API_KEY=hunter3\n")
    step = %{"id" => "scan", "kind" => "policy", "deny_regex" => "API_KEY=\\w+", "paths" => ["src"]}

    receipt = execute([step], dir)
    assert receipt["status"] == "failed"
    assert [%{"summary" => summary, "exit_code" => 1}] = receipt["steps"]
    assert summary =~ "src/a.txt:2"
    assert summary =~ "src/.hidden/b.txt:1"
    refute JSON.encode!(receipt) =~ "hunter"
  end

  test "policy without paths scans the logs of earlier steps", %{tmp_dir: dir} do
    steps = [
      %{"id" => "leak", "kind" => "exec", "cmd" => ["sh", "-c", "echo token=abc; echo done"]},
      %{"id" => "scan", "kind" => "policy", "deny_regex" => "token="}
    ]

    assert [_, %{"status" => "failed", "summary" => summary}] = execute(steps, dir)["steps"]
    assert summary =~ "wu-1-leak.log:1"
  end

  test "policy fails closed if the regex gives up", %{tmp_dir: dir} do
    File.write!(Path.join(dir, "long.txt"), String.duplicate("a", 5000) <> "!")
    step = %{"id" => "scan", "kind" => "policy", "deny_regex" => "^(a|aa)+$", "paths" => ["long.txt"]}
    assert execute([step], dir)["status"] == "failed"
  end

  test "emits OSC 7501 progress only to the given device", %{tmp_dir: dir} do
    {:ok, device} = StringIO.open("")
    steps = for id <- ["a", "b"], do: %{"id" => id, "kind" => "beam_eval", "op" => "ping"}
    execute(steps, dir, %{}, osc: device)
    {_, output} = StringIO.contents(device)
    states = Regex.scan(~r/\e\]7501;state=(\w+):[^\e]*:progress=(\d+)\e\\/, output, capture: :all_but_first)
    assert states == [["working", "0"], ["working", "0"], ["working", "50"], ["done", "100"]]
  end
end
