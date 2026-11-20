defmodule SymphonyElixir.Coordination.Coordinator do
  @moduledoc """
  Evaluates one coordination trigger and records an authorized action intent.

  Planning is kept separate from execution. The caller supplies a fresh-issue
  fetcher and may inject a planner for tests; this module never dispatches a
  worker or mutates tracker, review, staging, or repository state.
  """

  alias SymphonyElixir.Coordination.{Context, Dispatch, Planner}
  alias SymphonyElixir.Tracker.Issue

  @default_actions ["continue", "request_review", "block"]

  @spec evaluate(map(), Issue.t(), map(), [map()], keyword()) ::
          {:ok, map()} | {:error, atom() | term()}
  def evaluate(assignment, %Issue{} = issue, execution, evidence, opts)
      when is_map(assignment) and is_map(execution) and is_list(evidence) and is_list(opts) do
    with {:ok, context_result} <- Context.build(assignment, issue, execution, evidence),
         {:ok, planner_result} <- run_planner(context_result, issue, opts),
         {:ok, refreshed_issue} <- fetch_current_issue(issue, opts),
         {:ok, action, disposition} <- persist_action(planner_result, context_result, refreshed_issue, opts) do
      {:ok,
       %{
         "action" => action,
         "planner" => planner_result,
         "context_digest" => context_result["context_digest"],
         "issue_updated_at" => refreshed_issue.updated_at,
         "disposition" => disposition
       }}
    end
  end

  def evaluate(_assignment, _issue, _execution, _evidence, _opts),
    do: {:error, :invalid_coordination_input}

  defp run_planner(context_result, issue, opts) do
    case Keyword.get(opts, :planner) do
      planner when is_function(planner, 2) ->
        planner.(context_result, issue)

      nil ->
        Planner.run(
          context_result,
          issue,
          Keyword.fetch!(opts, :planner_workspace),
          Keyword.fetch!(opts, :planner_codex_home)
        )

      _ ->
        {:error, :invalid_planner}
    end
  rescue
    KeyError -> {:error, :planner_configuration_missing}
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
    root = Keyword.get(opts, :store_root)

    if is_binary(request_id) and is_binary(root) do
      assignment_id = context_result["context"]["assignment_id"]
      decision = Map.get(planner_result, "decision")

      dispatch_opts = [
        enabled_actions: Keyword.get(opts, :enabled_actions, @default_actions),
        enabled_roles: Keyword.get(opts, :enabled_roles, []),
        active_states: Keyword.get(opts, :active_states),
        required_labels: Keyword.get(opts, :required_labels)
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
end
