defmodule SymphonyElixir.CoordinationCoordinatorTest do
  use SymphonyElixir.TestSupport

  alias SymphonyElixir.{Coordination, Coordination.Coordinator}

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
               review_states: ["In Progress"],
               review_required_labels: [],
               enabled_roles: ["reviewer"]
             )

    assert_receive {:planned, planned_digest}
    assert result["context_digest"] == planned_digest
    assert result["disposition"] == :created
    assert result["action"]["status"] == "intent"
    assert result["action"]["request_id"] == "trigger-123"
    assert result["action"]["decision"]["action"] == "request_review"
    assert result["action"]["planner_attempt"]["outcome"] == "authorized"

    assert {:ok, [attempt]} = Coordination.Store.list_planner_attempts(root, assignment["assignment_id"])
    assert attempt["attempt_id"] == "trigger-123"
    assert attempt["context_digest"] == planned_digest
    assert attempt["decision_digest"]
    assert {:ok, [context_record]} = Coordination.Store.list_contexts(root, assignment["assignment_id"])
    assert context_record["request_id"] == "trigger-123"
    assert context_record["context_digest"] == planned_digest

    File.rm_rf!(root)
  end

  test "authorized continue intent reaches the normal bounded retry with the coordinator prompt" do
    issue = eligible_issue()
    assignment = %{assignment() | "assignment_id" => issue.id}
    root = Path.join(System.tmp_dir!(), "symphony-coordination-orchestrator-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(root) end)
    configure_coordination_store(root)
    prompt = "Address reviewer finding F-03 and rerun the focused invariant tests."

    planner = fn context, _issue ->
      planned =
        decision(assignment, context)
        |> Map.put("action", "continue")
        |> Map.put("agent_role", "coding")
        |> Map.put("prompt", prompt)

      {:ok, %{"decision" => planned}}
    end

    assert {:ok, result} =
             Coordinator.evaluate(assignment, issue, execution(), [],
               planner: planner,
               issue_fetcher: fn _id -> {:ok, issue} end,
               store_root: root,
               request_id: "execution-continue-1",
               enabled_actions: ["continue", "block"],
               enabled_roles: ["coding"],
               active_states: ["In Progress"],
               required_labels: []
             )

    timer_ref = Process.send_after(self(), :cancel_test_timer, 60_000)

    state = %Orchestrator.State{
      coordination_pending: %{
        issue.id => %{
          execution_id: "execution-continue-1",
          entry: %{
            issue: issue,
            identifier: issue.identifier,
            session_id: "session-continue-1",
            workspace_path: Path.join(Config.settings!().workspace.root, issue.identifier)
          },
          worker_reason: :normal,
          timer_ref: timer_ref
        }
      }
    }

    assert {:noreply, continued} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, "execution-continue-1", {:ok, result}},
               state
             )

    retry = continued.retry_attempts[issue.id]
    assert retry.coordination_prompt == prompt
    assert retry.due_at_ms - System.monotonic_time(:millisecond) <= 1_000
    assert {:ok, [action]} = Coordination.Store.list_actions(root, issue.id)
    assert action["status"] == "dispatched"

    Process.cancel_timer(retry.timer_ref)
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
      review_states: ["In Progress"],
      review_required_labels: [],
      enabled_roles: ["reviewer"]
    ]

    assert {:error, {:issue_refresh_failed, :offline}} =
             Coordinator.evaluate(assignment, issue, execution(), [], Keyword.put(opts, :issue_fetcher, fn _id -> {:error, :offline} end))

    changed = %{issue | title: "Changed after planning"}
    issue_fetch_count = :atomics.new(1, [])

    assert {:error, :stale_context} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(opts,
                 request_id: "trigger-stale",
                 issue_fetcher: fn _id ->
                   case :atomics.add_get(issue_fetch_count, 1, 1) do
                     1 -> {:ok, issue}
                     _ -> {:ok, changed}
                   end
                 end
               )
             )

    assert {:ok, []} = Coordination.Store.list_actions(root, "assignment-123")
    assert {:ok, attempts} = Coordination.Store.list_planner_attempts(root, assignment["assignment_id"])
    assert Enum.map(attempts, & &1["failure_code"]) |> Enum.sort() == ["issue_refresh_failed", "stale_context"]
    File.rm_rf!(root)
  end

  test "records planner failures with normalized codes and surfaces attempt-store failures" do
    issue = eligible_issue()
    assignment = assignment()
    root = temp_root()

    for {request_id, planner_error, failure_code} <- [
          {"planner-timeout", :planner_timeout, "planner_timeout"},
          {"planner-token-limit", :token_limit_exceeded, "planner_budget_exceeded"},
          {"planner-output-large", :planner_output_too_large, "planner_output_invalid"},
          {"planner-output-invalid", :invalid_planner_output, "planner_output_invalid"}
        ] do
      assert {:error, ^planner_error} =
               Coordinator.evaluate(assignment, issue, execution(), [],
                 planner: fn _context, _issue -> {:error, planner_error} end,
                 issue_fetcher: fn _id -> {:ok, issue} end,
                 store_root: root,
                 request_id: request_id
               )

      assert {:ok, attempts} = Coordination.Store.list_planner_attempts(root, assignment["assignment_id"])
      attempt = Enum.find(attempts, &(&1["attempt_id"] == request_id))
      assert not is_nil(attempt)
      assert attempt["attempt_id"] == request_id
      assert attempt["failure_code"] == failure_code
      assert {:ok, contexts} = Coordination.Store.list_contexts(root, assignment["assignment_id"])
      context_record = Enum.find(contexts, &(&1["request_id"] == request_id))
      assert not is_nil(context_record)
      assert context_record["request_id"] == request_id
      assert context_record["context_digest"] == attempt["context_digest"]
    end

    parent = temp_root()
    target = Path.join(parent, "target")
    unsafe_root = Path.join(parent, "link")
    File.mkdir_p!(target)
    File.ln_s!(target, unsafe_root)

    assert {:error, {:attempt_store_failed, :unsafe_store_root}} =
             Coordinator.evaluate(assignment, issue, execution(), [],
               planner: fn _context, _issue -> {:error, :planner_timeout} end,
               issue_fetcher: fn _id -> {:ok, issue} end,
               store_root: unsafe_root,
               request_id: "attempt-store-fails"
             )

    File.rm_rf!(parent)
    File.rm_rf!(root)
  end

  test "records a failed post-planning Linear revalidation" do
    issue = eligible_issue()
    assignment = assignment()
    root = temp_root()
    fetch_count = :atomics.new(1, [])

    assert {:error, {:issue_refresh_failed, :offline}} =
             Coordinator.evaluate(assignment, issue, execution(), [],
               planner: fn context, _issue -> {:ok, %{"decision" => decision(assignment, context)}} end,
               issue_fetcher: fn _id ->
                 case :atomics.add_get(fetch_count, 1, 1) do
                   1 -> {:ok, issue}
                   _ -> {:error, :offline}
                 end
               end,
               store_root: root,
               request_id: "post-plan-refresh-failed"
             )

    assert {:ok, [attempt]} = Coordination.Store.list_planner_attempts(root, assignment["assignment_id"])
    assert attempt["failure_code"] == "issue_refresh_failed"
    assert attempt["context_digest"]
    File.rm_rf!(root)
  end

  test "rejects invalid inputs, planner outputs, refresh results, and missing durable intent config" do
    issue = eligible_issue()
    assignment = assignment()
    context_planner = fn context, _issue -> {:ok, %{"decision" => decision(assignment, context)}} end

    assert {:error, :invalid_coordination_input} = Coordinator.evaluate(nil, issue, execution(), [], [])

    base_opts = [
      planner: context_planner,
      issue_fetcher: fn _id -> {:ok, issue} end,
      store_root: temp_root(),
      request_id: "trigger-456",
      active_states: ["In Progress"],
      required_labels: [],
      review_states: ["In Progress"],
      review_required_labels: [],
      enabled_roles: ["reviewer"]
    ]

    assert {:error, :invalid_context} =
             Coordinator.evaluate(assignment, issue, %{"unknown" => true}, [], base_opts)

    assert {:error, :invalid_planner} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(base_opts, planner: :invalid, request_id: "invalid-planner")
             )

    assert {:error, :planner_configuration_missing} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(base_opts,
                 planner: nil,
                 planner_workspace: nil,
                 planner_codex_home: nil,
                 request_id: "planner-configuration-missing"
               )
             )

    {:ok, planner_context} = Coordination.Context.build(assignment, issue, execution(), [])

    assert {:ok, _result} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(base_opts,
                 planner: nil,
                 planner_workspace: "/tmp/planner-workspace",
                 planner_codex_home: "/tmp/planner-home",
                 planner_runner: fn _context, _issue, _workspace, _codex_home ->
                   {:ok, %{"decision" => decision(assignment, planner_context)}}
                 end,
                 request_id: "trigger-planner-runner"
               )
             )

    assert {:error, :invalid_refreshed_issue} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(base_opts,
                 request_id: "invalid-refreshed-issue",
                 issue_fetcher: fn _id -> {:ok, :wrong_type} end
               )
             )

    assert {:error, :invalid_issue_fetch_result} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.merge(base_opts,
                 request_id: "invalid-fetch-result",
                 issue_fetcher: fn _id -> :wrong_shape end
               )
             )

    assert {:error, :issue_fetcher_required} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               base_opts |> Keyword.delete(:issue_fetcher) |> Keyword.put(:request_id, "missing-issue-fetcher")
             )

    assert {:error, :action_store_configuration_missing} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [],
               Keyword.delete(base_opts, :request_id)
             )
  end

  test "review handoff decision is bound to fresh Linear state, routing labels, comments, and candidate evidence" do
    issue = %{
      eligible_issue()
      | state: "In Review",
        labels: ["symphony-pilot", "symphony-pilot-review"],
        comments: [
          %{
            "body" => "Review finding F-1: exercise the retry path.",
            "created_at" => ~U[2026-11-20 10:00:00Z],
            "user_id" => "reviewer-1"
          }
        ]
    }

    assignment = assignment()
    root = temp_root()

    planner = fn context, _issue ->
      assert get_in(context, ["context", "linear", "comments", Access.at(0), "body"]) ==
               "Review finding F-1: exercise the retry path."

      {:ok, %{"decision" => decision(assignment, context)}}
    end

    assert {:ok, result} =
             Coordinator.evaluate(
               assignment,
               issue,
               execution(),
               [
                 %{
                   "ref" => "candidate:tree-1",
                   "kind" => "candidate",
                   "status" => "independently_reproduced",
                   "summary" => "Clean candidate identity verified.",
                   "digest" => String.duplicate("a", 64)
                 }
               ],
               planner: planner,
               issue_fetcher: fn _id -> {:ok, issue} end,
               store_root: root,
               request_id: "review-handoff-1",
               enabled_actions: ["request_review"],
               enabled_roles: ["reviewer"],
               review_states: ["In Review"],
               review_required_labels: ["symphony-pilot", "symphony-pilot-review"]
             )

    assert result["action"]["decision"]["action"] == "request_review"

    assert {:ok, _completed, :updated} =
             Coordination.Store.transition(root, assignment["assignment_id"], "review-handoff-1", "completed", nil)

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
    Path.join(System.tmp_dir!(), "symphony-coordination-test-#{System.system_time(:nanosecond)}")
  end

  defp configure_coordination_store(root) do
    workflow_path = Workflow.workflow_file_path()
    workflow = File.read!(workflow_path)
    coordination = "coordination:\n  state_root: \"#{root}\"\n"
    File.write!(workflow_path, String.replace(workflow, "codex:\n", coordination <> "codex:\n"))
    SymphonyElixir.WorkflowStore.force_reload()
  end
end
