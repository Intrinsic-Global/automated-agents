defmodule SymphonyElixir.CoordinationCoordinatorTest do
  use SymphonyElixir.TestSupport

  alias SymphonyElixir.Coordination.Coordinator

  test "plans from bounded context, refreshes Linear, and records one authorized intent" do
    issue = eligible_issue()
    assignment = assignment()
    root = temp_root()

    planner = fn context, _issue ->
      send(self(), {:planned, context["context_digest"]})
      {:ok, %{"decision" => decision(assignment, context)}}
    end

    assert {:ok, result} =
             Coordinator.evaluate(assignment, issue, execution(), [],
               planner: planner,
               issue_fetcher: fn id ->
                 assert id == issue.id
                 {:ok, issue}
               end,
               store_root: root,
               request_id: "trigger-123",
               active_states: ["In Progress"],
               required_labels: [],
               enabled_roles: ["reviewer"]
             )

    assert_receive {:planned, planned_digest}
    assert result["context_digest"] == planned_digest
    assert result["disposition"] == :created
    assert result["action"]["status"] == "intent"
    assert result["action"]["request_id"] == "trigger-123"
    assert result["action"]["decision"]["action"] == "request_review"

    File.rm_rf!(root)
  end

  test "does not persist when Linear refresh fails or the issue changed" do
    issue = eligible_issue()
    assignment = assignment()
    root = temp_root()
    planner = fn context, _issue -> {:ok, %{"decision" => decision(assignment, context)}} end

    opts = [
      planner: planner,
      store_root: root,
      request_id: "trigger-123",
      active_states: ["In Progress"],
      required_labels: [],
      enabled_roles: ["reviewer"]
    ]

    assert {:error, {:issue_refresh_failed, :offline}} =
             Coordinator.evaluate(assignment, issue, execution(), [], Keyword.put(opts, :issue_fetcher, fn _id -> {:error, :offline} end))

    changed = %{issue | title: "Changed after planning"}

    assert {:error, :stale_context} =
             Coordinator.evaluate(assignment, issue, execution(), [], Keyword.put(opts, :issue_fetcher, fn _id -> {:ok, changed} end))

    assert {:ok, []} = SymphonyElixir.Coordination.Store.list_actions(root, "assignment-123")
    File.rm_rf!(root)
  end

  defp assignment do
    %{
      "assignment_id" => "assignment-123",
      "policy_version" => "coordination-policy-v1",
      "allowed_actions" => ["continue", "request_review", "block"],
      "allowed_roles" => ["coding", "reviewer"],
      "allowed_targets" => [],
      "allowed_scope" => ["withdrawal"]
    }
  end

  defp decision(assignment, context) do
    %{
      "schema" => "symphony.coordinator-decision.v1",
      "assignment_id" => assignment["assignment_id"],
      "context_digest" => context["context_digest"],
      "action" => "request_review",
      "agent_role" => "reviewer",
      "target_agent" => nil,
      "prompt" => "Review the candidate.",
      "reason" => "The candidate is ready.",
      "expected_result" => "Independent findings.",
      "evidence_refs" => [],
      "proposed_scope" => ["withdrawal"],
      "confidence" => "high"
    }
  end

  defp execution, do: %{"status" => "completed", "summary" => "Candidate ready."}

  defp eligible_issue do
    %SymphonyElixir.Tracker.Issue{
      id: "linear-uuid-123",
      identifier: "PRO-123",
      title: "Implement withdrawal invariant",
      description: "Preserve the withdrawal invariant.",
      state: "In Progress",
      dispatchable: true,
      labels: [],
      blocked_by: [],
      updated_at: ~U[2026-11-17 10:00:00Z]
    }
  end

  defp temp_root do
    Path.join(System.tmp_dir!(), "symphony-coordination-test-#{System.unique_integer([:positive])}")
  end
end
