defmodule SymphonyElixir.Coordination.Dispatch do
  @moduledoc """
  Revalidates a planner decision and durably records its action intent.

  External execution is deliberately left to the existing host-owned worker,
  reviewer, and qualification paths.
  """

  alias SymphonyElixir.Coordination.{Policy, Store}
  alias SymphonyElixir.Tracker.Issue

  @spec prepare_action(Path.t(), String.t(), String.t(), map(), map(), Issue.t(), keyword()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def prepare_action(root, assignment_id, request_id, decision, context_result, %Issue{} = refreshed_issue, opts)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_map(decision) and
             is_map(context_result) and is_list(opts) do
    with {:ok, authorized} <- Policy.authorize(decision, context_result, refreshed_issue, opts),
         true <- authorized["assignment_id"] == assignment_id do
      Store.prepare_action(
        root,
        assignment_id,
        request_id,
        authorized,
        Keyword.get(opts, :planner_metadata),
        context_result
      )
    else
      false -> {:error, :assignment_mismatch}
      {:error, reason} -> {:error, reason}
    end
  end

  def prepare_action(_root, _assignment_id, _request_id, _decision, _context_result, _issue, _opts),
    do: {:error, :invalid_action}
end
