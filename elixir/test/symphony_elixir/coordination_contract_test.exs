defmodule SymphonyElixir.CoordinationContractTest do
  use ExUnit.Case, async: false

  alias SymphonyElixir.Coordination.{AgentResult, Context, Decision, Dispatch, Policy, Store}
  alias SymphonyElixir.Tracker.Issue

  test "agent result schema binds the configured lane role" do
    assert AgentResult.output_schema()["properties"]["agent_role"]["enum"] == ["coding"]

    assert AgentResult.output_schema("coding-researcher-challenges")["properties"]["agent_role"]["enum"] ==
             ["coding-researcher-challenges"]
  end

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

  test "context includes bounded recent Linear comments as task data" do
    comments =
      Enum.map(1..10, fn index ->
        %{
          "body" => "review finding #{index}",
          "created_at" => DateTime.add(~U[2026-11-17 10:00:00Z], index, :second),
          "user_id" => "reviewer-#{index}"
        }
      end)

    assert {:ok, context_result} = Context.build(assignment(), %{issue() | comments: comments}, execution(), [])
    assert :ok = Context.verify(context_result)

    recent = get_in(context_result, ["context", "linear", "comments"])
    assert length(recent) == 8
    assert hd(recent)["body"] == "review finding 10"

    malformed_issue = %{issue() | comments: [%{"body" => String.duplicate("x", 2_049)}]}
    assert {:error, :context_too_large} = Context.build(assignment(), malformed_issue, execution(), [])

    malformed_comments = [
      :invalid,
      %{"body" => "finding", "created_at" => " "},
      %{"body" => "finding", "created_at" => 42},
      %{"body" => "finding", "user_id" => <<255>>}
    ]

    Enum.each(malformed_comments, fn comment ->
      assert {:error, :invalid_context} =
               Context.build(assignment(), %{issue() | comments: [comment]}, execution(), [])
    end)

    oversized_comment = %{"body" => String.duplicate("x", 2_049)}
    assert {:error, :context_too_large} = Context.build(assignment(), %{issue() | comments: [oversized_comment]}, execution(), [])

    assert {:error, :invalid_context} =
             Context.build(assignment(), %{issue() | comments: Enum.to_list(1..21)}, execution(), [])

    assert {:error, :invalid_context} = Context.build(assignment(), %{issue() | comments: :invalid}, execution(), [])
  end

  test "context carries validated agent findings and requests into planning input" do
    reported =
      Map.merge(execution(), %{
        "findings" => [
          %{
            "id" => "F-03",
            "severity" => "high",
            "summary" => "Retry may repeat the transfer.",
            "evidence_refs" => ["test:withdrawal-retry"]
          }
        ],
        "requests" => [%{"type" => "specialist_investigation", "scope" => "retry idempotency"}]
      })

    assert {:ok, result} = Context.build(assignment(), issue(), reported, [])
    assert :ok = Context.verify(result)
    assert get_in(result, ["context", "execution", "findings"]) == reported["findings"]
    assert get_in(result, ["context", "execution", "requests"]) == reported["requests"]

    invalid_requests = [%{"type" => "publish", "scope" => "main"}]
    assert {:error, :invalid_context} = Context.build(assignment(), issue(), Map.put(reported, "requests", invalid_requests), [])
  end

  test "context verification rejects malformed and oversized persisted records" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [])

    malformed = put_in(built, ["context", "linear", "labels"], [:not_a_string])
    assert {:error, :invalid_context} = Context.verify(malformed)

    oversized = put_in(built, ["context", "linear", "description"], String.duplicate("x", 32_769))
    assert {:error, :invalid_context} = Context.verify(oversized)

    comments_over_limit =
      put_in(
        built,
        ["context", "linear", "comments"],
        Enum.map(1..9, &%{"body" => "comment #{&1}", "created_at" => nil, "user_id" => nil})
      )

    assert {:error, :invalid_context} = Context.verify(comments_over_limit)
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
    assert {:error, :invalid_context} = Context.build(assignment, issue, Map.put(execution, "findings", :invalid), [])
    assert {:error, :invalid_context} = Context.build(assignment, issue, Map.put(execution, "requests", :invalid), [])
    malformed_finding = %{"id" => "F-1", "severity" => "unknown", "summary" => "bad", "evidence_refs" => []}
    assert {:error, :invalid_context} = Context.build(assignment, issue, Map.put(execution, "findings", [malformed_finding]), [])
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
      put_in(built, ["context", "execution", "findings"], :invalid),
      put_in(built, ["context", "execution", "requests"], :invalid),
      put_in(built, ["context", "assignment_id"], <<255>>)
    ]

    Enum.each(malformed_contexts, fn malformed ->
      malformed = Map.put(malformed, "context_digest", String.duplicate("0", 64))
      assert {:error, :invalid_context} = Context.verify(malformed)
    end)
  end

  test "decision binds the context and cannot expand roles, targets or scope" do
    assert {:ok, built} =
             Context.build(
               Map.put(assignment(), "allowed_targets", ["coding"]),
               issue(),
               execution(),
               [evidence("review:1", "review")]
             )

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

  test "decision rejects malformed optional values and requires an authorized delegate target" do
    assignment =
      assignment()
      |> Map.put("allowed_targets", ["coding"])
      |> Map.update!("allowed_actions", &(&1 ++ ["reconcile"]))

    assert {:ok, built} = Context.build(assignment, issue(), execution(), [])
    decision = valid_decision(built)

    delegate = %{
      decision
      | "action" => "delegate",
        "agent_role" => "coding",
        "target_agent" => "coding",
        "evidence_refs" => []
    }

    assert {:ok, ^delegate} = Decision.validate(delegate, built)
    assert {:error, :delegate_target_required} = Decision.validate(%{delegate | "target_agent" => nil}, built)

    reconcile = %{delegate | "action" => "reconcile"}
    assert {:ok, ^reconcile} = Decision.validate(reconcile, built)
    assert {:error, :delegate_target_required} = Decision.validate(%{reconcile | "target_agent" => nil}, built)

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
    assert {:ok, built} =
             Context.build(
               Map.put(assignment(), "allowed_targets", ["coding"]),
               issue(),
               execution(),
               [evidence("review:1", "review")]
             )

    decision = valid_decision(built)
    eligible_issue = %{issue() | dispatchable: true}

    policy = [
      active_states: ["In Progress"],
      required_labels: [],
      review_states: ["In Progress"],
      review_required_labels: [],
      enabled_roles: ["reviewer"]
    ]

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

    delegate = %{decision | "action" => "delegate", "target_agent" => "coding", "evidence_refs" => []}

    assert {:error, :action_not_enabled} = Policy.authorize(delegate, built, eligible_issue, policy)

    assert {:ok, reviewer_target_context} =
             Context.build(
               Map.put(assignment(), "allowed_targets", ["reviewer"]),
               issue(),
               execution(),
               [evidence("review:1", "review")]
             )

    reviewer_delegate = %{
      delegate
      | "context_digest" => reviewer_target_context["context_digest"],
        "target_agent" => "reviewer",
        "agent_role" => "coding"
    }

    assert {:error, :unauthorized_target} =
             Policy.authorize(
               reviewer_delegate,
               reviewer_target_context,
               eligible_issue,
               Keyword.merge(policy, enabled_roles: ["coding"], enabled_actions: ["delegate"])
             )

    assert {:error, :role_not_enabled} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_roles, []))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_actions, :invalid))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :enabled_roles, :invalid))
    assert {:error, :invalid_policy} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :review_states, :invalid))
    assert {:error, :issue_not_active} = Policy.authorize(decision, built, eligible_issue, Keyword.put(policy, :review_states, [42]))
    assert {:error, :invalid_decision} = Policy.authorize(:invalid, built, eligible_issue, policy)
    assert {:error, :invalid_decision} = Policy.authorize(decision, built, :not_an_issue, policy)

    review_issue = %{
      eligible_issue
      | state: "In Review",
        labels: ["symphony-pilot", "symphony-pilot-review"]
    }

    assert {:ok, review_context} =
             Context.build(assignment(), review_issue, execution(), [evidence("review:1", "review")])

    review_decision = valid_decision(review_context)

    review_policy = [
      review_states: ["In Review"],
      review_required_labels: ["symphony-pilot", "symphony-pilot-review"],
      enabled_actions: ["request_review"],
      enabled_roles: ["reviewer"]
    ]

    assert {:ok, ^review_decision} =
             Policy.authorize(review_decision, review_context, review_issue, review_policy)

    assert {:error, :issue_not_routable} =
             Policy.authorize(
               review_decision,
               review_context,
               %{review_issue | labels: ["symphony-pilot"]},
               review_policy
             )
  end

  test "complete requires host qualification for the exact reproduced candidate" do
    candidate = String.duplicate("a", 40)
    candidate_evidence = evidence("candidate:" <> candidate, "candidate")
    candidate_evidence = %{candidate_evidence | "status" => "independently_reproduced"}
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [candidate_evidence])

    decision = %{
      valid_decision(built)
      | "action" => "complete",
        "agent_role" => "coding",
        "evidence_refs" => [candidate_evidence["ref"]]
    }

    policy = [
      active_states: ["In Progress"],
      required_labels: [],
      enabled_roles: ["coding"],
      enabled_actions: ["complete"],
      completion_check: fn _issue -> {:ok, %{"status" => "eligible", "candidate" => candidate}} end
    ]

    eligible_issue = %{issue() | dispatchable: true}
    assert {:ok, ^decision} = Policy.authorize(decision, built, eligible_issue, policy)

    mismatched =
      Keyword.put(policy, :completion_check, fn _issue ->
        {:ok, %{"status" => "eligible", "candidate" => String.duplicate("b", 40)}}
      end)

    assert {:error, :completion_candidate_mismatch} =
             Policy.authorize(decision, built, eligible_issue, mismatched)

    blocked = Keyword.put(policy, :completion_check, fn _issue -> {:ok, %{"status" => "blocked"}} end)
    assert {:error, :completion_not_qualified} = Policy.authorize(decision, built, eligible_issue, blocked)

    missing_candidate =
      Keyword.put(policy, :completion_check, fn _issue -> {:ok, %{"status" => "eligible"}} end)

    assert {:error, :completion_candidate_missing} =
             Policy.authorize(decision, built, eligible_issue, missing_candidate)

    old_enforce = System.get_env("SYMPHONY_ELIGIBILITY_ENFORCE")
    old_script = System.get_env("SYMPHONY_ELIGIBILITY_SCRIPT")
    script = Path.join(System.tmp_dir!(), "coordination-eligibility-#{System.unique_integer([:positive])}.py")
    File.write!(script, "print('" <> Jason.encode!(%{"status" => "eligible", "candidate" => candidate}) <> "')\n")

    on_exit(fn ->
      restore_env("SYMPHONY_ELIGIBILITY_ENFORCE", old_enforce)
      restore_env("SYMPHONY_ELIGIBILITY_SCRIPT", old_script)
      File.rm(script)
    end)

    System.put_env("SYMPHONY_ELIGIBILITY_ENFORCE", "1")
    System.put_env("SYMPHONY_ELIGIBILITY_SCRIPT", script)
    policy_without_callback = Keyword.delete(policy, :completion_check)
    assert {:ok, ^decision} = Policy.authorize(decision, built, eligible_issue, policy_without_callback)
  end

  test "completion is offered to the planner only when host preflight says eligible" do
    actions = ["continue", "complete", "block"]

    eligible = fn _issue -> {:ok, %{"status" => "eligible"}} end
    blocked = fn _issue -> {:ok, %{"status" => "blocked"}} end
    unavailable = fn _issue -> {:error, :unavailable} end
    unexpected = fn _issue -> flunk("must not run completion preflight") end

    assert Policy.restrict_completion_action(actions, issue(), completion_check: eligible) == actions

    assert Policy.restrict_completion_action(actions, issue(), completion_check: blocked) == ["continue", "block"]

    assert Policy.restrict_completion_action(actions, issue(), completion_check: unavailable) == ["continue", "block"]

    assert Policy.restrict_completion_action(["continue"], issue(), completion_check: unexpected) == ["continue"]
    assert Policy.restrict_completion_action(actions, :invalid, []) == actions
  end

  test "host policy rejects a coordinator role that does not match its action" do
    issue = %{issue() | dispatchable: true}
    assert {:ok, built} = Context.build(assignment(), issue, execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)

    policy = [
      active_states: ["In Progress"],
      required_labels: [],
      review_states: ["In Progress"],
      review_required_labels: [],
      enabled_roles: ["coding", "reviewer"]
    ]

    assert {:error, :role_action_mismatch} =
             Policy.authorize(%{decision | "action" => "continue"}, built, issue, policy)

    assert {:ok, _blocked_decision} =
             Policy.authorize(%{decision | "action" => "block", "agent_role" => "coding"}, built, issue, policy)

    review_issue = %{
      issue
      | state: "In Review",
        labels: ["symphony-pilot", "symphony-pilot-review"]
    }

    assert {:ok, review_context} =
             Context.build(assignment(), review_issue, execution(), [evidence("review:1", "review")])

    review_decision = valid_decision(review_context)

    assert {:error, :role_action_mismatch} =
             Policy.authorize(%{review_decision | "agent_role" => "coding"}, review_context, review_issue,
               review_states: ["In Review"],
               review_required_labels: ["symphony-pilot", "symphony-pilot-review"],
               enabled_actions: ["request_review"],
               enabled_roles: ["coding", "reviewer"]
             )
  end

  test "reconcile is restricted to configured non-review specialist targets" do
    assignment =
      assignment()
      |> Map.put("allowed_actions", assignment()["allowed_actions"] ++ ["reconcile"])
      |> Map.put("allowed_targets", ["coding-specialist"])

    issue = %{issue() | dispatchable: true}
    assert {:ok, built} = Context.build(assignment, issue, execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)

    reconcile = %{
      decision
      | "action" => "reconcile",
        "agent_role" => "coding",
        "target_agent" => "coding-specialist"
    }

    policy = [
      active_states: ["In Progress"],
      required_labels: [],
      enabled_actions: ["reconcile"],
      enabled_roles: ["coding"]
    ]

    assert {:ok, ^reconcile} = Policy.authorize(reconcile, built, issue, policy)

    assert {:error, :unauthorized_target} =
             Policy.authorize(%{reconcile | "target_agent" => "reviewer"}, built, issue, policy)
  end

  test "dispatch preparation persists one authorized intent without executing it" do
    assert {:ok, built} = Context.build(assignment(), issue(), execution(), [evidence("review:1", "review")])
    decision = valid_decision(built)
    root = Path.join(System.tmp_dir!(), "symphony-coordination-dispatch-#{System.unique_integer([:positive])}")
    issue = %{issue() | dispatchable: true}

    policy = [
      active_states: ["In Progress"],
      required_labels: [],
      review_states: ["In Progress"],
      review_required_labels: [],
      enabled_roles: ["reviewer"]
    ]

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

    event = %{
      "method" => "item/completed",
      "params" => %{"item" => %{"type" => "agentMessage", "text" => Jason.encode!(result)}}
    }

    assert {:ok, ^result} = AgentResult.extract(event, "assignment-123", ["coding", "reviewer"])
    assert {:error, :unstructured_result} = AgentResult.extract(%{}, "assignment-123", ["coding"])
    assert {:error, :invalid_result} = AgentResult.extract(%{"method" => "item/completed", "params" => %{"item" => %{"type" => "agentMessage", "text" => "{}"}}}, "assignment-123", ["coding"])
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

  test "agent result schema declares strict output and extraction bounds oversized messages" do
    schema = AgentResult.output_schema()
    assert schema["additionalProperties"] == false
    assert "candidate" in schema["required"]

    oversized_event = %{
      "method" => "item/completed",
      "params" => %{
        "item" => %{"type" => "agentMessage", "text" => String.duplicate("x", 16_385)}
      }
    }

    assert {:error, :invalid_result} = AgentResult.extract(oversized_event, "assignment-123", ["coding"])
  end

  defp assignment do
    %{
      "assignment_id" => "assignment-123",
      "policy_version" => "coordination-policy-v1",
      "allowed_actions" => ["continue", "delegate", "request_review", "block", "complete"],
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

  defp restore_env(key, nil), do: System.delete_env(key)
  defp restore_env(key, value), do: System.put_env(key, value)
end
