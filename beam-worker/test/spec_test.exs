defmodule AfoBeam.SpecTest do
  use ExUnit.Case, async: true
  alias AfoBeam.Spec

  defp parse(step, extra \\ %{}) do
    Spec.parse(Map.merge(%{"work_unit_id" => "wu", "runtime" => "beam", "steps" => [step]}, extra))
  end

  @ping %{"id" => "s", "kind" => "beam_eval", "op" => "ping"}

  test "fills in defaults" do
    assert {:ok, spec} = parse(@ping)
    assert %{task_ref: "wu", required_caps: [], min_ram_mb: 256, recovery_class: "durable-workflow"} = spec
    assert spec.raw["task_ref"] == "wu"
    assert {:ok, %{task_ref: "afo-1"}} = parse(@ping, %{"bead" => "afo-1"})
  end

  test "rejects malformed Work Units" do
    for {data, message} <- [
          {[], "JSON object"},
          {%{"runtime" => "beam"}, "work_unit_id"},
          {%{"work_unit_id" => "a\0b", "runtime" => "beam"}, "work_unit_id"},
          {%{"work_unit_id" => "wu", "runtime" => "wasm", "steps" => [@ping]}, "runtime"},
          {%{"work_unit_id" => "wu", "steps" => [@ping]}, "runtime"},
          {%{"work_unit_id" => "wu", "runtime" => "beam", "steps" => []}, "steps"},
          {%{"work_unit_id" => "wu", "runtime" => "beam", "steps" => [@ping, @ping]},
           "duplicate step id \"s\""}
        ] do
      assert {:error, error} = Spec.parse(data)
      assert error =~ message
    end
  end

  test "rejects malformed steps" do
    for {step, message} <- [
          {%{"kind" => "wasm"}, "invalid kind"},
          {%{"kind" => "exec", "cmd" => []}, "cmd"},
          {%{"kind" => "exec", "cmd" => ["true"], "timeout_s" => 0}, "timeout_s"},
          {%{"kind" => "exec", "cmd" => ["true"], "env" => %{"A" => 1}}, "env"},
          {%{"kind" => "policy", "deny_regex" => "("}, "deny_regex"},
          {%{"kind" => "beam_eval", "op" => "System.halt"}, "unknown op"},
          {%{"kind" => "beam_eval", "op" => "ping", "code" => "1"}, "does not accept"},
          {%{"kind" => "beam_eval", "op" => "fanout_map", "fn" => "eval", "items" => []}, "unknown fn"},
          {%{"kind" => "beam_eval", "op" => "fanout_map", "fn" => "square", "items" => ["x"]}, "numbers"},
          {%{"kind" => "beam_check", "op" => "json_transform"}, "input"}
        ] do
      assert {:error, error} = parse(Map.put(step, "id", "s"))
      assert error =~ message
    end
  end
end
