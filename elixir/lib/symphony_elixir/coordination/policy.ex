defmodule SymphonyElixir.Coordination.Policy do
  @moduledoc """
  Applies host-owned eligibility checks to an advisory planner decision.

  This is a pre-dispatch gate only. It does not create workers, update Linear,
  or change review, staging, integration, or publication authority.
  """

  alias SymphonyElixir.{Config, Coordination.Context, Coordination.Decision}
  alias SymphonyElixir.Tracker.Issue

  @initial_actions ["continue", "request_review", "block"]

  @spec authorize(map(), map(), Issue.t(), keyword()) :: {:ok, map()} | {:error, atom()}
  def authorize(decision, context_result, %Issue{} = refreshed_issue, opts)
      when is_map(decision) and is_map(context_result) do
    settings = Config.settings!()
    active_states = Keyword.get(opts, :active_states, settings.tracker.active_states)
    required_labels = Keyword.get(opts, :required_labels, settings.tracker.required_labels)
    enabled_roles = Keyword.get(opts, :enabled_roles, [])
    enabled_actions = Keyword.get(opts, :enabled_actions, @initial_actions)

    with :ok <- Context.verify(context_result),
         :ok <- issue_is_bound(refreshed_issue, context_result),
         :ok <- issue_is_eligible(refreshed_issue, active_states, required_labels),
         {:ok, validated} <- Decision.validate(decision, context_result),
         :ok <- action_enabled(validated["action"], enabled_actions),
         :ok <- role_enabled(validated["agent_role"], enabled_roles),
         :ok <- context_is_current(context_result, refreshed_issue) do
      {:ok, validated}
    else
      {:error, reason} -> {:error, reason}
    end
  end

  def authorize(_decision, _context_result, _refreshed_issue, _opts),
    do: {:error, :invalid_decision}

  defp issue_is_bound(%Issue{} = issue, %{"context" => %{"linear" => linear}}) do
    if issue.id == linear["id"] and issue.identifier == linear["identifier"] do
      :ok
    else
      {:error, :issue_identity_mismatch}
    end
  end

  defp issue_is_eligible(%Issue{} = issue, active_states, required_labels)
       when is_list(active_states) and is_list(required_labels) do
    active? = Enum.any?(active_states, &(normalize_state(&1) == normalize_state(issue.state)))

    cond do
      not active? -> {:error, :issue_not_active}
      not Issue.routable?(issue, required_labels) -> {:error, :issue_not_routable}
      true -> :ok
    end
  end

  defp issue_is_eligible(_issue, _active_states, _required_labels),
    do: {:error, :invalid_policy}

  defp action_enabled(action, enabled_actions) when is_list(enabled_actions) do
    if action in enabled_actions, do: :ok, else: {:error, :action_not_enabled}
  end

  defp action_enabled(_action, _enabled_actions), do: {:error, :invalid_policy}

  defp role_enabled(role, enabled_roles) when is_list(enabled_roles) do
    if role in enabled_roles, do: :ok, else: {:error, :role_not_enabled}
  end

  defp role_enabled(_role, _enabled_roles), do: {:error, :invalid_policy}

  defp context_is_current(%{"context" => context, "context_digest" => context_digest}, %Issue{} = issue) do
    assignment = %{
      "assignment_id" => context["assignment_id"],
      "policy_version" => context["policy_version"],
      "allowed_actions" => context["allowed_actions"],
      "allowed_roles" => context["allowed_roles"],
      "allowed_targets" => context["allowed_targets"],
      "allowed_scope" => context["allowed_scope"]
    }

    with {:ok, refreshed} <- Context.build(assignment, issue, context["execution"], context["evidence"]),
         true <- refreshed["context_digest"] == context_digest do
      :ok
    else
      false -> {:error, :stale_context}
      {:error, _reason} -> {:error, :stale_context}
    end
  end

  defp normalize_state(value) when is_binary(value), do: String.downcase(String.trim(value))
  defp normalize_state(_value), do: ""
end
