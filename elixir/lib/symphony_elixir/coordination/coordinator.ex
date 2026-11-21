defmodule SymphonyElixir.Coordination.Coordinator do
  @moduledoc """
  Evaluates one coordination trigger and records an authorized action intent.

  Planning is kept separate from execution. The caller supplies a fresh-issue
  fetcher and may inject a planner for tests; this module never dispatches a
  worker or mutates tracker, review, staging, or repository state.
  """

  alias SymphonyElixir.Coordination.{Context, Dispatch, Planner, Store}
  alias SymphonyElixir.Tracker.Issue

  @default_actions ["continue", "request_review", "block"]

  @spec evaluate(map(), Issue.t(), map(), [map()], keyword()) ::
          {:ok, map()} | {:error, atom() | term()}
  def evaluate(assignment, %Issue{} = issue, execution, evidence, opts)
      when is_map(assignment) and is_map(execution) and is_list(evidence) and is_list(opts) do
    case evaluate_attempt(assignment, issue, execution, evidence, opts) do
      {:ok, result} ->
        {:ok, result}

      {:error, reason, attempt_state} ->
        case record_failed_attempt(assignment, opts, attempt_state, reason) do
          :ok -> {:error, reason}
          {:error, store_reason} -> {:error, {:attempt_store_failed, store_reason}}
        end
    end
  end

  def evaluate(_assignment, _issue, _execution, _evidence, _opts),
    do: {:error, :invalid_coordination_input}

  defp evaluate_attempt(assignment, issue, execution, evidence, opts) do
    case fetch_current_issue(issue, opts) do
      {:ok, planning_issue} ->
        case Context.build(assignment, planning_issue, execution, evidence) do
          {:ok, context_result} ->
            evaluate_with_context(context_result, planning_issue, opts)

          {:error, reason} ->
            {:error, reason, %{}}
        end

      {:error, reason} ->
        {:error, reason, %{}}
    end
  end

  defp evaluate_with_context(context_result, planning_issue, opts) do
    case persist_context(context_result, opts) do
      :ok ->
        case run_planner(context_result, planning_issue, opts) do
          {:ok, planner_result} ->
            revalidate_and_persist(planner_result, context_result, planning_issue, opts)

          {:error, reason} ->
            {:error, reason, %{context_result: context_result}}
        end

      {:error, reason} ->
        {:error, {:context_persist_failed, reason}, %{context_result: context_result}}
    end
  end

  defp persist_context(context_result, opts) do
    request_id = Keyword.get(opts, :request_id)
    root = Keyword.get(opts, :store_root, SymphonyElixir.Config.settings!().coordination.state_root)
    assignment_id = get_in(context_result, ["context", "assignment_id"])

    if is_binary(request_id) and is_binary(root) and is_binary(assignment_id) do
      case Store.record_context(root, assignment_id, request_id, context_result) do
        {:ok, _record, _disposition} -> :ok
        {:error, reason} -> {:error, reason}
      end
    else
      :ok
    end
  end

  defp revalidate_and_persist(planner_result, context_result, planning_issue, opts) do
    case fetch_current_issue(planning_issue, opts) do
      {:ok, refreshed_issue} ->
        case persist_action(planner_result, context_result, refreshed_issue, opts) do
          {:ok, action, disposition} ->
            {:ok,
             %{
               "action" => action,
               "planner" => planner_result,
               "context_digest" => context_result["context_digest"],
               "issue_updated_at" => refreshed_issue.updated_at,
               "disposition" => disposition
             }}

          {:error, reason} ->
            {:error, reason, %{context_result: context_result, planner_result: planner_result}}
        end

      {:error, reason} ->
        {:error, reason, %{context_result: context_result, planner_result: planner_result}}
    end
  end

  defp run_planner(context_result, issue, opts) do
    case Keyword.get(opts, :planner) do
      planner when is_function(planner, 2) ->
        planner.(context_result, issue)

      nil ->
        coordination = SymphonyElixir.Config.settings!().coordination
        workspace = Keyword.get(opts, :planner_workspace, coordination.planner_workspace)
        codex_home = Keyword.get(opts, :planner_codex_home, coordination.planner_codex_home)

        if is_binary(workspace) and is_binary(codex_home) do
          planner_runner = Keyword.get(opts, :planner_runner, &Planner.run/4)
          planner_runner.(context_result, issue, workspace, codex_home)
        else
          {:error, :planner_configuration_missing}
        end

      _ ->
        {:error, :invalid_planner}
    end
  end

  defp fetch_current_issue(issue, opts) do
    case Keyword.fetch(opts, :issue_fetcher) do
      {:ok, fetcher} when is_function(fetcher, 1) ->
        case fetcher.(issue.id) do
          {:ok, %Issue{} = refreshed} -> {:ok, refreshed}
          {:ok, _other} -> {:error, :invalid_refreshed_issue}
          {:error, reason} -> {:error, {:issue_refresh_failed, reason}}
          _other -> {:error, :invalid_issue_fetch_result}
        end

      _ ->
        {:error, :issue_fetcher_required}
    end
  end

  defp persist_action(planner_result, context_result, issue, opts) do
    request_id = Keyword.get(opts, :request_id)
    root = Keyword.get(opts, :store_root, SymphonyElixir.Config.settings!().coordination.state_root)

    if is_binary(request_id) and is_binary(root) do
      assignment_id = context_result["context"]["assignment_id"]
      decision = Map.get(planner_result, "decision")

      dispatch_opts = [
        enabled_actions: Keyword.get(opts, :enabled_actions, @default_actions),
        enabled_roles: Keyword.get(opts, :enabled_roles, []),
        active_states: Keyword.get(opts, :active_states),
        required_labels: Keyword.get(opts, :required_labels),
        review_states: Keyword.get(opts, :review_states),
        review_required_labels: Keyword.get(opts, :review_required_labels),
        planner_metadata: planner_metadata(planner_result, context_result)
      ]

      Dispatch.prepare_action(
        root,
        assignment_id,
        request_id,
        decision,
        context_result,
        issue,
        Enum.reject(dispatch_opts, fn {_key, value} -> is_nil(value) end)
      )
      |> case do
        {:ok, action, disposition} -> {:ok, action, disposition}
        {:error, reason} -> {:error, reason}
      end
    else
      {:error, :action_store_configuration_missing}
    end
  end

  defp record_failed_attempt(assignment, opts, attempt_state, reason) do
    request_id = Keyword.get(opts, :request_id)
    root = Keyword.get(opts, :store_root, SymphonyElixir.Config.settings!().coordination.state_root)
    assignment_id = Map.get(assignment, "assignment_id")

    if is_binary(request_id) and is_binary(root) and is_binary(assignment_id) do
      metadata =
        planner_metadata(
          Map.get(attempt_state, :planner_result, %{}),
          Map.get(attempt_state, :context_result, %{})
        )
        |> Map.put("failure_code", failure_code(reason))

      case Store.record_planner_attempt(root, assignment_id, request_id, metadata) do
        {:ok, _record, _disposition} -> :ok
        {:error, store_reason} -> {:error, store_reason}
      end
    else
      :ok
    end
  end

  defp planner_metadata(planner_result, context_result) do
    decision = Map.get(planner_result, "decision")

    %{
      "context_digest" => Map.get(context_result, "context_digest"),
      "planner_config_digest" => Map.get(planner_result, "planner_config_digest"),
      "decision_digest" => if(is_map(decision), do: digest(decision), else: nil),
      "token_total" => Map.get(planner_result, "token_total"),
      "duration_ms" => Map.get(planner_result, "duration_ms")
    }
    |> Enum.reject(fn {_key, value} -> is_nil(value) end)
    |> Map.new()
  end

  defp failure_code({:issue_refresh_failed, _}), do: "issue_refresh_failed"
  defp failure_code(:planner_timeout), do: "planner_timeout"
  defp failure_code(:token_limit_exceeded), do: "planner_budget_exceeded"
  defp failure_code(:planner_output_too_large), do: "planner_output_invalid"
  defp failure_code(:invalid_planner_output), do: "planner_output_invalid"
  defp failure_code(:stale_context), do: "stale_context"
  defp failure_code(:planner_configuration_missing), do: "planner_unavailable"
  defp failure_code(:issue_fetcher_required), do: "issue_refresh_failed"
  defp failure_code(_), do: "coordination_failed"

  defp digest(value) do
    value
    |> Jason.encode!()
    |> then(&:crypto.hash(:sha256, &1))
    |> Base.encode16(case: :lower)
  end
end
