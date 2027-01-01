defmodule AfoBeam.OscTest do
  use ExUnit.Case, async: true
  alias AfoBeam.Osc

  test "encodes a record as afo/osc.py does" do
    # Expected value produced by afo.osc.format_osc7501 with the same arguments.
    assert Osc.format("working", "step 1/2: päng\n", title: "afo-1bn (beam)", id: "wu/x", progress: 50) ==
             "\e]7501;state=working:app=afo-beam-worker:title=YWZvLTFibiAoYmVhbSk=:" <>
               "msg=c3RlcCAxLzI6IHDDpG5n:id=wu/x:progress=50\e\\"
  end

  test "free text cannot inject terminal controls and is bounded" do
    record =
      Osc.format("error", "\e]0;evil\a" <> <<255>> <> String.duplicate("é", 500),
        title: "😀" |> String.duplicate(100),
        id: "wu/x"
      )

    assert [_, title, msg] =
             Regex.run(
               ~r/\A\e\]7501;state=error:app=afo-beam-worker:title=([^:]*):msg=([^:]*):id=wu\/x\e\\\z/,
               record
             )

    msg = Base.decode64!(msg)
    assert String.valid?(msg) and String.length(msg) == 120
    refute msg =~ ~r/[\x00-\x1f]/
    title = Base.decode64!(title)
    assert String.valid?(title) and byte_size(title) <= 192
  end

  test "record IDs are valid" do
    assert Osc.record_id("a b:c/d") == "wu/a-b-c-d"
    assert Osc.record_id("::") == "wu/work-unit"
    assert Osc.record_id(String.duplicate("x", 99)) == "wu/" <> String.duplicate("x", 32)
  end
end
