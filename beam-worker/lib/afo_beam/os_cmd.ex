defmodule AfoBeam.OsCmd do
  @moduledoc """
  Runs OS commands with a time limit and with file redirections, which `System.cmd/3` lacks.

  The BEAM does not kill the OS process behind a port when the port closes. Each command therefore
  gets a watchdog that reads the port's pipe. When the pipe closes, because the command ended, the
  owning process crashed or the whole VM died, the watchdog kills the command's process group.
  """

  # Ports run in their own session, so $$ is also the process group.
  @script """
  in=$1 out=$2 err=$3
  shift 3
  exec 3<&0
  { read -r _; kill -9 -$$; } <&3 3<&- >/dev/null 2>&1 &
  exec 3<&- <"$in" >"$out"
  if [ -n "$err" ]; then exec 2>"$err"; else exec 2>&1; fi
  exec "$@"
  """

  @doc """
  Runs `argv` and returns `{:exit, code}` or `:timeout`.

  Options: `:stdout` (file, required), `:stderr` (file; default: with stdout), `:stdin` (file;
  default: empty), `:cd`, `:env` (as in `System.cmd/3`) and `:timeout_ms` (required).
  """
  def run([_ | _] = argv, opts) do
    files = [opts[:stdin] || "/dev/null", Keyword.fetch!(opts, :stdout), opts[:stderr] || ""]
    sh = System.find_executable("sh") || "/bin/sh"

    env =
      for {key, value} <- opts[:env] || [] do
        {String.to_charlist(key), if(value, do: String.to_charlist(value), else: false)}
      end

    settings = [:binary, :exit_status, args: ["-c", @script, "afo-beam-exec"] ++ files ++ argv, env: env]
    settings = if opts[:cd], do: [{:cd, opts[:cd]} | settings], else: settings
    port = Port.open({:spawn_executable, sh}, settings)

    case await(port, Keyword.fetch!(opts, :timeout_ms)) do
      :timeout ->
        # Trigger the watchdog and wait for the kill, so that the output files are final.
        Port.command(port, "\n")
        if await(port, 5_000) == :timeout, do: Port.close(port)
        :timeout

      exit ->
        exit
    end
  end

  defp await(port, timeout_ms) do
    receive do
      {^port, {:exit_status, code}} -> {:exit, code}
    after
      timeout_ms -> :timeout
    end
  end
end
