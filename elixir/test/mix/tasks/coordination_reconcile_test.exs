defmodule Mix.Tasks.Coordination.ReconcileTest do
  use SymphonyElixir.TestSupport

  import ExUnit.CaptureIO

  alias Mix.Error
  alias Mix.Tasks.Coordination.Reconcile
  alias SymphonyElixir.Coordination.Store

  test "reconcile command records a blocked outcome and leaves the action inspectable" do
    state_root = Path.join(System.tmp_dir!(), "coordination-reconcile-task-#{System.unique_integer([:positive])}")
    on_exit(fn -> File.rm_rf!(state_root) end)

    workflow_path = Workflow.workflow_file_path()
    workflow = File.read!(workflow_path)

    coordination = """
    coordination:
      enabled: false
      state_root: "#{state_root}"
    """

    File.write!(workflow_path, String.replace(workflow, "codex:\n", coordination <> "codex:\n"))
    assert :ok = WorkflowStore.force_reload()

    assert {:ok, _action, :created} =
             Store.prepare_action(state_root, "linear-recovery-201", "action-recovery-201", %{"action" => "continue"})

    assert {:ok, _action, :updated} =
             Store.transition(state_root, "linear-recovery-201", "action-recovery-201", "dispatched", "execution-lost-201")

    assert {:ok, _action, :updated} =
             Store.transition(state_root, "linear-recovery-201", "action-recovery-201", "uncertain", "execution-lost-201")

    output =
      capture_io(fn ->
        Reconcile.run([
          "--assignment",
          "linear-recovery-201",
          "--action",
          "action-recovery-201",
          "--reason",
          "Inspected the previous worker and reconciled its effects.",
          "--evidence",
          "evidence:recovery-201"
        ])
      end)

    assert output =~ "is blocked after reconciliation"
    assert output =~ "quarantine remains in effect"
    assert {:ok, [action]} = Store.list_actions(state_root, "linear-recovery-201")
    assert action["status"] == "blocked"
    assert action["reconciliation"]["evidence_ref"] == "evidence:recovery-201"
  end

  test "reconcile command prints help and rejects missing required fields" do
    assert capture_io(fn -> Reconcile.run(["--help"]) end) =~
             "never marks an action completed"

    assert_raise Error, fn ->
      Reconcile.run(["--assignment", "linear-issue"])
    end
  end
end
