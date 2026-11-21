defmodule SymphonyElixir.CoordinationBudgetTest do
  use ExUnit.Case, async: true

  alias SymphonyElixir.Coordination.Budget

  @settings %{
    enabled_actions: ["continue", "request_review", "block"],
    max_agent_executions: 3,
    max_consecutive_no_progress: 2,
    max_review_cycles: 2,
    max_delegation_depth: 2,
    max_total_tokens_per_assignment: 0,
    max_active_age_ms: 3_600_000,
    now: ~U[2026-11-21 12:00:00Z]
  }

  test "agent execution ceiling removes further continuation" do
    results = [result("tree-3", ["tests:v3"]), result("tree-2", ["tests:v2"]), result("tree-1", [])]

    assert {:ok, ["request_review", "block"]} = Budget.allowed_actions(results, [], @settings)
  end

  test "no-progress ceiling ignores unverified evidence references" do
    repeated = result("tree-1", ["tests:v1"])

    assert {:error, :no_progress_budget_exhausted} =
             Budget.allowed_actions([repeated, repeated, repeated], [], @settings)

    changed_reference = result("tree-1", ["tests:v2"])

    assert {:error, :no_progress_budget_exhausted} =
             Budget.allowed_actions([changed_reference, repeated, repeated], [], @settings)

    assert {:ok, _actions} = Budget.allowed_actions([result("tree-2", ["tests:v1"]), repeated], [], @settings)
  end

  test "candidate-less and unverified structured results count as no progress" do
    no_candidate = agent_claim("agent_claim")
    unverified = agent_claim("agent_claim_unverified")

    assert {:error, :no_progress_budget_exhausted} =
             Budget.allowed_actions([no_candidate, no_candidate, no_candidate], [], @settings)

    assert {:error, :no_progress_budget_exhausted} =
             Budget.allowed_actions([unverified, unverified, unverified], [], @settings)
  end

  test "delegation depth and qualified cumulative token budgets constrain worker actions" do
    history = [
      %{"decision" => %{"action" => "reconcile"}},
      %{"decision" => %{"action" => "delegate"}},
      %{"decision" => %{"action" => "continue"}},
      %{"decision" => %{"action" => "delegate"}}
    ]

    actions = ["continue", "delegate", "reconcile", "request_review", "block"]
    enabled = %{@settings | enabled_actions: actions}
    assert {:ok, ["continue", "request_review", "block"]} = Budget.allowed_actions([], history, enabled)

    token_limited = %{enabled | max_total_tokens_per_assignment: 150}
    results = [token_result(result("tree-2", []), 100), token_result(result("tree-1", []), 50)]

    assert {:ok, ["request_review", "block"]} = Budget.allowed_actions(results, [], token_limited)
    assert {:error, :token_usage_unavailable} = Budget.allowed_actions([result("tree-1", [])], [], token_limited)
  end

  test "review cycle ceiling removes another review request" do
    actions = [
      %{"decision" => %{"action" => "request_review"}},
      %{"decision" => %{"action" => "continue"}},
      %{"decision" => %{"action" => "request_review"}}
    ]

    assert {:ok, ["continue", "block"]} = Budget.allowed_actions([], actions, @settings)
  end

  test "assignment age ceiling blocks an expired coordination cycle" do
    old_result = result("tree-1", ["tests:v1"])
    old_result = Map.put(old_result, "recorded_at", "2026-11-21T10:00:00Z")

    assert {:error, :active_age_budget_exhausted} =
             Budget.allowed_actions([old_result], [], @settings)

    current_result = Map.put(old_result, "recorded_at", "2026-11-21T11:30:00Z")
    assert {:ok, _actions} = Budget.allowed_actions([current_result], [], @settings)
  end

  test "malformed history fails closed" do
    assert {:error, :invalid_budget_state} = Budget.allowed_actions([:bad], [], @settings)
    assert {:error, :invalid_budget_state} = Budget.allowed_actions([], [], %{})
    assert {:error, :invalid_budget_state} = Budget.allowed_actions(:bad, [], @settings)
    assert {:error, :invalid_budget_state} = Budget.allowed_actions([%{"result" => %{}}], [], @settings)
    assert {:error, :invalid_budget_state} = Budget.allowed_actions([%{"recorded_at" => "bad"}], [], @settings)

    assert {:ok, _actions} =
             Budget.allowed_actions(
               [%{"recorded_at" => "2026-11-21T11:30:00Z", "result" => %{"status" => "unstructured_result"}}],
               [],
               @settings
             )
  end

  defp result(tree, references) do
    %{
      "execution_id" => "execution-#{tree}",
      "recorded_at" => "2026-11-21T11:30:00Z",
      "result" => %{
        "status" => "agent_claim",
        "candidate_evidence" => %{"tree" => tree},
        "result" => %{"evidence_refs" => references}
      }
    }
  end

  defp agent_claim(status) do
    %{
      "execution_id" => "execution-#{status}",
      "recorded_at" => "2026-11-21T11:30:00Z",
      "result" => %{
        "status" => status,
        "result" => %{"outcome" => "candidate_ready", "evidence_refs" => []}
      }
    }
  end

  defp token_result(record, token_total) do
    Map.merge(record, %{"token_total" => token_total, "token_usage_known" => true})
  end
end
