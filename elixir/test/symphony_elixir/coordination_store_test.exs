defmodule SymphonyElixir.CoordinationStoreTest do
  use ExUnit.Case, async: true

  alias SymphonyElixir.Coordination.Store

  test "prepared actions persist and duplicate request IDs replay the original record" do
    root = temp_root()
    decision = %{"action" => "continue", "prompt" => "Address finding F-1."}

    assert {:ok, record, :created} = Store.prepare_action(root, "assignment-1", "request-1", decision)
    assert {:ok, ^record, :existing} = Store.prepare_action(root, "assignment-1", "request-1", decision)
    assert {:ok, [^record]} = Store.list_actions(root, "assignment-1")
    assert {:error, :idempotency_conflict} = Store.prepare_action(root, "assignment-1", "request-1", %{"action" => "block"})
    assert {:ok, _second, :created} = Store.prepare_action(root, "assignment-1", "request-2", decision)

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

    assert {:error, :invalid_transition} =
             Store.transition(root, "assignment-1", "request-1", "blocked", nil)

    assert {:error, :execution_id_required} =
             Store.transition(root, "assignment-1", "request-2", "dispatched", nil)

    assert {:ok, uncertain, :updated} =
             Store.transition(root, "assignment-1", "request-2", "uncertain", nil)

    assert {:ok, blocked, :updated} =
             Store.transition(root, "assignment-1", "request-2", "blocked", nil)

    assert uncertain["status"] == "uncertain"
    assert blocked["status"] == "blocked"
    assert {:error, :action_not_found} = Store.transition(root, "assignment-1", "missing", "blocked", nil)
    assert {:error, :invalid_transition} = Store.transition(root, "assignment-1", "request-2", "not-a-state", nil)
    assert {:ok, final_actions} = Store.list_actions(root, "assignment-1")
    assert Enum.find(final_actions, &(&1["request_id"] == "request-1"))["status"] == "completed"

    assert File.stat!(root).mode |> Bitwise.band(0o777) == 0o700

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

  defp temp_root do
    Path.join(System.tmp_dir!(), "symphony-coordination-store-#{System.unique_integer([:positive])}")
  end

  defp digest(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)
end
