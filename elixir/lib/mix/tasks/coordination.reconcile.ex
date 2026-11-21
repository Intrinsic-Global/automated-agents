defmodule Mix.Tasks.Coordination.Reconcile do
  use Mix.Task

  alias SymphonyElixir.{Config, Coordination.Store}

  @shortdoc "Resolve an uncertain coordination action as blocked after operator reconciliation"
  @moduledoc """
  Marks one uncertain coordination action blocked after its worker and effects have been reconciled.

  This command never marks an action completed and does not clear the issue workspace quarantine.
  The operator must inspect worker ownership, candidate/workspace state, and external side effects
  first, then provide a durable reason and evidence reference.

  Usage:

      mix coordination.reconcile --assignment ID --action ID --reason TEXT --evidence REF
  """

  @impl Mix.Task
  def run(args) do
    {opts, argv, invalid} =
      OptionParser.parse(args,
        strict: [assignment: :string, action: :string, reason: :string, evidence: :string, help: :boolean],
        aliases: [h: :help]
      )

    cond do
      opts[:help] ->
        Mix.shell().info(@moduledoc)

      invalid != [] or argv != [] ->
        Mix.raise("Invalid option(s).\n#{@moduledoc}")

      true ->
        reconcile(opts)
    end
  end

  defp reconcile(opts) do
    with {:ok, assignment_id} <- required_text(opts, :assignment),
         {:ok, action_id} <- required_text(opts, :action),
         {:ok, reason} <- required_text(opts, :reason),
         {:ok, evidence_ref} <- required_text(opts, :evidence),
         {:ok, actor} <- current_actor(),
         {:ok, record} <-
           Store.reconcile_uncertain_action(
             Config.settings!().coordination.state_root,
             assignment_id,
             action_id,
             actor,
             reason,
             evidence_ref
           ) do
      Mix.shell().info("Coordination action #{record["request_id"]} is blocked after reconciliation.")
      Mix.shell().info("The issue workspace quarantine remains in effect until its separate eligibility preflight passes.")
    else
      {:error, reason} -> Mix.raise("Unable to reconcile coordination action: #{inspect(reason)}")
    end
  end

  defp required_text(opts, key) do
    case Keyword.get(opts, key) do
      value when is_binary(value) ->
        if String.trim(value) == "", do: {:error, {:missing_option, key}}, else: {:ok, String.trim(value)}

      _ ->
        {:error, {:missing_option, key}}
    end
  end

  defp current_actor do
    case System.cmd("id", ["-un"], stderr_to_stdout: true) do
      {actor, 0} when is_binary(actor) ->
        actor = String.trim(actor)
        if actor == "", do: {:error, :operator_identity_unavailable}, else: {:ok, actor}

      _ ->
        {:error, :operator_identity_unavailable}
    end
  rescue
    _error -> {:error, :operator_identity_unavailable}
  end
end
