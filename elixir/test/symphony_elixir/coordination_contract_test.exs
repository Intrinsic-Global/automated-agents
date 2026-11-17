defmodule SymphonyElixir.CoordinationContractTest do
  use ExUnit.Case, async: true

  alias SymphonyElixir.Coordination.{AgentResult, Context, Decision}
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
