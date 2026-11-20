defmodule SymphonyElixir.CoordinationContractTest do
  use ExUnit.Case, async: true

  alias SymphonyElixir.Coordination.{AgentResult, Context, Decision, Dispatch, Policy, Store}
  alias SymphonyElixir.Tracker.Issue

  test "context is bounded, normalized and digest-stable" do
    evidence = evidence("review:1", "review")
    first = Context.build(assignment(), issue(), execution(), [evidence])
    second = Context.build(assignment(), %{issue() | labels: ["zeta", "alpha"]}, execution(), [evidence])

    assert {:ok, %{"context_digest" => digest, "context" => context} = result} = first
    assert {:ok, %{"context_digest" => ^digest}} = second
    assert context["schema"] == "symphony.coordination-context.v1"
    assert context["linear"]["labels"] == ["alpha", "zeta"]
    assert :ok == Context.verify(result)
  end

  test "context rejects oversized task text and unexpected evidence fields" do
    oversized_issue = %{issue() | description: String.duplicate("x", 16_385)}
    assert {:error, :context_too_large} = Context.build(assignment(), oversized_issue, execution(), [])

    malformed = Map.put(evidence("review:1", "review"), "local_path", "/private/path")
    assert {:error, :invalid_evidence} = Context.build(assignment(), issue(), execution(), [malformed])
  end

  test "context digest verification detects changed context" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [])
    changed = put_in(built, ["context", "linear", "state"], "Done")
    assert {:error, :invalid_context} = Context.verify(changed)
  end

  test "context verification rejects malformed and oversized persisted records" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [])

    malformed = put_in(built, ["context", "linear", "labels"], [:not_a_string])
    assert {:error, :invalid_context} = Context.verify(malformed)

    oversized = put_in(built, ["context", "linear", "description"], String.duplicate("x", 32_769))
    assert {:error, :invalid_context} = Context.verify(oversized)
  end

  test "context builder rejects invalid assignment, issue, execution and evidence inputs" do
    assignment = assignment()
    issue = issue()
    execution = execution()

    assert {:error, :context_too_large} =
             Context.build(assignment, issue, execution, [], max_context_bytes: 0)

    assert {:error, :invalid_context} = Context.build(nil, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "allowed_actions" => []}, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "allowed_roles" => []}, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "allowed_actions" => :invalid}, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "allowed_roles" => :invalid}, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "assignment_id" => 42}, issue, execution, [])
    assert {:error, :invalid_context} = Context.build(%{assignment | "assignment_id" => <<255>>}, issue, execution, [])

    assert {:ok, %{"context" => %{"allowed_targets" => []}}} =
             Context.build(Map.put(assignment, "allowed_targets", nil), issue, execution, [])

    assert {:error, :invalid_context} = Context.build(assignment, %{issue | id: " "}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | description: :invalid}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | updated_at: "unknown"}, execution, [])
    assert {:ok, _} = Context.build(assignment, %{issue | updated_at: nil}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | blocked_by: :invalid}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | blocked_by: ["not-a-blocker"]}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | blocked_by: [%{}]}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | blocked_by: [%{id: :bad}]}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, %{issue | labels: [:bad]}, execution, [])
    assert {:error, :invalid_context} = Context.build(assignment, issue, :invalid, [])
    assert {:error, :invalid_context} = Context.build(assignment, issue, Map.put(execution, "summary", :invalid), [])
    assert {:error, :invalid_context} = Context.build(assignment, issue, Map.put(execution, "unknown", true), [])
    assert {:error, :invalid_context} = Context.build(assignment, issue, execution, :invalid)

    invalid_evidence = [
      %{"ref" => "review:1", "kind" => "unknown", "status" => "ready", "summary" => "Review", "digest" => String.duplicate("a", 64)},
      %{"ref" => "review:1", "kind" => "review", "status" => "ready", "summary" => "Review"},
      %{"ref" => "review:1", "kind" => "review", "status" => "ready", "summary" => "Review", "digest" => 42},
      %{"ref" => " ", "kind" => "review", "status" => "ready", "summary" => "Review", "digest" => String.duplicate("a", 64)},
      :invalid
    ]

    Enum.each(Enum.take(invalid_evidence, 2), fn evidence ->
      assert {:error, :invalid_evidence} = Context.build(assignment, issue, execution, [evidence])
    end)

    assert {:error, :invalid_evidence} = Context.build(assignment, issue, execution, [Enum.at(invalid_evidence, 2)])
    assert {:error, :invalid_evidence} = Context.build(assignment, issue, execution, [:invalid])

    assert {:error, :invalid_context} = Context.build(assignment, issue, execution, Enum.to_list(1..51))
    assert {:error, :invalid_context} = Context.verify(%{})
  end

  test "context verifier validates persisted nested shapes before checking the digest" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [])

    malformed_contexts = [
      put_in(built, ["context", "allowed_actions"], []),
      put_in(built, ["context", "allowed_roles"], []),
      put_in(built, ["context", "linear"], nil),
      put_in(built, ["context", "linear", "labels"], :invalid),
      put_in(built, ["context", "linear", "blocked_by"], [%{"id" => nil, "identifier" => nil, "state" => nil}]),
      put_in(built, ["context", "linear", "blocked_by"], :invalid),
      put_in(built, ["context", "execution"], %{}),
      put_in(built, ["context", "execution"], :invalid),
      put_in(built, ["context", "evidence"], [%{"ref" => "bad"}]),
      put_in(built, ["context", "evidence"], :invalid),
      put_in(built, ["context", "allowed_actions"], :invalid),
      put_in(built, ["context", "allowed_scope"], :invalid),
      put_in(built, ["context", "execution", "summary"], %{"nested" => true}),
      put_in(built, ["context", "assignment_id"], <<255>>)
    ]

    Enum.each(malformed_contexts, fn malformed ->
      malformed = Map.put(malformed, "context_digest", String.duplicate("0", 64))
      assert {:error, :invalid_context} = Context.verify(malformed)
    end)
  end

  test "decision binds the context and cannot expand roles, targets or scope" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)

    assert {:ok, ^decision} = Decision.validate(decision, built)
    assert {:error, :invalid_decision} = Decision.validate(Map.put(decision, "extra", true), built)
    assert {:error, :invalid_decision} = Decision.validate(%{decision | "action" => "publish"}, built)
    assert {:error, :invalid_decision} = Decision.validate(%{decision | "agent_role" => "publisher"}, built)

    assert {:error, :unauthorized_target} =
             Decision.validate(%{decision | "action" => "delegate", "target_agent" => "other"}, built)

    assert {:error, :invalid_decision} =
             Decision.validate(%{decision | "proposed_scope" => ["outside-scope"]}, built)

    assert {:error, :invalid_decision} =
             Decision.validate(%{decision | "evidence_refs" => ["review:missing"]}, built)

    assert {:error, :invalid_decision} = Decision.validate(decision, built, max_prompt_bytes: 10)

    assert {:error, :invalid_context} =
             Decision.validate(decision, put_in(built, ["context", "linear", "state"], "Done"))
  end

  test "decision rejects malformed optional values and accepts an unassigned delegate target" do
    assignment = Map.put(assignment(), "allowed_targets", ["specialist-1"])
    assert {:ok, built} = Context.build(assignment, issue(), execution(), [])
    decision = valid_decision(built)

    delegate = %{
      decision
      | "action" => "delegate",
        "agent_role" => "coding",
        "target_agent" => nil,
        "evidence_refs" => []
    }

    assert {:ok, ^delegate} = Decision.validate(delegate, built)

    invalid_decisions = [
      Map.put(decision, "prompt", :not_text),
      Map.put(decision, "reason", " "),
      Map.put(decision, "expected_result", nil),
      Map.put(decision, "evidence_refs", :not_a_list),
      Map.put(decision, "proposed_scope", ["withdrawal", "withdrawal"]),
      Map.put(decision, "target_agent", "unexpected-target")
    ]

    Enum.each(invalid_decisions, fn invalid ->
      assert {:error, error} = Decision.validate(invalid, built)
      assert error in [:invalid_decision, :unauthorized_target]
    end)

    assert {:error, :invalid_decision} = Decision.validate(nil, built)
    assert {:error, :invalid_decision} = Decision.validate(decision, built, max_prompt_bytes: 0)
  end

  test "host policy revalidates issue eligibility, snapshot, action and role before dispatch" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)
    eligible_issue = %{issue() | dispatchable: true}
    policy = [active_states: ["In Progress"], required_labels: [], enabled_roles: ["reviewer"]]

    assert {:ok, ^decision} = Policy.authorize(decision, built, eligible_issue, policy)

    assert {:error, :issue_identity_mismatch} =
             Policy.authorize(decision, built, %{eligible_issue | id: "other-id"}, policy)

    assert {:error, :issue_not_active} =
             Policy.authorize(decision, built, %{eligible_issue | state: "Done"}, policy)

    assert {:error, :issue_not_routable} =
             Policy.authorize(decision, built, %{eligible_issue | dispatchable: false}, policy)

    assert {:error, :stale_context} =
             Policy.authorize(decision, built, %{eligible_issue | title: "Changed after planning"}, policy)

    assert {:error, :stale_context} =
             Policy.authorize(
               decision,
               built,
               %{eligible_issue | description: String.duplicate("x", 16_385)},
               policy
             )

    delegate = %{decision | "action" => "delegate", "target_agent" => nil, "evidence_refs" => []}

    assert {:error, :action_not_enabled} = Policy.authorize(delegate, built, eligible_issue, policy)
    assert {:error, :role_not_enabled} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_roles, []))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_actions, :invalid))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_roles, :invalid))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :active_states, :invalid))
    assert {:error, :issue_not_active} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :active_states, [42]))
    assert {:error, :invalid_decision} = Policy.authorize(:invalid, built, eligible_issue, policy)
    assert {:error, :invalid_decision} = Policy.authorize(decision, built, :not_an_issue, policy)
  end

  test "dispatch preparation persists one authorized intent without executing it" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)
    root = Path.join(System.tmp_dir!(), "symphony-coordination-dispatch-#{System.unique_integer([:positive])}")
    issue = %{issue() | dispatchable: true}
    policy = [active_states: ["In Progress"], required_labels: [], enabled_roles: ["reviewer"]]

    assert {:ok, intent, :created} =
             Dispatch.prepare_action(root, "assignment-123", "request-1", decision, built, issue, policy)

    assert intent["status"] == "intent"

    assert {:ok, ^intent, :existing} =
             Dispatch.prepare_action(root, "assignment-123", "request-1", decision, built, issue, policy)

    assert {:ok, [^intent]} = Store.list_actions(root, "assignment-123")

    assert {:error, :assignment_mismatch} =
             Dispatch.prepare_action(root, "other-assignment", "request-2", decision, built, issue, policy)

    assert {:error, :issue_not_active} =
             Dispatch.prepare_action(root, "assignment-123", "request-3", decision, built, %{issue | state: "Done"}, policy)

    assert {:error, :invalid_action} =
             Dispatch.prepare_action(root, "assignment-123", "request-4", decision, built, issue, :invalid)

    File.rm_rf!(root)
  end

  test "agent result validates shape without treating claims as evidence" do
    result = %{
      "schema" => "symphony.agent-result.v1",
      "assignment_id" => "assignment-123",
      "agent_role" => "coding",
      "outcome" => "review_requested",
      "summary" => "Implementation is ready for review.",
      "candidate" => %{
        "commit" => String.duplicate("a", 40),
        "tree" => String.duplicate("b", 40),
        "base_commit" => String.duplicate("c", 40)
      },
      "findings" => [],
      "requests" => [%{"type" => "independent_review", "scope" => "withdrawal"}],
      "evidence_refs" => ["tests:withdrawal"]
    }

    assert {:ok, ^result} = AgentResult.validate(result, "assignment-123", ["coding", "reviewer"])

    malformed = put_in(result, ["candidate", "commit"], "agent-claim")
    assert {:error, :invalid_agent_result} = AgentResult.validate(malformed, "assignment-123", ["coding"])
    assert {:error, :invalid_agent_result} = AgentResult.validate(result, "assignment-123", ["reviewer"])
  end

  test "agent result rejects malformed fields across candidate, finding and request shapes" do
    base = %{
      "schema" => "symphony.agent-result.v1",
      "assignment_id" => "assignment-123",
      "agent_role" => "coding",
      "outcome" => "completed",
      "summary" => "Work completed.",
      "candidate" => nil,
      "findings" => [],
      "requests" => [],
      "evidence_refs" => []
    }

    finding = %{
      "id" => "F-1",
      "severity" => "high",
      "summary" => "A retry can duplicate the operation.",
      "evidence_refs" => ["review:retry"]
    }

    request = %{"type" => "independent_review", "scope" => "retry invariant"}

    assert {:ok, ^base} = AgentResult.validate(base, "assignment-123", ["coding"])

    assert {:ok, _} =
             AgentResult.validate(
               %{base | "findings" => [finding], "requests" => [request], "evidence_refs" => ["review:retry"]},
               "assignment-123",
               ["coding"]
             )

    invalid_results = [
      Map.put(base, "candidate", "unverified"),
      Map.put(base, "candidate", %{"commit" => String.duplicate("a", 40)}),
      Map.put(base, "findings", [%{finding | "severity" => "unknown"}]),
      Map.put(base, "findings", [%{finding | "evidence_refs" => ["review:missing"]}]),
      Map.put(base, "findings", [%{"unexpected" => true}]),
      Map.put(base, "findings", Enum.to_list(1..51)),
      Map.put(base, "requests", [%{request | "type" => "publish"}]),
      Map.put(base, "requests", [Map.delete(request, "scope")]),
      Map.put(base, "requests", :not_a_list),
      Map.put(base, "requests", Enum.to_list(1..21)),
      Map.put(base, "evidence_refs", [""]),
      Map.put(base, "evidence_refs", ["duplicate", "duplicate"]),
      Map.put(base, "evidence_refs", :not_a_list),
      Map.put(base, "summary", :not_text),
      Map.put(base, "summary", <<255>>),
      Map.put(base, "summary", " "),
      Map.put(base, "unexpected", true)
    ]

    Enum.each(invalid_results, fn invalid ->
      assert {:error, :invalid_agent_result} = AgentResult.validate(invalid, "assignment-123", ["coding"])
    end)

    assert {:error, :invalid_agent_result} = AgentResult.validate([], "assignment-123", ["coding"])
  end

  defp assignment do
    %{
      "assignment_id" => "assignment-123",
      "policy_version" => "coordination-policy-v1",
      "allowed_actions" => ["continue", "delegate", "request_review", "block"],
      "allowed_roles" => ["coding", "reviewer"],
      "allowed_targets" => [],
      "allowed_scope" => ["withdrawal", "invariants"]
    }
  end

  defp issue do
    %Issue{
      id: "linear-uuid-123",
      identifier: "PRO-123",
      title: "Implement withdrawal invariant",
      description: "Acceptance criteria: preserve the withdrawal invariant.",
      state: "In Progress",
      labels: ["zeta", "alpha"],
      blocked_by: [%{id: "blocker-2", identifier: "PRO-2", state: "Done"}],
      updated_at: ~U[2026-11-17 10:00:00Z]
    }
  end

  defp execution do
    %{
      "execution_id" => "execution-123",
      "agent_role" => "coding",
      "status" => "completed",
      "outcome" => "turn_completed",
      "summary" => "Worker reported a candidate."
    }
  end

  defp evidence(ref, kind) do
    %{
      "ref" => ref,
      "kind" => kind,
      "status" => "available",
      "summary" => "Digest-bound evidence summary.",
      "digest" => String.duplicate("d", 64)
    }
  end

  defp valid_decision(context) do
    %{
      "schema" => "symphony.coordinator-decision.v1",
      "assignment_id" => "assignment-123",
      "context_digest" => context["context_digest"],
      "action" => "request_review",
      "agent_role" => "reviewer",
      "target_agent" => nil,
      "prompt" => "Review the candidate against the withdrawal invariant.",
      "reason" => "The worker supplied a candidate identity for review.",
      "expected_result" => "Independent findings bound to the candidate.",
      "evidence_refs" => ["review:1"],
      "proposed_scope" => ["withdrawal"],
      "confidence" => "high"
    }
  end
end
