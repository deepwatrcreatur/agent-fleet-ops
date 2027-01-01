defmodule AfoBeam.Spec do
  @moduledoc """
  Validates Work Unit JSON for the `beam` runtime.

  Common fields, `exec` and `policy` steps follow `afo/work_units.py`. `beam_eval` and `beam_check`
  (synonyms) name an operation built into `AfoBeam.Runner`; a spec cannot supply code.
  """

  defmodule Error do
    defexception [:message]
  end

  defstruct [
    :work_unit_id,
    :task_ref,
    :steps,
    :required_caps,
    :min_ram_mb,
    :recovery_class,
    :artifacts,
    :raw
  ]

  @beam_kinds ["beam_eval", "beam_check"]
  @kinds @beam_kinds ++ ["exec", "policy"]
  # Unknown fields are errors in beam steps, so that a misspelt one cannot be ignored.
  @op_fields %{
    "ping" => [],
    "json_transform" => ["input", "path", "pick", "expect"],
    "fanout_map" => ["items", "fn", "max_concurrency", "delay_ms", "expect"],
    "crash" => ["mode"]
  }
  @number_fns ["double", "square"]
  @string_fns ["length", "sha256", "upcase"]
  @max_items 10_000

  def parse(data) do
    {:ok, parse!(data)}
  rescue
    error in Error -> {:error, error.message}
  end

  def parse!(data) do
    check(is_map(data), "work unit must be a JSON object")
    id = text(data, "work_unit_id")
    check(data["runtime"] == "beam", "runtime must be \"beam\", got #{inspect(data["runtime"])}")

    steps = data["steps"]
    check(is_list(steps) and steps != [], "field 'steps' must be a non-empty list")
    steps = Enum.map(steps, &step/1)
    ids = Enum.map(steps, & &1.id)
    check(ids == Enum.uniq(ids), "duplicate step id #{inspect(List.first(ids -- Enum.uniq(ids)))}")

    columns = %{
      work_unit_id: id,
      task_ref: optional_text(data, "task_ref") || optional_text(data, "bead") || id,
      required_caps: strings(data, "required_caps"),
      min_ram_mb: integer(data, "min_ram_mb", 256, 0..2_147_483_647),
      recovery_class: optional_text(data, "recovery_class") || "durable-workflow"
    }

    raw = Map.merge(data, Map.new(columns, fn {key, value} -> {Atom.to_string(key), value} end))
    struct!(%__MODULE__{steps: steps, artifacts: strings(data, "artifacts"), raw: raw}, columns)
  end

  defp step(item) do
    check(is_map(item), "every step must be an object")
    id = text(item, "id")
    kind = text(item, "kind")

    check(
      kind in @kinds,
      "step #{inspect(id)} has invalid kind #{inspect(kind)}; expected #{inspect(@kinds)}"
    )

    continue = Map.get(item, "continue_on_error", false)
    check(is_boolean(continue), "field 'continue_on_error' must be a boolean")
    Map.merge(%{id: id, kind: kind, continue_on_error: continue}, step(kind, item))
  end

  defp step("exec", item) do
    cmd = strings(item, "cmd")
    check(cmd != [], "exec steps require a non-empty 'cmd' list")
    env = Map.get(item, "env", %{})

    check(
      is_map(env) and
        Enum.all?(env, fn {key, value} -> env_name?(key) and is_binary(value) and no_nul?(value) end),
      "field 'env' must map variable names to strings"
    )

    %{cmd: cmd, env: env, timeout_s: integer(item, "timeout_s", 300, 1..604_800)}
  end

  defp step("policy", item) do
    case :re.compile(text(item, "deny_regex"), [:unicode, :ucp]) do
      {:ok, regex} -> %{regex: regex, paths: strings(item, "paths")}
      {:error, {reason, at}} -> fail("invalid deny_regex: #{reason} at offset #{at}")
    end
  end

  defp step(kind, item) when kind in @beam_kinds do
    op = text(item, "op")
    fields = @op_fields[op] || fail("unknown op #{inspect(op)}; expected #{inspect(Map.keys(@op_fields))}")
    unknown = Map.keys(item) -- (["id", "kind", "op", "continue_on_error"] ++ fields)
    check(unknown == [], "op #{inspect(op)} does not accept #{inspect(unknown)}")
    Map.merge(%{op: op, expect: Map.fetch(item, "expect")}, op(op, item))
  end

  defp op("ping", _item), do: %{}

  defp op("json_transform", item) do
    check(Map.has_key?(item, "input"), "json_transform requires 'input'")
    path = Map.get(item, "path", [])

    check(
      is_list(path) and Enum.all?(path, &(is_binary(&1) or (is_integer(&1) and &1 >= 0))),
      "field 'path' must be a list of keys and indexes"
    )

    %{input: item["input"], path: path, pick: if(Map.has_key?(item, "pick"), do: strings(item, "pick"))}
  end

  defp op("fanout_map", item) do
    fun = text(item, "fn")
    items = item["items"]
    check(is_list(items) and length(items) <= @max_items, "'items' must be a list of at most #{@max_items}")

    cond do
      fun in @number_fns -> check(Enum.all?(items, &is_number/1), "fn #{inspect(fun)} needs numbers")
      fun in @string_fns -> check(Enum.all?(items, &is_binary/1), "fn #{inspect(fun)} needs strings")
      true -> fail("unknown fn #{inspect(fun)}; expected #{inspect(@number_fns ++ @string_fns)}")
    end

    %{
      fn: fun,
      items: items,
      max_concurrency: integer(item, "max_concurrency", System.schedulers_online(), 1..@max_items),
      delay_ms: integer(item, "delay_ms", 0, 0..1000)
    }
  end

  defp op("crash", item) do
    mode = Map.get(item, "mode", "raise")
    check(mode in ["raise", "exit", "kill"], "crash 'mode' must be raise, exit or kill")
    %{mode: mode}
  end

  defp text(data, key) do
    optional_text(data, key) || fail("field '#{key}' must be a non-empty string")
  end

  defp optional_text(data, key) do
    case data[key] do
      nil -> nil
      value when is_binary(value) -> if (value = String.trim(value)) != "" and no_nul?(value), do: value
      _ -> fail("field '#{key}' must be a string")
    end
  end

  defp strings(data, key) do
    value = Map.get(data, key, [])

    check(
      is_list(value) and Enum.all?(value, &(is_binary(&1) and &1 != "" and no_nul?(&1))),
      "field '#{key}' must be a list of non-empty strings"
    )

    value
  end

  defp integer(data, key, default, range) do
    value = Map.get(data, key, default)
    check(is_integer(value) and value in range, "field '#{key}' must be an integer in #{inspect(range)}")
    value
  end

  # Neither the OS nor PostgreSQL accepts NUL in text.
  defp no_nul?(text), do: not String.contains?(text, <<0>>)
  defp env_name?(name), do: name != "" and not String.contains?(name, [<<0>>, "="])

  defp check(true, _message), do: :ok
  defp check(false, message), do: fail(message)
  defp fail(message), do: raise(Error, message: message)
end
