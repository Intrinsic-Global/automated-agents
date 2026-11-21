defmodule SymphonyElixir.CoordinationOrchestratorTest do
  use SymphonyElixir.TestSupport

  alias SymphonyElixir.Coordination.{Context, Store}

  test "completion action rechecks the exact candidate, persists terminal state, and fails closed" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-complete-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    issue = %Issue{
      id: "linear-complete-900",
      identifier: "PRO-900",
      title: "Complete after staging",
      description: "Require exact review and staging evidence.",
      state: "In Progress",
      dispatchable: true,
      updated_at: ~U[2026-11-21 10:00:00Z]
    }

    candidate = String.duplicate("a", 40)
    staged = apply_completion(state_root, issue, "complete-valid", candidate, candidate, :eligible, true)
    assert MapSet.member?(staged.completed, issue.id)
    refute MapSet.member?(staged.claimed, issue.id)

    assert {:ok, [%{"status" => "completed", "decision" => %{"action" => "complete"}}]} =
             Store.list_actions(state_root, issue.id)

    apply_completion(state_root, issue, "complete-mismatch", candidate, String.duplicate("b", 40), :eligible, true)
    assert {:ok, actions} = Store.list_actions(state_root, issue.id)
    assert Enum.find(actions, &(&1["request_id"] == "complete-mismatch"))["status"] == "blocked"

    apply_completion(state_root, issue, "complete-ineligible", candidate, candidate, :blocked, true)
    assert {:ok, actions} = Store.list_actions(state_root, issue.id)
    assert Enum.find(actions, &(&1["request_id"] == "complete-ineligible"))["status"] == "blocked"

    apply_completion(state_root, issue, "complete-check-error", candidate, candidate, :error, true)
    assert {:ok, actions} = Store.list_actions(state_root, issue.id)
    assert Enum.find(actions, &(&1["request_id"] == "complete-check-error"))["status"] == "blocked"

    apply_completion(state_root, issue, "complete-no-intent", candidate, candidate, :eligible, false)
    assert {:ok, actions} = Store.list_actions(state_root, issue.id)
    refute Enum.any?(actions, &(&1["request_id"] == "complete-no-intent"))
  end

  test "worker completion is verified, planned, and continued through the ordinary retry path" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-e2e-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    issue = %Issue{
      id: "linear-e2e-157",
      identifier: "PRO-157",
      title: "Repair the retry invariant",
      description: "Preserve bounded retry behavior.",
      state: "In Progress",
      dispatchable: true,
      updated_at: ~U[2026-11-21 10:00:00Z]
    }

    workspace = Path.join(Config.settings!().workspace.root, issue.identifier)
    candidate = create_candidate!(workspace)
    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    assert {:ok, _prior_result, :created} =
             Store.record_agent_result(state_root, issue.id, "execution-prior-157", %{
               "status" => "agent_claim",
               "result" => %{"outcome" => "candidate_ready", "summary" => "Earlier candidate superseded."},
               "candidate_evidence" => %{"tree" => String.duplicate("a", 40)}
             })

    prompt = "Address reviewer finding R-1 and rerun the targeted retry tests."

    planner = fn context, refreshed_issue ->
      assert refreshed_issue.id == issue.id
      assert [%{"id" => "R-1", "severity" => "high"}] = context["context"]["execution"]["findings"]

      assert [%{"type" => "specialist_investigation", "scope" => "retry idempotency"}] =
               context["context"]["execution"]["requests"]

      assert %{"status" => "agent_claim", "kind" => "execution"} =
               Enum.find(context["context"]["evidence"], &(&1["ref"] == "execution:execution-prior-157"))

      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => issue.id,
           "context_digest" => context["context_digest"],
           "action" => "continue",
           "agent_role" => "coding",
           "target_agent" => nil,
           "prompt" => prompt,
           "reason" => "The latest reviewer finding is actionable.",
           "expected_result" => "A repaired candidate with test evidence.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "high"
         }
       }}
    end

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: issue,
      identifier: issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "session-e2e-157",
      execution_id: "execution-e2e-157",
      workspace_path: workspace,
      codex_total_tokens: 320,
      codex_input_tokens: 240,
      codex_output_tokens: 80,
      agent_result: %{
        "status" => "valid",
        "result" => %{
          "outcome" => "review_requested",
          "summary" => "Candidate ready for focused review.",
          "candidate" => candidate,
          "findings" => [
            %{
              "id" => "R-1",
              "severity" => "high",
              "summary" => "Retry may repeat the transfer.",
              "evidence_refs" => ["tests:retry-invariant"]
            }
          ],
          "requests" => [%{"type" => "specialist_investigation", "scope" => "retry idempotency"}],
          "evidence_refs" => ["tests:retry-invariant"]
        }
      }
    }

    state = %Orchestrator.State{
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0},
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _id -> {:ok, issue} end
      ],
      running: %{issue.id => entry},
      claimed: MapSet.new([issue.id])
    }

    assert {:noreply, state} = Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :normal}, state)
    assert %{execution_id: "execution-e2e-157", entry: ^entry} = state.coordination_pending[issue.id]
    assert_receive {:coordination_finished, "linear-e2e-157", "execution-e2e-157", {:ok, result}}, 5_000

    assert {:noreply, continued} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, "execution-e2e-157", {:ok, result}},
               state
             )

    assert continued.retry_attempts[issue.id].coordination_prompt == prompt
    assert continued.retry_attempts[issue.id].attempt == 1
    assert {:ok, [stored_result, prior_result]} = Store.list_agent_results(state_root, issue.id)
    assert stored_result["result"]["candidate_evidence"]["status"] == "independently_reproduced"
    assert stored_result["result"]["token_total"] == 320
    assert stored_result["result"]["token_usage_known"]
    assert prior_result["execution_id"] == "execution-prior-157"
    assert {:ok, [action]} = Store.list_actions(state_root, issue.id)
    assert action["status"] == "dispatched"
    assert action["decision"]["action"] == "continue"

    Process.cancel_timer(continued.retry_attempts[issue.id].timer_ref)
  end

  test "abnormal worker exit can only be continued through the existing bounded failure retry" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-failure-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    issue = %Issue{
      id: "linear-failure-158",
      identifier: "PRO-158",
      title: "Recover a bounded worker failure",
      description: "Diagnose the failed execution and decide whether to retry.",
      state: "In Progress",
      dispatchable: true,
      updated_at: ~U[2026-11-21 10:00:00Z]
    }

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    prompt = "Retry once after inspecting the previous execution evidence."

    planner = fn context, _refreshed_issue ->
      assert context["context"]["execution"]["status"] == "failed"
      assert context["context"]["execution"]["outcome"] == "worker_failed"
      assert context["context"]["allowed_actions"] == ["block", "continue"]

      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => issue.id,
           "context_digest" => context["context_digest"],
           "action" => "continue",
           "agent_role" => "coding",
           "target_agent" => nil,
           "prompt" => prompt,
           "reason" => "A bounded retry is permitted.",
           "expected_result" => "A completed coding execution or a recorded blocker.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "medium"
         }
       }}
    end

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: issue,
      identifier: issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "session-failure-158",
      execution_id: "execution-failure-158",
      workspace_path: nil
    }

    state = %Orchestrator.State{
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0},
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _id -> {:ok, issue} end
      ],
      running: %{issue.id => entry},
      claimed: MapSet.new([issue.id])
    }

    assert {:noreply, state} = Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :killed}, state)
    assert_receive {:coordination_finished, "linear-failure-158", "execution-failure-158", {:ok, result}}, 5_000

    assert {:noreply, retried} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, "execution-failure-158", {:ok, result}},
               state
             )

    retry = retried.retry_attempts[issue.id]
    assert retry.attempt == 1
    assert retry.coordination_prompt == prompt
    assert retry.error == "agent exited: :killed"
    assert {:ok, [action]} = Store.list_actions(state_root, issue.id)
    assert action["decision"]["action"] == "continue"
    assert action["status"] == "dispatched"

    Process.cancel_timer(retry.timer_ref)
  end

  test "coding delegation persists a claimed task for the next bounded execution" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-delegate-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    issue = %Issue{
      id: "linear-delegate-158",
      identifier: "PRO-158",
      title: "Apply a focused repair",
      description: "Address the verified reviewer finding.",
      state: "In Progress",
      dispatchable: true,
      updated_at: ~U[2026-11-21 10:00:00Z]
    }

    workspace = Path.join(Config.settings!().workspace.root, issue.identifier)
    candidate = create_candidate!(workspace)
    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root, allow_coding_delegation: true)
    prompt = "Repair finding F-03 without changing adjacent behavior."

    planner = fn context, _refreshed_issue ->
      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => issue.id,
           "context_digest" => context["context_digest"],
           "action" => "delegate",
           "agent_role" => "coding",
           "target_agent" => "coding",
           "prompt" => prompt,
           "reason" => "A fresh bounded execution should address the finding.",
           "expected_result" => "A repaired candidate with targeted test evidence.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "medium"
         }
       }}
    end

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: issue,
      identifier: issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "session-delegate-158",
      execution_id: "execution-delegate-158",
      workspace_path: workspace,
      agent_result: %{
        "status" => "valid",
        "result" => %{
          "outcome" => "candidate_ready",
          "summary" => "The original worker produced a candidate.",
          "candidate" => candidate,
          "findings" => [],
          "requests" => [],
          "evidence_refs" => ["tests:focused-repair"]
        }
      }
    }

    state = %Orchestrator.State{
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0},
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _id -> {:ok, issue} end
      ],
      running: %{issue.id => entry},
      claimed: MapSet.new([issue.id])
    }

    assert {:noreply, pending} = Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :normal}, state)
    assert_receive {:coordination_finished, "linear-delegate-158", "execution-delegate-158", {:ok, result}}, 5_000

    assert {:noreply, delegated} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, "execution-delegate-158", {:ok, result}},
               pending
             )

    retry = delegated.retry_attempts[issue.id]
    assert retry.coordination_prompt =~ prompt
    assert retry.coordination_message_id == "execution-delegate-158:delegate"
    assert retry.coordination_action_id == "execution-delegate-158"

    assert {:ok, [message]} = Store.list_messages(state_root, issue.id)
    assert message["status"] == "queued"
    assert message["payload"]["prompt"] == prompt
    assert {:ok, [action]} = Store.list_actions(state_root, issue.id)
    assert action["status"] == "dispatched"

    assert {:ok, _claimed, :claimed} =
             Store.claim_message(state_root, issue.id, message["message_id"], "coding", "execution-delegate-child")

    assert {:error, :message_already_claimed} =
             Store.claim_message(state_root, issue.id, message["message_id"], "coding", "execution-duplicate")

    assert {:ok, _acknowledged, :updated} =
             Store.acknowledge_message(state_root, issue.id, message["message_id"], "execution-delegate-child")

    Process.cancel_timer(retry.timer_ref)
  end

  test "reconcile decision queues a bounded specialist analysis handoff" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-reconcile-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)

    target_role = "coding-researcher-challenges"

    configure_coordination!(planner_workspace, planner_home, state_root, delegation_targets: [target_role])

    issue = %Issue{
      id: "linear-reconcile-158",
      identifier: "PRO-158",
      title: "Reconcile retry semantics",
      state: "In Progress",
      dispatchable: true
    }

    workspace = Path.join(Config.settings!().workspace.root, issue.identifier <> "-reconcile-test")
    on_exit(fn -> File.rm_rf!(workspace) end)
    candidate = create_candidate!(workspace)

    planner = fn context, _refreshed_issue ->
      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => issue.id,
           "context_digest" => context["context_digest"],
           "action" => "reconcile",
           "agent_role" => "coding",
           "target_agent" => target_role,
           "prompt" => "Compare the retry implementation with the recorded invariant.",
           "reason" => "The candidate spans two interacting retry paths.",
           "expected_result" => "A bounded report of conflicts and missing coverage.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "medium"
         }
       }}
    end

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: issue,
      identifier: issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "session-reconcile-158",
      execution_id: "execution-reconcile-158",
      workspace_path: workspace,
      agent_result: %{
        "status" => "valid",
        "result" => %{
          "outcome" => "candidate_ready",
          "summary" => "The candidate implements both retry paths.",
          "candidate" => candidate,
          "findings" => [],
          "requests" => [],
          "evidence_refs" => ["tests:retry-invariants"]
        }
      }
    }

    state = %Orchestrator.State{
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0},
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _id -> {:ok, issue} end
      ],
      running: %{issue.id => entry},
      claimed: MapSet.new([issue.id])
    }

    assert {:noreply, evaluating} = Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :normal}, state)

    assert_receive {:coordination_finished, "linear-reconcile-158", "execution-reconcile-158", {:ok, result}}, 5_000

    assert {:noreply, held} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, "execution-reconcile-158", {:ok, result}},
               evaluating
             )

    assert held.blocked[issue.id].coordination_message_id == "execution-reconcile-158:reconcile"
    assert {:ok, [message]} = Store.list_messages(state_root, issue.id)
    assert message["status"] == "queued"
    assert message["recipient_role"] == target_role
    assert message["payload"]["scope"] == [issue.identifier]
    assert {:ok, [action]} = Store.list_actions(state_root, issue.id)
    assert action["decision"]["action"] == "reconcile"
    assert action["status"] == "dispatched"
  end

  test "configured specialist lane discovers only its own queued delegation" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-specialist-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    issue = %Issue{id: "linear-specialist-158", identifier: "PRO-158", title: "Investigate retry", state: "In Progress"}
    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root, role: "coding-researcher-challenges", accept_delegations: true)

    decision = %{"action" => "delegate", "target_agent" => "coding-researcher-challenges"}

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, issue.id, "source-action-158", decision)

    assert {:ok, _action, :updated} =
             Store.transition(state_root, issue.id, "source-action-158", "dispatched", "source-execution-158")

    message = %{
      "message_id" => "source-execution-158:delegate",
      "assignment_id" => issue.id,
      "sender_execution_id" => "source-execution-158",
      "recipient_role" => "coding-researcher-challenges",
      "recipient_assignment_id" => issue.id,
      "type" => "task_request",
      "payload" => %{
        "source_action_id" => "source-action-158",
        "source_role" => "coding",
        "prompt" => "Investigate retry idempotency.",
        "expected_result" => "Findings with evidence.",
        "scope" => [issue.identifier],
        "evidence_refs" => []
      },
      "evidence_refs" => [],
      "policy_version" => "coordination-policy-v1"
    }

    assert {:ok, _message, :created} = Store.record_message(state_root, issue.id, message)
    assert {:ok, found_message, "source-action-158"} = Orchestrator.pending_delegation_for_test(issue)
    assert found_message["message_id"] == message["message_id"]

    other_issue = %{issue | id: "linear-other-specialist-158", identifier: "PRO-159"}
    assert :none = Orchestrator.pending_delegation_for_test(other_issue)
  end

  test "coding lane replans from the acknowledged specialist report before continuing" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-specialist-return-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    issue = %Issue{
      id: "linear-specialist-return-158",
      identifier: "PRO-158",
      title: "Repair based on specialist findings",
      state: "In Progress",
      labels: Config.settings!().tracker.required_labels,
      dispatchable: true,
      updated_at: DateTime.utc_now()
    }

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, issue.id, "source-action-158", %{"action" => "reconcile"})

    assert {:ok, _action, :updated} =
             Store.transition(state_root, issue.id, "source-action-158", "dispatched", "source-execution-158")

    assert {:ok, _action, :updated} =
             Store.transition(state_root, issue.id, "source-action-158", "completed", nil)

    message = %{
      "message_id" => "source-execution-158:reconcile",
      "assignment_id" => issue.id,
      "sender_execution_id" => "source-execution-158",
      "recipient_role" => "coding-specialist",
      "recipient_assignment_id" => issue.id,
      "type" => "task_request",
      "payload" => %{
        "source_action_id" => "source-action-158",
        "source_role" => "coding",
        "prompt" => "Investigate.",
        "expected_result" => "Findings.",
        "scope" => [issue.identifier],
        "evidence_refs" => []
      },
      "evidence_refs" => [],
      "policy_version" => "coordination-policy-v1"
    }

    assert {:ok, _message, :created} = Store.record_message(state_root, issue.id, message)

    assert {:ok, _message, :claimed} =
             Store.claim_message(state_root, issue.id, message["message_id"], "coding-specialist", "specialist-execution-158")

    finding = %{
      "id" => "F-03",
      "severity" => "high",
      "summary" => "The retry path may repeat the external transfer.",
      "evidence_refs" => ["review:F-03"]
    }

    specialist_result = %{
      "status" => "agent_claim_unverified",
      "result" => %{
        "schema" => "symphony.agent-result.v1",
        "assignment_id" => issue.id,
        "agent_role" => "coding-specialist",
        "outcome" => "completed",
        "summary" => "Found a possible retry idempotency defect.",
        "candidate" => nil,
        "findings" => [finding],
        "requests" => [],
        "evidence_refs" => ["review:F-03"]
      },
      "candidate_verification_error" => "candidate_missing",
      "session_id" => "specialist-session-158"
    }

    assert {:ok, _result, :created} =
             Store.record_agent_result(state_root, issue.id, "specialist-execution-158", specialist_result)

    assert {:ok, _message, :updated} =
             Store.acknowledge_message(state_root, issue.id, message["message_id"], "specialist-execution-158")

    test_pid = self()
    prompt = "Validate finding F-03 against the current candidate, then repair if confirmed."

    planner = fn context, _refreshed_issue ->
      send(test_pid, {:specialist_planner_context, context})

      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => issue.id,
           "context_digest" => context["context_digest"],
           "action" => "continue",
           "agent_role" => "coding",
           "target_agent" => nil,
           "prompt" => prompt,
           "reason" => "The specialist reported a finding that requires validation.",
           "expected_result" => "A verified repair or evidence that the finding is false.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "medium"
         }
       }}
    end

    state = %Orchestrator.State{
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _issue_id -> {:ok, issue} end
      ],
      blocked: %{
        issue.id => %{
          issue: issue,
          identifier: issue.identifier,
          coordination_message_id: message["message_id"]
        }
      },
      claimed: MapSet.new([issue.id]),
      retry_attempts: %{}
    }

    planning = Orchestrator.reconcile_blocked_issue_states_for_test([issue], state)
    assert %{execution_id: "specialist-execution-158"} = planning.coordination_pending[issue.id]

    assert_receive {:specialist_planner_context, context}, 5_000
    assert context["context"]["execution"]["agent_role"] == "coding-specialist"
    assert [%{"id" => "F-03", "severity" => "high"}] = context["context"]["execution"]["findings"]

    assert_receive {:coordination_finished, issue_id, "specialist-execution-158", {:ok, decision}}, 5_000

    assert {:noreply, resumed} =
             Orchestrator.handle_info(
               {:coordination_finished, issue_id, "specialist-execution-158", {:ok, decision}},
               planning
             )

    refute Map.has_key?(resumed.blocked, issue.id)
    assert resumed.retry_attempts[issue.id].coordination_prompt == prompt
    assert resumed.retry_attempts[issue.id].coordination_action_id == "specialist-execution-158"
    assert :ok = Orchestrator.coordination_dispatch_preflight_for_test(issue.id, "specialist-execution-158")

    Process.cancel_timer(resumed.retry_attempts[issue.id].timer_ref)
  end

  test "incoming specialist lane records its report and parks instead of auto-continuing" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-specialist-return-lane-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root, enabled: false, role: "coding-specialist")

    issue = %Issue{
      id: "linear-incoming-specialist-158",
      identifier: "PRO-158",
      title: "Investigate retry handling",
      state: "In Progress",
      dispatchable: true
    }

    source_action_id = "incoming-source-action-158"
    source_execution_id = "incoming-source-execution-158"
    execution_id = "incoming-specialist-execution-158"
    message_id = source_execution_id <> ":delegate"

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, issue.id, source_action_id, %{"action" => "delegate"})

    assert {:ok, _action, :updated} =
             Store.transition(state_root, issue.id, source_action_id, "dispatched", source_execution_id)

    message = %{
      "message_id" => message_id,
      "assignment_id" => issue.id,
      "sender_execution_id" => source_execution_id,
      "recipient_role" => "coding-specialist",
      "recipient_assignment_id" => issue.id,
      "type" => "task_request",
      "payload" => %{
        "source_action_id" => source_action_id,
        "source_role" => "coding",
        "prompt" => "Inspect retry idempotency.",
        "expected_result" => "Structured findings.",
        "scope" => [issue.identifier],
        "evidence_refs" => []
      },
      "evidence_refs" => [],
      "policy_version" => "coordination-policy-v1"
    }

    assert {:ok, _message, :created} = Store.record_message(state_root, issue.id, message)

    assert {:ok, _message, :claimed} =
             Store.claim_message(state_root, issue.id, message_id, "coding-specialist", execution_id)

    result = %{
      "schema" => "symphony.agent-result.v1",
      "assignment_id" => issue.id,
      "agent_role" => "coding-specialist",
      "outcome" => "completed",
      "summary" => "Found one retry edge case.",
      "candidate" => nil,
      "findings" => [],
      "requests" => [],
      "evidence_refs" => []
    }

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: issue,
      identifier: issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "incoming-specialist-session-158",
      execution_id: execution_id,
      workspace_path: nil,
      coordination_message_id: message_id,
      coordination_action_id: source_action_id,
      coordination_incoming_delegation: true,
      agent_result: %{"status" => "valid", "result" => result}
    }

    state = %Orchestrator.State{
      running: %{issue.id => entry},
      claimed: MapSet.new([issue.id]),
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0}
    }

    assert {:noreply, parked} =
             Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :normal}, state)

    assert Map.has_key?(parked.blocked, issue.id)
    assert parked.blocked[issue.id].coordination_message_id == message_id
    refute Map.has_key?(parked.retry_attempts, issue.id)
    assert {:ok, [%{"status" => "acknowledged"}]} = Store.list_messages(state_root, issue.id)
    assert {:ok, [%{"status" => "completed"}]} = Store.list_actions(state_root, issue.id)
  end

  test "restart dispatch guard marks an unowned pending action uncertain" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-recovery-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, "linear-recovery-159", "action-recovery-159", %{"action" => "continue"})

    assert {:ok, _action, :updated} =
             Store.transition(state_root, "linear-recovery-159", "action-recovery-159", "dispatched", "execution-lost-159")

    assert {:error, message} =
             Orchestrator.coordination_dispatch_preflight_for_test("linear-recovery-159", nil)

    assert message =~ "uncertain dispatch outcome"
    assert {:ok, [action]} = Store.list_actions(state_root, "linear-recovery-159")
    assert action["status"] == "uncertain"

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, "linear-owned-159", "action-owned-159", %{"action" => "continue"})

    assert {:ok, _action, :updated} =
             Store.transition(state_root, "linear-owned-159", "action-owned-159", "dispatched", "execution-known-159")

    assert :ok = Orchestrator.coordination_dispatch_preflight_for_test("linear-owned-159", "action-owned-159")
  end

  test "review handoff releases the issue claim for a later reviewer rework dispatch" do
    temp_root = Path.join(System.tmp_dir!(), "symphony-coordination-review-#{System.system_time(:nanosecond)}")
    on_exit(fn -> File.rm_rf!(temp_root) end)

    coding_issue = %Issue{
      id: "linear-review-159",
      identifier: "PRO-159",
      title: "Prepare a candidate for independent review",
      description: "Preserve independent review and allow requested rework.",
      state: "In Progress",
      dispatchable: true,
      updated_at: ~U[2026-11-21 10:00:00Z]
    }

    review_issue = %{
      coding_issue
      | state: "In Review",
        labels: ["symphony-pilot-review"],
        updated_at: ~U[2026-11-21 10:01:00Z]
    }

    workspace = Path.join(Config.settings!().workspace.root, coding_issue.identifier)
    candidate = create_candidate!(workspace)
    planner_workspace = Path.join(temp_root, "planner")
    planner_home = Path.join(temp_root, "codex-home")
    state_root = Path.join(temp_root, "state")
    File.mkdir_p!(planner_workspace)
    File.mkdir_p!(planner_home)
    configure_coordination!(planner_workspace, planner_home, state_root)

    {:ok, tracker_issue} = Agent.start_link(fn -> review_issue end)
    prompt = "Fix review finding RV-159-1 and rerun the focused checks."

    planner = fn context, refreshed_issue ->
      action =
        case refreshed_issue.state do
          "In Review" ->
            assert context["context"]["evidence"]
                   |> Enum.any?(&(&1["kind"] == "candidate" and &1["status"] == "independently_reproduced"))

            {"request_review", "reviewer", "Independently review the pinned candidate.", "The candidate is ready for review."}

          "In Progress" ->
            assert Enum.any?(context["context"]["linear"]["comments"], &String.contains?(&1["body"], "RV-159-1"))
            assert Enum.any?(context["context"]["evidence"], &(&1["kind"] == "execution"))

            {"continue", "coding", prompt, "Apply the independent review finding."}
        end

      {selected_action, role, selected_prompt, rationale} = action

      {:ok,
       %{
         "decision" => %{
           "schema" => "symphony.coordinator-decision.v1",
           "assignment_id" => coding_issue.id,
           "context_digest" => context["context_digest"],
           "action" => selected_action,
           "agent_role" => role,
           "target_agent" => nil,
           "prompt" => selected_prompt,
           "reason" => rationale,
           "expected_result" => "Independent review and repair evidence remain attached to the issue.",
           "evidence_refs" => [],
           "proposed_scope" => context["context"]["allowed_scope"],
           "confidence" => "high"
         }
       }}
    end

    entry = %{
      pid: self(),
      ref: make_ref(),
      issue: coding_issue,
      identifier: coding_issue.identifier,
      started_at: DateTime.utc_now(),
      session_id: "session-review-159",
      execution_id: "execution-review-159",
      workspace_path: workspace,
      agent_result: %{
        "status" => "valid",
        "result" => %{
          "outcome" => "review_requested",
          "summary" => "Candidate ready for review.",
          "candidate" => candidate,
          "findings" => [],
          "requests" => [],
          "evidence_refs" => ["tests:review-candidate"]
        }
      }
    }

    state = %Orchestrator.State{
      codex_totals: %{input_tokens: 0, output_tokens: 0, total_tokens: 0, seconds_running: 0},
      runner_opts: [
        coordination_planner: planner,
        coordination_issue_fetcher: fn _id -> {:ok, Agent.get(tracker_issue, & &1)} end
      ],
      running: %{coding_issue.id => entry},
      claimed: MapSet.new([coding_issue.id])
    }

    assert {:noreply, evaluating} =
             Orchestrator.handle_info({:DOWN, entry.ref, :process, self(), :normal}, state)

    assert_receive {:coordination_finished, "linear-review-159", "execution-review-159", {:ok, result}}, 5_000

    assert {:noreply, handed_off} =
             Orchestrator.handle_info(
               {:coordination_finished, coding_issue.id, "execution-review-159", {:ok, result}},
               evaluating
             )

    assert not MapSet.member?(handed_off.claimed, coding_issue.id)
    assert MapSet.member?(handed_off.completed, coding_issue.id)

    rework_issue = %{review_issue | state: "In Progress", updated_at: ~U[2026-11-21 10:02:00Z]}
    assert Orchestrator.should_dispatch_issue_for_test(rework_issue, handed_off)

    assert {:ok, [action]} = Store.list_actions(state_root, coding_issue.id)
    assert action["decision"]["action"] == "request_review"
    assert action["status"] == "completed"

    rework_issue = %{
      rework_issue
      | comments: [%{body: "Independent review finding RV-159-1: cover the retry boundary.", created_at: ~U[2026-11-21 10:02:00Z]}],
        updated_at: ~U[2026-11-21 10:02:00Z]
    }

    Agent.update(tracker_issue, fn _current -> rework_issue end)
    repaired_candidate = advance_candidate!(workspace, candidate["base_commit"])

    rework_entry = %{
      entry
      | issue: rework_issue,
        ref: make_ref(),
        execution_id: "execution-rework-159",
        session_id: "session-rework-159",
        agent_result: %{
          "status" => "valid",
          "result" => %{
            "outcome" => "review_requested",
            "summary" => "Review finding fixed in a new candidate.",
            "candidate" => repaired_candidate,
            "findings" => [],
            "requests" => [],
            "evidence_refs" => ["tests:review-rework"]
          }
        }
    }

    rework_state = %{
      handed_off
      | running: %{coding_issue.id => rework_entry},
        claimed: MapSet.put(handed_off.claimed, coding_issue.id)
    }

    assert {:noreply, rework_evaluation} =
             Orchestrator.handle_info(
               {:DOWN, rework_entry.ref, :process, self(), :normal},
               rework_state
             )

    assert_receive {:coordination_finished, "linear-review-159", "execution-rework-159", {:ok, rework_result}}, 5_000

    assert {:noreply, continued} =
             Orchestrator.handle_info(
               {:coordination_finished, coding_issue.id, "execution-rework-159", {:ok, rework_result}},
               rework_evaluation
             )

    assert continued.retry_attempts[coding_issue.id].coordination_prompt == prompt
    assert {:ok, actions} = Store.list_actions(state_root, coding_issue.id)
    assert Enum.map(actions, & &1["decision"]["action"]) == ["continue", "request_review"]

    Process.cancel_timer(continued.retry_attempts[coding_issue.id].timer_ref)
  end

  defp configure_coordination!(planner_workspace, planner_home, state_root, opts \\ []) do
    path = Workflow.workflow_file_path()
    workflow = File.read!(path)

    coordination = """
    coordination:
      enabled: #{Keyword.get(opts, :enabled, true)}
      planner_workspace: "#{planner_workspace}"
      planner_codex_home: "#{planner_home}"
      state_root: "#{state_root}"
      max_active_age_ms: 30000
      allow_coding_delegation: #{Keyword.get(opts, :allow_coding_delegation, false)}
      role: "#{Keyword.get(opts, :role, "coding")}"
      accept_delegations: #{Keyword.get(opts, :accept_delegations, false)}
      delegation_targets: #{inspect(Keyword.get(opts, :delegation_targets, []))}
    """

    File.write!(path, String.replace(workflow, "codex:\n", coordination <> "codex:\n"))
    assert :ok = WorkflowStore.force_reload()
  end

  defp apply_completion(state_root, issue, request_id, context_candidate, eligible_candidate, gate_result, persist?) do
    evidence = %{
      "ref" => "candidate:" <> context_candidate,
      "kind" => "candidate",
      "status" => "independently_reproduced",
      "summary" => "Host-verified candidate identity.",
      "digest" => String.duplicate("d", 64)
    }

    assignment = %{
      "assignment_id" => issue.id,
      "policy_version" => "test-completion-v1",
      "allowed_actions" => ["complete"],
      "allowed_roles" => ["coding"],
      "allowed_targets" => [],
      "allowed_scope" => ["completion"]
    }

    execution = %{
      "execution_id" => request_id,
      "agent_role" => "coding",
      "status" => "completed",
      "outcome" => "candidate_ready",
      "summary" => "Candidate is ready for host qualification.",
      "findings" => [],
      "requests" => []
    }

    assert {:ok, context_result} = Context.build(assignment, issue, execution, [evidence])

    decision = %{
      "schema" => "symphony.coordinator-decision.v1",
      "assignment_id" => issue.id,
      "context_digest" => context_result["context_digest"],
      "action" => "complete",
      "agent_role" => "coding",
      "target_agent" => nil,
      "prompt" => "No further work is needed.",
      "reason" => "Staging qualification is complete.",
      "expected_result" => "The assignment is locally terminal.",
      "evidence_refs" => [evidence["ref"]],
      "proposed_scope" => ["completion"],
      "confidence" => "high"
    }

    action =
      if persist? do
        assert {:ok, record, :created} =
                 Store.prepare_action(state_root, issue.id, request_id, decision, nil, context_result)

        record
      else
        %{"decision" => decision, "context" => context_result["context"]}
      end

    gate = fn _issue, "complete" ->
      case gate_result do
        :eligible -> {:ok, %{"status" => "eligible", "candidate" => eligible_candidate}}
        :blocked -> {:ok, %{"status" => "blocked"}}
        :error -> {:error, :eligibility_unavailable}
      end
    end

    entry = %{issue: issue}
    timer_ref = Process.send_after(self(), :unused_coordination_timer, 60_000)

    state = %Orchestrator.State{
      coordination_pending: %{
        issue.id => %{execution_id: request_id, entry: entry, worker_reason: :normal, timer_ref: timer_ref}
      },
      claimed: MapSet.new([issue.id]),
      runner_opts: [coordination_eligibility_check: gate]
    }

    assert {:noreply, updated} =
             Orchestrator.handle_info(
               {:coordination_finished, issue.id, request_id, {:ok, %{"action" => action}}},
               state
             )

    updated
  end

  defp create_candidate!(workspace) do
    test_root = workspace |> Path.dirname() |> Path.dirname()
    isolated_home = Path.join(test_root, "jj-home")
    previous_home = System.get_env("HOME")
    File.mkdir_p!(Path.dirname(workspace))
    File.mkdir_p!(isolated_home)
    System.put_env("HOME", isolated_home)
    ExUnit.Callbacks.on_exit(fn -> SymphonyElixir.TestSupport.restore_env("HOME", previous_home) end)

    {_, 0} = System.cmd("jj", ["git", "init", "--no-colocate", workspace], stderr_to_stdout: true)
    File.write!(Path.join(workspace, "source.txt"), "base\n")
    jj!(workspace, ["commit", "-m", "base"])
    base = jj!(workspace, ["log", "--no-graph", "-r", "@-", "-T", "commit_id"])
    jj!(workspace, ["bookmark", "create", "symphony-base", "--revision", base])
    File.write!(Path.join(workspace, "source.txt"), "candidate\n")
    jj!(workspace, ["commit", "-m", "candidate"])
    commit = jj!(workspace, ["log", "--no-graph", "-r", "@-", "-T", "commit_id"])
    jj!(workspace, ["bookmark", "create", "symphony/#{Path.basename(workspace)}", "--revision", commit])

    %{
      "commit" => commit,
      "tree" => git_tree!(workspace, commit),
      "base_commit" => base
    }
  end

  defp advance_candidate!(workspace, base_commit) do
    File.write!(Path.join(workspace, "source.txt"), "reviewed and repaired\n")
    jj!(workspace, ["commit", "-m", "address reviewer finding"])
    commit = jj!(workspace, ["log", "--no-graph", "-r", "@-", "-T", "commit_id"])
    jj!(workspace, ["bookmark", "set", "symphony/#{Path.basename(workspace)}", "--revision", commit])

    %{
      "commit" => commit,
      "tree" => git_tree!(workspace, commit),
      "base_commit" => base_commit
    }
  end

  defp jj!(workspace, args) do
    {output, 0} = System.cmd("jj", ["-R", workspace | args], stderr_to_stdout: true)
    String.trim(output)
  end

  defp git_tree!(workspace, commit) do
    git_root = jj!(workspace, ["git", "root"])
    {output, 0} = System.cmd("git", ["--git-dir", git_root, "rev-parse", "--verify", "#{commit}^{tree}"])
    String.trim(output)
  end
end
