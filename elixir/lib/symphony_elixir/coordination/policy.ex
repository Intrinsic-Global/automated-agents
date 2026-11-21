defmodule SymphonyElixir.Coordination.Policy do
  @moduledoc """
  Applies host-owned eligibility checks to an advisory planner decision.

  It validates proposed dispatch actions and requires host-verified review and
  staging evidence before a local assignment can be marked complete. It does
  not create workers, update Linear, or change review, staging, integration, or
  publication authority.
  """

  alias SymphonyElixir.{Config, Coordination.Context, Coordination.Decision, Eligibility}
  alias SymphonyElixir.Tracker.Issue

  @initial_actions ["continue", "request_review", "block"]

  @spec restrict_completion_action([String.t()], Issue.t(), keyword()) :: [String.t()]
  def restrict_completion_action(actions, %Issue{} = issue, opts) when is_list(actions) do
    if "complete" in actions do
      case completion_check(issue, opts) do
        {:ok, %{"status" => "eligible"}} -> actions
        _ -> Enum.reject(actions, &(&1 == "complete"))
      end
    else
      actions
    end
  end

  def restrict_completion_action(actions, _issue, _opts) when is_list(actions), do: actions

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
         {:ok, validated} <- Decision.validate(decision, context_result),
         :ok <-
           issue_is_eligible(
             refreshed_issue,
             validated["action"],
             active_states,
             required_labels,
             Keyword.put(opts, :context_result, context_result)
           ),
         :ok <- action_enabled(validated["action"], enabled_actions),
         :ok <- role_enabled(validated["agent_role"], enabled_roles),
         :ok <- role_matches_action(validated),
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

  defp issue_is_eligible(%Issue{} = issue, "request_review", _active_states, required_labels, opts) do
    states = Keyword.get(opts, :review_states, ["In Review"])
    labels = Keyword.get(opts, :review_required_labels, required_labels)
    validate_issue_routing(issue, states, labels)
  end

  defp issue_is_eligible(%Issue{} = issue, "complete", active_states, required_labels, opts) do
    with :ok <- validate_issue_routing(issue, active_states, required_labels),
         {:ok, result} <- completion_check(issue, opts),
         true <- result["status"] == "eligible",
         :ok <- completion_candidate_matches_context(result, Keyword.get(opts, :context_result)) do
      :ok
    else
      false -> {:error, :completion_not_qualified}
      {:error, reason} -> {:error, reason}
    end
  end

  defp issue_is_eligible(%Issue{} = issue, _action, active_states, required_labels, _opts) do
    validate_issue_routing(issue, active_states, required_labels)
  end

  defp completion_check(issue, opts) do
    case Keyword.get(opts, :completion_check) do
      check when is_function(check, 1) -> check.(issue)
      _ -> Eligibility.check(issue, "complete")
    end
  end

  defp completion_candidate_matches_context(%{"candidate" => candidate}, context_result)
       when is_binary(candidate) and is_map(context_result) do
    evidence = get_in(context_result, ["context", "evidence"])

    if Enum.any?(evidence || [], fn item ->
         item["kind"] == "candidate" and item["status"] == "independently_reproduced" and
           item["ref"] == "candidate:" <> candidate
       end) do
      :ok
    else
      {:error, :completion_candidate_mismatch}
    end
  end

  defp completion_candidate_matches_context(_result, _context_result),
    do: {:error, :completion_candidate_missing}

  defp validate_issue_routing(%Issue{} = issue, active_states, required_labels)
       when is_list(active_states) and is_list(required_labels) do
    active? = Enum.any?(active_states, &(normalize_state(&1) == normalize_state(issue.state)))

    cond do
      not active? -> {:error, :issue_not_active}
      not Issue.routable?(issue, required_labels) -> {:error, :issue_not_routable}
      true -> :ok
    end
  end

  defp validate_issue_routing(_issue, _active_states, _required_labels),
    do: {:error, :invalid_policy}

  defp action_enabled(action, enabled_actions) when is_list(enabled_actions) do
    if action in enabled_actions, do: :ok, else: {:error, :action_not_enabled}
  end

  defp action_enabled(_action, _enabled_actions), do: {:error, :invalid_policy}

  defp role_enabled(role, enabled_roles) when is_list(enabled_roles) do
    if role in enabled_roles, do: :ok, else: {:error, :role_not_enabled}
  end

  defp role_enabled(_role, _enabled_roles), do: {:error, :invalid_policy}

  defp role_matches_action(%{"action" => "continue", "agent_role" => "coding"}), do: :ok
  defp role_matches_action(%{"action" => "request_review", "agent_role" => "reviewer"}), do: :ok
  defp role_matches_action(%{"action" => "complete", "agent_role" => "coding"}), do: :ok

  defp role_matches_action(%{"action" => "delegate", "agent_role" => "coding", "target_agent" => target})
       when is_binary(target) and target != "",
       do: if(reviewer_role?(target), do: {:error, :unauthorized_target}, else: :ok)

  defp role_matches_action(%{"action" => "reconcile", "agent_role" => "coding", "target_agent" => target})
       when is_binary(target) and target != "",
       do: if(reviewer_role?(target), do: {:error, :unauthorized_target}, else: :ok)

  defp role_matches_action(%{"action" => "block", "agent_role" => role}) when role in ["coding", "reviewer"],
    do: :ok

  defp role_matches_action(_decision), do: {:error, :role_action_mismatch}

  defp reviewer_role?(role) do
    role in ["reviewer", "integration-reviewer", "forensic-reviewer"] or
      String.starts_with?(role, "reviewer-")
  end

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
