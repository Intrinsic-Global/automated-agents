defmodule SymphonyElixir.CoordinationStoreTest do
  use ExUnit.Case, async: true

  alias SymphonyElixir.Coordination.{Context, Store}
  alias SymphonyElixir.Tracker.Issue

  test "authorized actions retain and revalidate the exact bounded planner context" do
    root = temp_root()

    assignment = %{
      "assignment_id" => "assignment-context",
      "policy_version" => "policy-v1",
      "allowed_actions" => ["block"],
      "allowed_roles" => ["coding"],
      "allowed_targets" => [],
      "allowed_scope" => ["PRO-1"]
    }

    issue = %Issue{
      id: "linear-context",
      identifier: "PRO-1",
      title: "Bound context evidence",
      state: "In Progress",
      labels: [],
      blocked_by: [],
      comments: []
    }

    execution = %{
      "execution_id" => "execution-context",
      "agent_role" => "coding",
      "status" => "completed",
      "outcome" => "candidate_ready",
      "summary" => "A candidate exists.",
      "findings" => [],
      "requests" => []
    }

    assert {:ok, context_result} = Context.build(assignment, issue, execution, [])
    decision = %{"action" => "block", "context_digest" => context_result["context_digest"]}

    assert {:ok, context_record, :created} =
             Store.record_context(root, "assignment-context", "request-context", context_result)

    assert {:ok, ^context_record, :existing} =
             Store.record_context(root, "assignment-context", "request-context", context_result)

    assert {:ok, [^context_record]} = Store.list_contexts(root, "assignment-context")

    assert {:ok, record, :created} =
             Store.prepare_action(root, "assignment-context", "request-context", decision, nil, context_result)

    assert record["context"] == context_result["context"]
    assert record["context_digest"] == context_result["context_digest"]
    assert {:ok, [^record]} = Store.list_actions(root, "assignment-context")

    action_path =
      root
      |> Path.join("*.json")
      |> Path.wildcard()
      |> Enum.find(fn path ->
        path |> File.read!() |> Jason.decode!() |> Map.get("schema") == "symphony.coordination-actions.v1"
      end)

    document = action_path |> File.read!() |> Jason.decode!()
    tampered = put_in(document, ["actions", Access.at(0), "context", "linear", "title"], "rewritten")
    File.write!(action_path, Jason.encode!(tampered))

    assert {:error, :corrupt_store} = Store.list_actions(root, "assignment-context")

    context_path = root |> Path.join("*.contexts.json") |> Path.wildcard() |> List.first()
    context_document = context_path |> File.read!() |> Jason.decode!()
    corrupted_context = put_in(context_document, ["contexts", Access.at(0), "context", "linear", "title"], "rewritten")
    File.write!(context_path, Jason.encode!(corrupted_context))
    assert {:error, :corrupt_store} = Store.list_contexts(root, "assignment-context")
    File.rm_rf!(root)
  end

  test "prepared actions persist and duplicate request IDs replay the original record" do
    root = temp_root()
    decision = %{"action" => "continue", "prompt" => "Address finding F-1."}

    assert {:ok, record, :created} = Store.prepare_action(root, "assignment-1", "request-1", decision)
    assert {:ok, ^record, :existing} = Store.prepare_action(root, "assignment-1", "request-1", decision)
    assert {:ok, [^record]} = Store.list_actions(root, "assignment-1")
    assert {:error, :idempotency_conflict} = Store.prepare_action(root, "assignment-1", "request-1", %{"action" => "block"})

    assert {:error, :action_in_progress} =
             Store.prepare_action(root, "assignment-1", "request-2", decision)

    assert {:ok, dispatched, :updated} =
             Store.transition(root, "assignment-1", "request-1", "dispatched", "execution-1")

    assert {:ok, ^dispatched, :existing} =
             Store.transition(root, "assignment-1", "request-1", "dispatched", "execution-1")

    assert {:error, :invalid_transition} =
             Store.transition(root, "assignment-1", "request-1", "intent", nil)

    assert {:ok, completed, :updated} =
             Store.transition(root, "assignment-1", "request-1", "completed", nil)

    assert completed["status"] == "completed"

    assert {:ok, ^completed, :existing} =
             Store.transition(root, "assignment-1", "request-1", "completed", nil)

    assert {:ok, _second, :created} = Store.prepare_action(root, "assignment-1", "request-2", decision)

    assert {:error, :execution_id_required} =
             Store.transition(root, "assignment-1", "request-2", "dispatched", nil)

    assert {:ok, uncertain, :updated} =
             Store.transition(root, "assignment-1", "request-2", "uncertain", nil)

    assert {:ok, blocked, :updated} = Store.transition(root, "assignment-1", "request-2", "blocked", nil)

    assert uncertain["status"] == "uncertain"
    assert blocked["status"] == "blocked"

    assert {:ok, review_intent, :created} =
             Store.prepare_action(root, "assignment-1", "review-1", %{"action" => "request_review"})

    assert {:ok, review_complete, :updated} =
             Store.transition(root, "assignment-1", "review-1", "completed", nil)

    assert review_complete["status"] == "completed"
    assert review_intent["status"] == "intent"

    assert {:error, :invalid_transition} =
             Store.transition(root, "assignment-1", "request-1", "blocked", nil)

    assert {:error, :action_not_found} = Store.transition(root, "assignment-1", "missing", "blocked", nil)
    assert {:error, :invalid_transition} = Store.transition(root, "assignment-1", "request-2", "not-a-state", nil)
    assert {:ok, final_actions} = Store.list_actions(root, "assignment-1")
    assert Enum.find(final_actions, &(&1["request_id"] == "request-1"))["status"] == "completed"

    assert File.stat!(root).mode |> Bitwise.band(0o777) == 0o700

    File.rm_rf!(root)
  end

  test "action decision tampering is detected on read" do
    root = temp_root()

    assert {:ok, _record, :created} =
             Store.prepare_action(root, "assignment-tamper", "request-tamper", %{"action" => "block"})

    action_path =
      root
      |> Path.join("*.json")
      |> Path.wildcard()
      |> Enum.find(fn path ->
        path |> File.read!() |> Jason.decode!() |> Map.get("schema") == "symphony.coordination-actions.v1"
      end)

    document = action_path |> File.read!() |> Jason.decode!()
    tampered = put_in(document, ["actions", Access.at(0), "decision", "action"], "continue")
    File.write!(action_path, Jason.encode!(tampered))

    assert {:error, :corrupt_store} = Store.list_actions(root, "assignment-tamper")
    File.rm_rf!(root)
  end

  test "uncertain action reconciliation is audited, idempotent, and blocks future replay" do
    root = temp_root()
    decision = %{"action" => "continue", "prompt" => "Repair the identified issue."}

    assert {:ok, _action, :created} = Store.prepare_action(root, "assignment-reconcile", "action-reconcile", decision)

    assert {:ok, _action, :updated} =
             Store.transition(root, "assignment-reconcile", "action-reconcile", "dispatched", "execution-unknown")

    assert {:ok, _action, :updated} =
             Store.transition(root, "assignment-reconcile", "action-reconcile", "uncertain", "execution-unknown")

    assert {:ok, reconciled} =
             Store.reconcile_uncertain_action(
               root,
               "assignment-reconcile",
               "action-reconcile",
               "operator-test",
               "Confirmed the prior worker exited and inspected its workspace effects.",
               "evidence:worker-and-workspace-check"
             )

    assert reconciled["status"] == "blocked"
    assert reconciled["reconciliation"]["resolution"] == "blocked"
    assert reconciled["reconciliation"]["actor"] == "operator-test"
    assert is_binary(reconciled["reconciliation"]["digest"])

    assert {:ok, ^reconciled} =
             Store.reconcile_uncertain_action(
               root,
               "assignment-reconcile",
               "action-reconcile",
               "operator-test",
               "Confirmed the prior worker exited and inspected its workspace effects.",
               "evidence:worker-and-workspace-check"
             )

    assert {:error, :reconciliation_conflict} =
             Store.reconcile_uncertain_action(
               root,
               "assignment-reconcile",
               "action-reconcile",
               "operator-test",
               "Different resolution claim.",
               "evidence:worker-and-workspace-check"
             )

    assert {:ok, [^reconciled]} = Store.list_actions(root, "assignment-reconcile")

    assert {:ok, _next_action, :created} =
             Store.prepare_action(root, "assignment-reconcile", "action-after-reconcile", %{"action" => "continue"})

    File.rm_rf!(root)
  end

  test "concurrent planner requests cannot claim the same assignment twice" do
    root = temp_root()
    parent = self()
    assignment_id = "assignment-concurrent"
    decision = %{"action" => "continue", "prompt" => "Continue within the same scope."}
    request_ids = ["request-concurrent-a", "request-concurrent-b"]

    tasks =
      Enum.map(request_ids, fn request_id ->
        Task.async(fn ->
          send(parent, {:planner_ready, self()})

          receive do
            :evaluate -> Store.prepare_action(root, assignment_id, request_id, decision)
          end
        end)
      end)

    planner_pids =
      for _ <- request_ids,
          do:
            (
              assert_receive {:planner_ready, pid}, 1_000
              pid
            )

    Enum.each(planner_pids, &send(&1, :evaluate))
    results = Enum.map(tasks, &Task.await(&1, 1_000))

    [{winner_id, {:ok, _action, :created}}] =
      Enum.zip(request_ids, results) |> Enum.filter(fn {_id, result} -> match?({:ok, _, :created}, result) end)

    [{loser_id, {:error, loser_reason}}] =
      Enum.zip(request_ids, results) |> Enum.reject(fn {id, _result} -> id == winner_id end)

    assert loser_reason in [:action_store_busy, :action_in_progress]

    assert {:error, :action_in_progress} =
             Store.prepare_action(root, assignment_id, loser_id, decision)

    assert {:ok, [action]} = Store.list_actions(root, assignment_id)
    assert action["request_id"] == winner_id

    File.rm_rf!(root)
  end

  test "corrupt records and existing assignment locks fail closed" do
    root = temp_root()
    File.mkdir_p!(root)
    assignment_id = "assignment-corrupt"
    record_path = Path.join(root, digest(assignment_id) <> ".json")
    File.write!(record_path, "{truncated")

    assert {:error, :corrupt_store} = Store.prepare_action(root, assignment_id, "request-1", %{"action" => "block"})

    File.rm!(record_path)
    File.write!(record_path, Jason.encode!(%{"schema" => "symphony.coordination-actions.v1", "assignment_id" => assignment_id, "actions" => [%{"invalid" => true}]}))
    assert {:error, :corrupt_store} = Store.list_actions(root, assignment_id)

    File.rm!(record_path)
    File.write!(record_path <> ".lock", "locked")

    assert {:error, :action_store_busy} = Store.prepare_action(root, assignment_id, "request-1", %{"action" => "block"})
    File.rm_rf!(root)
  end

  test "unsafe roots and malformed action inputs are rejected" do
    parent = temp_root()
    target = Path.join(parent, "target")
    link = Path.join(parent, "link")
    File.mkdir_p!(target)
    File.ln_s!(target, link)

    assert {:error, :unsafe_store_root} = Store.list_actions(link, "assignment-1")
    assert {:error, :invalid_action} = Store.prepare_action(target, " ", "request-1", %{})
    assert {:error, :invalid_action} = Store.prepare_action(target, "assignment-1", "request-1", %{invalid: self()})
    assert {:error, :invalid_action} = Store.prepare_action(target, "assignment-1", <<255>>, %{})
    assert {:error, :invalid_action} = Store.prepare_action(target, "assignment-1", "request-1", :not_a_map)
    assert {:ok, []} = Store.list_actions(target, "no-actions-yet")
    assert {:error, :invalid_action} = Store.list_actions(target, :not_an_assignment)

    file_root = Path.join(parent, "file-root")
    File.write!(file_root, "not a directory")
    assert {:error, {:unsafe_store_root, _reason}} = Store.list_actions(Path.join(file_root, "child"), "assignment-1")

    File.rm_rf!(parent)
  end

  test "agent results persist by execution ID and reject conflicting retries" do
    root = temp_root()
    result = %{"status" => "agent_claim", "result" => %{"outcome" => "candidate_ready"}}

    assert {:ok, record, :created} =
             Store.record_agent_result(root, "assignment-1", "execution-1", result)

    assert {:ok, ^record, :existing} =
             Store.record_agent_result(root, "assignment-1", "execution-1", result)

    assert {:error, :idempotency_conflict} =
             Store.record_agent_result(root, "assignment-1", "execution-1", %{"status" => "failed"})

    assert {:ok, [^record]} = Store.list_agent_results(root, "assignment-1")
    assert record["result"] == result
    File.rm_rf!(root)
  end

  test "corrupt agent result records fail closed" do
    root = temp_root()
    File.mkdir_p!(root)
    path = Path.join(root, digest("assignment-1") <> ".results.json")
    File.write!(path, "{broken")

    assert {:error, :corrupt_store} = Store.list_agent_results(root, "assignment-1")

    assert {:error, :corrupt_store} =
             Store.record_agent_result(root, "assignment-1", "execution-1", %{"status" => "invalid"})

    File.rm_rf!(root)
  end

  test "agent result payload tampering is detected by its stored digest" do
    root = temp_root()
    result = %{"status" => "agent_claim_unverified", "result" => %{"summary" => "specialist claim"}}

    assert {:ok, _record, :created} =
             Store.record_agent_result(root, "assignment-digest", "execution-digest", result)

    path = Path.join(root, digest("assignment-digest") <> ".results.json")
    document = path |> File.read!() |> Jason.decode!()

    tampered =
      update_in(document, ["results", Access.at(0), "result", "result", "summary"], fn _ ->
        "changed claim"
      end)

    File.write!(path, Jason.encode!(tampered))
    assert {:error, :corrupt_store} = Store.list_agent_results(root, "assignment-digest")
    File.rm_rf!(root)
  end

  test "planner attempts persist sanitized outcomes and are idempotent" do
    root = temp_root()

    metadata = %{
      "context_digest" => digest("context"),
      "planner_config_digest" => digest("config"),
      "decision_digest" => digest("decision"),
      "token_total" => 1234,
      "duration_ms" => 500,
      "failure_code" => "planner_timeout"
    }

    assert {:ok, failed, :created} = Store.record_planner_attempt(root, "assignment-1", "request-failed", metadata)
    assert {:ok, ^failed, :existing} = Store.record_planner_attempt(root, "assignment-1", "request-failed", metadata)
    assert failed["outcome"] == "failed"
    refute Map.has_key?(failed, "prompt")
    refute Map.has_key?(failed, "reason")

    assert {:error, :idempotency_conflict} =
             Store.record_planner_attempt(root, "assignment-1", "request-failed", put_in(metadata["failure_code"], "planner_unavailable"))

    action_metadata = Map.delete(metadata, "failure_code")

    assert {:ok, action, :created} =
             Store.prepare_action(
               root,
               "assignment-1",
               "request-authorized",
               %{"action" => "block", "prompt" => "private prompt"},
               action_metadata
             )

    assert action["planner_attempt"]["outcome"] == "authorized"
    assert {:ok, attempts} = Store.list_planner_attempts(root, "assignment-1")
    assert Enum.map(attempts, & &1["attempt_id"]) |> Enum.sort() == ["request-authorized", "request-failed"]
    assert Enum.all?(attempts, &(&1["payload_digest"] == attempt_digest(&1)))

    assert {:error, :idempotency_conflict} =
             Store.prepare_action(root, "assignment-1", "request-failed", %{"action" => "block"})

    File.rm_rf!(root)
  end

  test "corrupt planner attempt records fail closed" do
    root = temp_root()
    File.mkdir_p!(root)
    path = Path.join(root, digest("assignment-1") <> ".planner-attempts.json")
    File.write!(path, "{truncated")

    assert {:error, :corrupt_store} = Store.list_planner_attempts(root, "assignment-1")

    assert {:error, :corrupt_store} =
             Store.record_planner_attempt(root, "assignment-1", "request-1", %{"failure_code" => "planner_timeout"})

    File.rm_rf!(root)
  end

  test "coordination messages are durable, idempotent, and acknowledge through explicit states" do
    root = temp_root()
    message = message("message-1", "assignment-1", %{"finding" => "F-03"})

    assert {:ok, queued, :created} = Store.record_message(root, "assignment-1", message)
    assert queued["status"] == "queued"
    assert {:ok, ^queued, :existing} = Store.record_message(root, "assignment-1", message)

    assert {:error, :idempotency_conflict} =
             Store.record_message(root, "assignment-1", put_in(message["payload"]["finding"], "F-04"))

    assert {:error, :invalid_message_transition} =
             Store.transition_message(root, "assignment-1", "message-1", "delivered")

    assert {:error, :message_recipient_mismatch} =
             Store.claim_message(root, "assignment-1", "message-1", "reviewer", "execution-2")

    assert {:ok, delivered, :claimed} =
             Store.claim_message(root, "assignment-1", "message-1", "researcher", "execution-2")

    assert delivered["status"] == "delivered"
    assert delivered["delivered_by"] == "execution-2"
    assert is_binary(delivered["delivered_at"])

    assert {:ok, ^delivered, :existing} =
             Store.claim_message(root, "assignment-1", "message-1", "researcher", "execution-2")

    assert {:error, :message_already_claimed} =
             Store.claim_message(root, "assignment-1", "message-1", "researcher", "execution-3")

    assert {:error, :message_claim_mismatch} =
             Store.acknowledge_message(root, "assignment-1", "message-1", "execution-3")

    assert {:ok, acknowledged, :updated} =
             Store.acknowledge_message(root, "assignment-1", "message-1", "execution-2")

    assert acknowledged["status"] == "acknowledged"
    assert is_binary(acknowledged["acknowledged_at"])

    assert {:ok, ^acknowledged, :existing} =
             Store.acknowledge_message(root, "assignment-1", "message-1", "execution-2")

    assert {:error, :invalid_message_transition} =
             Store.transition_message(root, "assignment-1", "message-1", "blocked")

    assert {:ok, [^acknowledged]} = Store.list_messages(root, "assignment-1")
    File.rm_rf!(root)
  end

  test "concurrent duplicate coordination messages cannot create multiple records" do
    root = temp_root()
    parent = self()
    message = message("message-race", "assignment-race", %{"task" => "Inspect finding F-03."})

    tasks =
      Enum.map(1..2, fn _index ->
        Task.async(fn ->
          send(parent, {:message_writer_ready, self()})

          receive do
            :record -> Store.record_message(root, "assignment-race", message)
          end
        end)
      end)

    writer_pids =
      for _ <- tasks do
        assert_receive {:message_writer_ready, pid}, 1_000
        pid
      end

    Enum.each(writer_pids, &send(&1, :record))
    results = Enum.map(tasks, &Task.await(&1, 1_000))
    assert Enum.count(results, &match?({:ok, _, :created}, &1)) == 1
    assert Enum.all?(results, &(&1 == {:error, :action_store_busy} or match?({:ok, _, _}, &1)))
    assert {:ok, [stored]} = Store.list_messages(root, "assignment-race")
    assert stored["message_id"] == "message-race"

    File.rm_rf!(root)
  end

  test "concurrent role consumers can claim a delegated message only once" do
    root = temp_root()
    message = message("message-claim-race", "assignment-claim-race", %{"task" => "Inspect the boundary."})
    assert {:ok, _record, :created} = Store.record_message(root, "assignment-claim-race", message)

    claims =
      ["execution-a", "execution-b"]
      |> Enum.map(fn execution_id ->
        Task.async(fn ->
          Store.claim_message(root, "assignment-claim-race", "message-claim-race", "researcher", execution_id)
        end)
        |> then(&{execution_id, &1})
      end)
      |> Enum.map(fn {execution_id, task} -> {execution_id, Task.await(task, 1_000)} end)

    [{winner_id, {:ok, _winner, :claimed}}] =
      Enum.filter(claims, fn {_id, result} -> match?({:ok, _, :claimed}, result) end)

    [{loser_id, loser_result}] = Enum.reject(claims, fn {id, _result} -> id == winner_id end)
    assert loser_result in [{:error, :action_store_busy}, {:error, :message_already_claimed}]
    assert {:ok, [claimed]} = Store.list_messages(root, "assignment-claim-race")
    assert claimed["status"] == "delivered"
    assert claimed["delivered_by"] == winner_id

    assert {:error, :message_already_claimed} =
             Store.claim_message(root, "assignment-claim-race", "message-claim-race", "researcher", loser_id)

    File.rm_rf!(root)
  end

  test "coordination message records reject malformed input, corruption, and stale IDs" do
    root = temp_root()
    message = message("message-1", "assignment-1", %{"finding" => "F-03"})

    assert {:error, :invalid_message} =
             Store.record_message(root, "assignment-2", message)

    assert {:error, :invalid_message} =
             Store.record_message(root, "assignment-1", Map.put(message, "unexpected", true))

    assert {:error, :message_not_found} =
             Store.transition_message(root, "assignment-1", "missing", "blocked")

    File.mkdir_p!(root)
    path = Path.join(root, digest("assignment-1") <> ".messages.json")
    File.write!(path, Jason.encode!(%{"schema" => "symphony.coordination-messages.v1", "assignment_id" => "assignment-1", "messages" => [%{"message_id" => "bad"}]}))

    assert {:error, :corrupt_store} = Store.list_messages(root, "assignment-1")

    File.rm_rf!(root)
  end

  defp temp_root do
    Path.join(System.tmp_dir!(), "symphony-coordination-store-#{System.unique_integer([:positive])}")
  end

  defp message(message_id, assignment_id, payload) do
    %{
      "message_id" => message_id,
      "assignment_id" => assignment_id,
      "sender_execution_id" => "execution-1",
      "recipient_role" => "researcher",
      "recipient_assignment_id" => nil,
      "type" => "finding",
      "payload" => payload,
      "evidence_refs" => ["review:F-03"],
      "policy_version" => "coordination-policy-v1"
    }
  end

  defp digest(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)

  defp attempt_digest(record) do
    record
    |> Map.take([
      "attempt_id",
      "assignment_id",
      "context_digest",
      "planner_config_digest",
      "decision_digest",
      "outcome",
      "failure_code",
      "token_total",
      "duration_ms"
    ])
    |> Jason.encode!()
    |> digest()
  end
end
