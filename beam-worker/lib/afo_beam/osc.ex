defmodule AfoBeam.Osc do
  @moduledoc "OSC 7501 (Program Status Protocol) records, encoded as in `afo/osc.py`."

  @app "afo-beam-worker"

  @doc "Writes one record to `device`; does nothing if `device` is nil."
  def emit(nil, _state, _msg, _fields), do: :ok
  def emit(device, state, msg, fields), do: IO.write(device, format(state, msg, fields))

  @doc "Builds one record. Fields: `:title`, `:id` (see `record_id/1`) and optional `:progress` (0-100)."
  def format(state, msg, fields) when state in ["working", "done", "error"] do
    pairs = [
      {"state", state},
      {"app", @app},
      {"title", b64_clean(fields[:title], 60, 192)},
      {"msg", b64_clean(msg, 120, 2048)},
      {"id", fields[:id]}
    ]

    pairs = if fields[:progress], do: pairs ++ [{"progress", fields[:progress]}], else: pairs
    "\e]7501;" <> Enum.map_join(pairs, ":", fn {key, value} -> "#{key}=#{value}" end) <> "\e\\"
  end

  @doc "Maps a Work Unit ID to a valid record ID."
  def record_id(work_unit_id) do
    segment =
      work_unit_id
      |> String.replace(~r/[^A-Za-z0-9_.+-]+/, "-")
      |> String.trim("-")
      |> String.slice(0, 32)

    "wu/" <> if(segment == "", do: "work-unit", else: segment)
  end

  @doc "Replaces control characters and invalid UTF-8, and trims."
  def clean(text) do
    text
    |> String.replace_invalid()
    |> String.replace(~r/[\x{00}-\x{1f}\x{7f}-\x{9f}]+/u, " ")
    |> String.trim()
  end

  @doc "Shortens text to at most `max` code points."
  def shorten(text, max) do
    chars = String.codepoints(text)
    if length(chars) > max, do: Enum.join(Enum.take(chars, max - 3)) <> "...", else: text
  end

  defp b64_clean(text, max_len, max_bytes) do
    text = text |> clean() |> shorten(max_len)

    text =
      if byte_size(text) > max_bytes do
        # Cutting can split the last character; drop its remains.
        head = binary_part(text, 0, max_bytes - 3)
        String.replace_invalid(head, "") <> "..."
      else
        text
      end

    Base.encode64(text)
  end
end
