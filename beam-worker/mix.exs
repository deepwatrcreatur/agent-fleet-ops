defmodule AfoBeam.MixProject do
  use Mix.Project

  # No dependencies, so that it builds and tests offline. Elixir 1.18 added the JSON module.
  # There is no `mod:`, because the supervision tree needs a node and a DSN; see AfoBeam.Supervisor.
  def project do
    [
      app: :afo_beam,
      version: "0.1.0",
      elixir: "~> 1.18",
      elixirc_paths: if(Mix.env() == :test, do: ["lib", "test/support"], else: ["lib"]),
      deps: []
    ]
  end

  def application, do: [extra_applications: [:logger, :crypto]]
end
