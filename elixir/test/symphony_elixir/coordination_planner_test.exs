defmodule SymphonyElixir.CoordinationPlannerTest do
  use SymphonyElixir.TestSupport

  alias SymphonyElixir.Coordination.{Context, Planner}

  test "planner returns only a context-bound structured decision" do
    {context_result, decision} = planning_inputs()
    assert {{:ok, result}, thread_start, turn_start} = run_fixture(context_result, decision)
    assert result["decision"] == decision
    assert result["context_digest"] == context_result["context_digest"]
    assert is_binary(result["planner_config_digest"])
    assert result["token_total"] == 300
    assert is_integer(result["duration_ms"])
    assert thread_start["params"]["ephemeral"]
    assert thread_start["params"]["dynamicTools"] == []
    assert thread_start["params"]["config"]["mcp_servers"] == %{}
    assert turn_start["params"]["outputSchema"]["properties"]["action"]["enum"]
    assert turn_start["params"]["sandboxPolicy"] == %{"type" => "readOnly", "networkAccess" => false}
  end

  test "planner rejects output after any tool event" do
    {context_result, decision} = planning_inputs()

    command_event = %{
      "method" => "item/started",
      "params" => %{"item" => %{"type" => "commandExecution"}}
    }

    assert {{:error, :planner_tool_use_detected}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, command_event)
  end

  test "planner accepts the completed assistant item as the final structured output" do
    {context_result, decision} = planning_inputs()

    completed_message = %{
      "method" => "item/completed",
      "params" => %{"item" => %{"type" => "agentMessage", "text" => Jason.encode!(decision)}}
    }

    assert {{:ok, result}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, completed_message)

    assert result["decision"] == decision
  end

  test "planner rejects malformed and oversized final output" do
    {context_result, decision} = planning_inputs()

    malformed = %{
      "method" => "item/completed",
      "params" => %{"item" => %{"type" => "agentMessage", "text" => "not-json"}}
    }

    oversized = %{
      "method" => "item/completed",
      "params" => %{
        "item" => %{"type" => "agentMessage", "text" => String.duplicate("x", 16_385)}
      }
    }

    assert {{:error, :invalid_planner_output}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, malformed)

    assert {{:error, :planner_output_too_large}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, oversized)
  end

  test "planner rejects invalid contexts and mismatched Linear issue identity before launch" do
    {context_result, _decision} = planning_inputs()

    assert {:error, :invalid_context} = Planner.run(%{}, context_issue(), "/missing", "/missing")

    mismatched_issue = %{context_issue() | identifier: "PRO-999"}

    assert {:error, :issue_context_mismatch} =
             Planner.run(context_result, mismatched_issue, "/missing", "/missing")

    assert {:error, :invalid_context} = Planner.run(context_result, :not_an_issue, "/missing", "/missing")
  end

  test "planner propagates a session preflight error without launching Codex" do
    {context_result, decision} = planning_inputs()

    assert {{:error, :planner_workspace_not_empty}, nil, nil} =
             run_fixture(context_result, decision, :nonempty_workspace)
  end

  test "planner maps token, turn failure and timeout outcomes to safe errors" do
    {context_result, decision} = planning_inputs()

    token_limit = %{
      "method" => "turn/completed",
      "params" => %{"tokenUsage" => %{"total" => 8_001}}
    }

    turn_failure = %{"method" => "turn/failed", "params" => %{"reason" => "fixture failure"}}

    assert {{:error, :token_limit_exceeded}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, token_limit)

    assert {{:error, :planner_execution_failed}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, turn_failure)

    assert {{:error, :planner_timeout}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, :silent)
  end

  test "planner rejects missing output and malformed or overflowing deltas" do
    {context_result, decision} = planning_inputs()

    malformed_delta = %{
      "method" => "item/agentMessage/delta",
      "params" => %{"itemId" => nil, "delta" => nil}
    }

    overflow_delta = %{
      "method" => "item/agentMessage/delta",
      "params" => %{"itemId" => "planner-message", "delta" => String.duplicate("x", 16_000)}
    }

    malformed_completed = %{
      "method" => "item/completed",
      "params" => %{"item" => %{"type" => "agentMessage"}}
    }

    assert {{:error, :invalid_planner_output}, _thread_start, _turn_start} =
             run_fixture(context_result, decision, :no_output)

    for event <- [malformed_delta, overflow_delta, malformed_completed] do
      assert {{:error, :planner_output_too_large}, _thread_start, _turn_start} =
               run_fixture(context_result, decision, event)
    end
  end

  defp run_fixture(context_result, decision, preceding_event \\ nil) do
    test_root = Path.join(System.tmp_dir!(), "symphony-planner-run-#{System.unique_integer([:positive])}")
    workspace_root = Path.join(test_root, "workspaces")
    workspace = Path.join(workspace_root, "empty-planner")
    codex_home = Path.join(test_root, "codex-home")
    codex_binary = Path.join(test_root, "fake-codex")

    try do
      File.mkdir_p!(workspace)
      if preceding_event == :nonempty_workspace, do: File.write!(Path.join(workspace, "unexpected"), "file")
      File.mkdir_p!(codex_home)
      File.write!(Path.join(codex_home, "auth.json"), "{}")
      File.chmod!(codex_home, 0o700)
      File.chmod!(Path.join(codex_home, "auth.json"), 0o600)

      events =
        fixture_events(preceding_event, decision)
        |> Enum.map_join("\n", &Jason.encode!/1)

      File.write!(Path.join(codex_home, "turn-events"), events <> "\n")

      File.write!(codex_binary, """
      #!/bin/sh
      case " $* " in
        *" --disable shell_tool --disable unified_exec --disable apps --disable browser_use --config mcp_servers={} "*) ;;
        *) exit 31 ;;
      esac
      while IFS= read -r line; do
        case "$line" in
          *'"method":"initialize"'*) printf '%s\\n' '{"id":1,"result":{}}' ;;
          *'"method":"thread/start"'*)
            printf '%s\\n' "$line" > "$CODEX_HOME/thread-start-request"
            printf '%s\\n' '{"id":2,"result":{"thread":{"id":"planner-thread"}}}'
            ;;
          *'"method":"turn/start"'*)
            printf '%s\\n' "$line" > "$CODEX_HOME/turn-start-request"
            printf '%s\\n' '{"id":3,"result":{"turn":{"id":"planner-turn"}}}'
            cat "$CODEX_HOME/turn-events"
            ;;
        esac
      done
      """)

      File.chmod!(codex_binary, 0o755)

      write_workflow_file!(Workflow.workflow_file_path(),
        workspace_root: workspace_root,
        codex_command: "#{codex_binary} app-server",
        codex_turn_timeout_ms: if(preceding_event == :silent, do: 100, else: 720_000)
      )

      issue = context_issue()
      result = Planner.run(context_result, issue, workspace, codex_home)
      thread_start = read_request(codex_home, "thread-start-request")
      turn_start = read_request(codex_home, "turn-start-request")
      {result, thread_start, turn_start}
    after
      File.rm_rf(test_root)
    end
  end

  defp fixture_events(:silent, _decision), do: []
  defp fixture_events(:nonempty_workspace, _decision), do: []

  defp fixture_events(:no_output, _decision),
    do: [%{"method" => "turn/completed", "params" => %{"tokenUsage" => %{"total" => 300}}}]

  defp fixture_events(preceding_event, decision) do
    [
      preceding_event,
      agent_delta(decision),
      %{"method" => "turn/completed", "params" => %{"tokenUsage" => %{"total" => 300}}}
    ]
    |> Enum.reject(&is_nil/1)
  end

  defp read_request(codex_home, name) do
    case File.read(Path.join(codex_home, name)) do
      {:ok, request} -> Jason.decode!(request)
      {:error, :enoent} -> nil
    end
  end

  defp planning_inputs do
    {:ok, context_result} =
      Context.build(
        %{
          "assignment_id" => "assignment-123",
          "policy_version" => "coordination-policy-v1",
          "allowed_actions" => ["continue", "request_review", "block"],
          "allowed_roles" => ["coding", "reviewer"],
          "allowed_targets" => [],
          "allowed_scope" => ["withdrawal"]
        },
        context_issue(),
        %{"status" => "completed", "summary" => "Candidate ready."},
        []
      )

    decision = %{
      "schema" => "symphony.coordinator-decision.v1",
      "assignment_id" => "assignment-123",
      "context_digest" => context_result["context_digest"],
      "action" => "request_review",
      "agent_role" => "reviewer",
      "target_agent" => nil,
      "prompt" => "Review the candidate against the withdrawal invariant.",
      "reason" => "The candidate is ready for independent review.",
      "expected_result" => "Findings bound to the candidate.",
      "evidence_refs" => [],
      "proposed_scope" => ["withdrawal"],
      "confidence" => "high"
    }

    {context_result, decision}
  end

  defp agent_delta(decision) do
    %{
      "method" => "item/agentMessage/delta",
      "params" => %{
        "itemId" => "planner-message",
        "threadId" => "planner-thread",
        "turnId" => "planner-turn",
        "delta" => Jason.encode!(decision)
      }
    }
  end

  defp context_issue do
    %SymphonyElixir.Tracker.Issue{
      id: "linear-uuid-123",
      identifier: "PRO-123",
      title: "Implement withdrawal invariant",
      description: "Preserve the withdrawal invariant.",
      state: "In Progress",
      labels: [],
      blocked_by: [],
      updated_at: ~U[2026-11-17 10:00:00Z]
    }
  end
end
